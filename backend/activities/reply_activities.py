"""Reply agent activities with injected agent."""

from dataclasses import dataclass, field
from typing import List, Optional, Union
from temporalio import activity
from temporalio.exceptions import ApplicationError

from backend.config import get_settings
from backend.gate.brief import split_brief
from backend.gate.product_link import reply_link, strip_link, watch_links, writer_max_chars
from backend.gate.written_check import MAX_CHARS, clean_feature_terms, clean_names
from backend.models import Evidence, Post, RelatedLink, ReplyPlan
from backend.models.reply_plan import REPLY_TYPES
from backend.models.summaries import DraftSummary, ResearchSummary
from backend.models.written import DRAFT_MODE_WRITTEN
from backend.planning import (
    NEEDS_WRITTEN_DRAFTS_RULE,
    chosen_related_link_url,
    related_link_about,
    needs_written_drafts_skip_reason,
    plan_conformance_failures,
    resolve_draft_mode,
    validate_reply_plan,
)
from backend.ports import ReplyAgentPort
from backend.ports.reply_agent import WrittenDraftRequest
from backend.budget import meter_inference
from backend.activities.store_activities import post_removal_recorded
from backend.gate.reply_fit import assess_reply_fit
from backend.gate.failures import (
    MISSING_DRAFT_REASON,
    PLAN_FAILURE_MARKER,
    DraftFailures,
    gate_steer,
)
from backend import review_docs


@dataclass
class ResearchPostInput:
    """Input for research_post activity.

    Issue #23: a Review that keeps text out of its history sends post=None
    and the post's id; the activity reads the stored post, stores the
    evidence in the Review's evidence slot and returns a ResearchSummary.
    """
    
    post: Optional[Post]
    topic: str
    product_brief: str
    idempotency_key: str
    post_id: str = ""


@dataclass
class DraftReplyInput:
    """Input for draft_reply activity."""
    
    evidence: Optional[Evidence]  # issue #23: None in a text-free input
    steer: Optional[str] = None
    idempotency_key: str = ""
    plan: Optional[ReplyPlan] = None  # issue #5: validated reply plan, None before the plan step
    # --- Written drafts (issue #12). The defaults are what Reviews recorded
    # before the fields existed decode to: an assembled draft. ---
    draft_mode: Optional[str] = None  # the Review's mode, fixed by plan_reply
    post: Optional[Post] = None  # the written drafter responds to the post itself
    product_brief: str = ""
    product_name: str = ""
    product_aliases: Optional[List[str]] = None
    key_features: Optional[List[str]] = None  # the watch's "Key features" (feature terms)
    # --- Issue #23: text out of history. With evidence=None the activity
    # reads the evidence from source_slot (and the stored post, for a written
    # draft), stores the result in out_slot and returns a DraftSummary. The
    # steer is read too: a founder's nudge text from steer_slot, or the gate
    # steer built from the failures of the draft in steer_from_slot. ---
    post_id: str = ""
    source_slot: str = ""
    out_slot: str = ""
    steer_slot: str = ""
    steer_from_slot: str = ""
    # Issue #41: the watch's "Product URL". A text-free draft is written
    # with room for it, and the previous draft (with the link appended, or
    # a founder's edit ending with it) is shown to the drafter without it.
    product_url: Optional[str] = None
    # Issue #65: the watch's related links. The plan's pick replaces the
    # product URL; a previous draft ending with any of them is shown without it.
    related_links: Optional[List[RelatedLink]] = None


@dataclass
class PlanReplyInput:
    """Input for plan_reply activity (issue #5).

    Issue #23: with post=None and evidence=None the activity reads both from
    the database (the post's id, the Review's evidence slot), writes the plan
    into the evidence slot and returns the result without the plan's text.
    """
    
    post: Optional[Post]
    evidence: Optional[Evidence]
    idempotency_key: str
    feedback: Optional[List[str]] = None  # previous attempt's validation errors
    # issue #12: the watch's product name; written mode needs one
    product_name: str = ""
    post_id: str = ""
    attempt: int = 0  # issue #23: stored as the evidence's reply_plan_attempts
    # Issue #65: the watch's related links; the plan picks one (or none)
    related_links: Optional[List[RelatedLink]] = None


@dataclass
class PlanReplyResult:
    """Output of plan_reply: the proposed plan and code's validation errors (empty = valid).
    
    A valid plan can still skip the post: skip_rule and skip_reason are set
    when a plan-stage skip rule applies (today only needs_written_drafts).
    """
    
    # Issue #23: None from a text-free plan_reply; the plan (its target
    # point quotes the post) is in the Review's evidence slot, and the two
    # fields below carry what the workflow uses
    plan: Optional[ReplyPlan]
    errors: List[str] = field(default_factory=list)
    skip_rule: Optional[str] = None
    skip_reason: Optional[str] = None
    # issue #12: the draft mode this Review uses from here on ("assembled" or
    # "written"), and why written mode was asked for but not used. None in
    # results recorded before the setting existed: those Reviews stay assembled.
    draft_mode: Optional[str] = None
    draft_mode_note: Optional[str] = None
    # Issue #23: the plan's product decision and reply type (a known type
    # only), set by a text-free plan_reply
    mention_product: Optional[bool] = None
    reply_type: str = ""


def refuse_if_removed(post_id: str, what: str) -> None:
    """Raise PostRemoved when the post's removal is recorded (issue #22).

    A Review whose input carries the post (recorded before issue #23) sends
    it to the model from its input, so it asks here, before the call: a
    removal found by another account's Review of the same post, or by the
    eval re-fetch, then stops it at this activity. A text-free Review gets
    the same refusal from review_docs.load_post / load_doc.
    """
    if post_removal_recorded(post_id):
        raise review_docs.post_removed_error(what)


class ReplyActivities:
    """Reply agent activities with injected agent."""
    
    def __init__(self, reply_agent: ReplyAgentPort, draft_mode: Optional[str] = None):
        """draft_mode: "assembled" or "written" (issue #12). None reads the
        DRAFT_MODE setting when a Review plans its reply."""
        self._reply_agent = reply_agent
        self._draft_mode = draft_mode
    
    @activity.defn(name="research_post")
    @review_docs.text_free_activity(lambda input: input.post is None)
    async def research_post(self, input: ResearchPostInput) -> Union[Evidence, ResearchSummary]:
        """
        Research a post and gather evidence.
        
        Calls the ReplyAgentPort to:
        - Analyze the post against the topic
        - Find relevant founder materials
        - Then, in code: check the proposed reply features, compute confidence,
          and apply the should-we-reply skip rules (backend/gate/reply_fit.py)
        
        Idempotent by post_id + topic hash.
        
        Budget (issue #8): the adapter reserves each paid call of this attempt
        through the meter, sized from its prompt, and reconciles it to the
        reported usage. Raises BudgetExceeded (non-retryable) at the cap.
        """
        text_free = input.post is None
        if text_free and not review_docs.claim_run(activity.info().workflow_id, input.post_id):
            # issue #23: this run was replaced by a later run of the same
            # workflow id (a restarted watch); it is closed and writes nothing
            raise ApplicationError("A later run of this Review owns its documents", type="RunSuperseded",
                                   non_retryable=True)
        if text_free:
            post = review_docs.load_post(input.post_id, "not researching it")
        else:
            post = input.post
            refuse_if_removed(post.id, "not researching it")
        activity.logger.info(
            f"Researching post {post.id} for topic '{input.topic}' "
            f"(key: {input.idempotency_key})"
        )
        
        with meter_inference() as meter:
            evidence = await self._reply_agent.research(
                post=post,
                topic=input.topic,
                product_brief=input.product_brief,
                idempotency_key=input.idempotency_key,
            )

        # Issue #4 / ADR-0006: code checks the proposed features, sets the
        # confidence and applies the skip rules, whatever the adapter returned.
        evidence = assess_reply_fit(evidence, post, input.product_brief)
        if evidence.skip_reason:
            activity.logger.info(
                f"Post {post.id} fails rule {evidence.reply_fit.skip_rule}: {evidence.skip_reason}"
            )
        
        activity.logger.info(
            f"Research complete: confidence={evidence.confidence_score:.2f}, "
            f"materials={len(evidence.founder_materials)}, {meter.summary()}"
        )
        
        if text_free:
            # The run claimed the workflow id's documents above, before the
            # model call; a retired run's write is dropped (save_doc)
            review_docs.save_doc(
                activity.info().workflow_id, post.id, review_docs.EVIDENCE_SLOT, evidence
            )
            return ResearchSummary(
                confidence_score=evidence.confidence_score,
                skip_reason=evidence.skip_reason,
                has_reply_fit=evidence.reply_fit is not None,
            )
        return evidence
    
    @activity.defn(name="plan_reply")
    @review_docs.text_free_activity(lambda input: input.post is None)
    async def plan_reply(self, input: PlanReplyInput) -> PlanReplyResult:
        """
        Plan the reply before drafting (issue #5).
        
        Calls ReplyAgentPort.plan(), then validates the plan in code against the
        post text. Validation runs here, not in workflow code, so the verdict is
        recorded in history and replays identically even if the rules change.
        """
        text_free = input.post is None
        workflow_id = activity.info().workflow_id
        if text_free:
            post = review_docs.load_post(input.post_id, "not planning a reply")
            evidence = review_docs.load_doc(
                workflow_id, post.id, review_docs.EVIDENCE_SLOT, Evidence, "not planning a reply"
            )
        else:
            post, evidence = input.post, input.evidence
            refuse_if_removed(post.id, "not planning a reply")
        activity.logger.info(
            f"Planning reply for post {post.id} "
            f"(retry={'yes' if input.feedback else 'no'}, key: {input.idempotency_key})"
        )
        
        # issue #12: fix this Review's draft mode here, so it is in history.
        # A written draft can answer a question or share experience without a
        # product claim, so needs_written_drafts applies to assembled only.
        # Resolved before the plan call: a written plan's prompt also says
        # where product claims may come from.
        draft_mode, draft_mode_note = resolve_draft_mode(
            self._draft_mode or get_settings().draft_mode, input.product_name
        )
        
        with meter_inference() as meter:
            plan = await self._reply_agent.plan(
                post=post,
                evidence=evidence,
                idempotency_key=input.idempotency_key,
                feedback=input.feedback,
                written=draft_mode == DRAFT_MODE_WRITTEN,
                related_links=input.related_links,
            )
        activity.logger.info(f"Plan budget: {meter.summary()}")
        
        errors = validate_reply_plan(plan, post.text, len(input.related_links or []))
        # Issue #65: code, not the model, turns the pick into the link
        plan.related_link_url = None if errors else chosen_related_link_url(plan, input.related_links)
        skip_rule = skip_reason = None
        if not errors:
            skip_reason = needs_written_drafts_skip_reason(
                plan, enabled=False if draft_mode == DRAFT_MODE_WRITTEN else None
            )
            if skip_reason:
                skip_rule = NEEDS_WRITTEN_DRAFTS_RULE
        activity.logger.info(
            f"Plan: type={plan.reply_type!r} mention_product={plan.mention_product} "
            f"valid={not errors} skip_rule={skip_rule} draft_mode={draft_mode}"
        )
        if text_free:
            # What the workflow did with the result when it held the plan
            evidence.reply_plan = plan
            evidence.reply_plan_errors = list(errors)
            evidence.reply_plan_attempts = input.attempt
            evidence.draft_mode = draft_mode
            evidence.draft_mode_note = draft_mode_note
            if skip_rule:
                evidence.reply_plan_skip_rule = skip_rule
            review_docs.save_doc(workflow_id, post.id, review_docs.EVIDENCE_SLOT, evidence)
            return PlanReplyResult(
                plan=None,
                errors=errors,
                skip_rule=skip_rule,
                skip_reason=skip_reason,
                draft_mode=draft_mode,
                draft_mode_note=draft_mode_note,
                mention_product=plan.mention_product if isinstance(plan.mention_product, bool) else None,
                reply_type=plan.reply_type if plan.reply_type in REPLY_TYPES else "",
            )
        return PlanReplyResult(
            plan=plan,
            errors=errors,
            skip_rule=skip_rule,
            skip_reason=skip_reason,
            draft_mode=draft_mode,
            draft_mode_note=draft_mode_note,
        )
    
    @activity.defn(name="draft_reply")
    @review_docs.text_free_activity(lambda input: input.evidence is None)
    async def draft_reply(self, input: DraftReplyInput) -> Union[Evidence, DraftSummary]:
        """
        Draft a reply with claim gate.
        
        Calls the ReplyAgentPort to:
        - Generate a draft reply
        - Check all product claims against founder materials
        - Apply any steering instructions
        
        Idempotent by evidence hash + steer.

        Issue #23: with evidence=None, see DraftReplyInput; the text-free
        path reads its inputs from the database and stores its result.
        """
        if input.evidence is None:
            return await self._draft_reply_text_free(input)
        activity.logger.info(
            f"Drafting reply for post {input.evidence.post_id} "
            f"steer={input.steer} (key: {input.idempotency_key})"
        )
        
        # Issues #9, #12, #22: the evidence (and a written draft's post) may
        # quote a deleted post. Once its removal is recorded, on this Review's
        # card or another account's card of the post, or on the stored post,
        # nothing is sent to the model, in either mode; the Review then ends
        # as skipped "post removed" (a nudge is refused).
        refuse_if_removed(input.evidence.post_id, "not drafting")
        
        written = input.draft_mode == DRAFT_MODE_WRITTEN
        if written and (input.plan is None or input.post is None):
            raise ApplicationError(
                "A written draft needs the reply plan and the post", non_retryable=True
            )
        
        # issue #41: with the watch's product URL (or the related link the
        # plan picked, issue #65), a reply the plan says names the product
        # gets the link from code after its check, so the drafter is given
        # the length X leaves after it
        max_chars = writer_max_chars(
            MAX_CHARS,
            reply_link(input.plan, input.product_url),
            input.plan.mention_product if input.plan else None,
        )
        # Budget (issue #8): metered per paid call of this attempt; see research_post.
        with meter_inference() as meter:
            if written:
                # issue #12: the model writes the reply. The brief is split
                # here, inside the activity; check_written_draft splits it
                # again and decides what is a product claim.
                name, aliases = clean_names(input.product_name, input.product_aliases)
                evidence = await self._reply_agent.draft_written(
                    WrittenDraftRequest(
                        post=input.post,
                        evidence=input.evidence,
                        plan=input.plan,
                        brief_sentences=split_brief(input.product_brief),
                        product_name=name,
                        product_aliases=aliases,
                        feature_terms=clean_feature_terms(input.key_features),
                        steer=input.steer,
                        max_chars=max_chars,
                        link_about=related_link_about(input.plan, input.related_links),
                    ),
                    idempotency_key=input.idempotency_key,
                )
            else:
                evidence = await self._reply_agent.draft(
                    evidence=input.evidence,
                    steer=input.steer,
                    idempotency_key=input.idempotency_key,
                    plan=input.plan,
                    max_chars=max_chars,
                )
        
        if evidence.draft and input.plan is not None and not written:
            # issue #5: record, in code, whether the draft follows the plan.
            # For a written draft the check_written_draft activity does this:
            # only the check knows which sentences are product claims.
            evidence.draft.plan_conformance_failures = plan_conformance_failures(
                evidence.draft.segments, input.plan
            )
        
        if evidence.draft:
            activity.logger.info(
                f"Draft complete ({evidence.draft.mode}): {len(evidence.draft.text)} chars, "
                f"{meter.summary()}"
            )
        
        return evidence

    async def _draft_reply_text_free(self, input: DraftReplyInput) -> DraftSummary:
        """draft_reply for a Review that keeps text out of its history (issue #23).

        Reads the evidence (with the plan and the draft mode) from
        source_slot, the post for a written draft, and the steer; then runs
        the same draft as above and stores the new evidence in out_slot. A
        missing draft is stored as a failure, as the workflow recorded it.
        """
        workflow_id = activity.info().workflow_id
        what = "not drafting"
        evidence = review_docs.load_doc(workflow_id, input.post_id, input.source_slot, Evidence, what)
        written = evidence.draft_mode == DRAFT_MODE_WRITTEN
        if evidence.draft is not None:
            # issue #41: the drafter rewrites the sentences; code adds the
            # link again after the check (the founder's edit may end with it,
            # or with another of the watch's links, issue #65)
            evidence.draft.text = strip_link(
                evidence.draft.text, watch_links(input.product_url, input.related_links)
            )[0]
        steer = None
        if input.steer_slot:
            steer = review_docs.load_doc(workflow_id, input.post_id, input.steer_slot, str, what)
        elif input.steer_from_slot:
            failures = review_docs.load_doc(
                workflow_id, input.post_id, review_docs.failures_slot(input.steer_from_slot), DraftFailures, what
            )
            steer = gate_steer(failures.rows)
        drafted = await self.draft_reply(DraftReplyInput(
            evidence=evidence,
            steer=steer,
            idempotency_key=input.idempotency_key,
            plan=evidence.reply_plan,
            draft_mode=DRAFT_MODE_WRITTEN if written else None,
            post=review_docs.load_post(input.post_id, what) if written else None,
            product_brief=input.product_brief,
            product_name=input.product_name,
            product_aliases=input.product_aliases,
            key_features=input.key_features,
            product_url=input.product_url,
            related_links=input.related_links,
        ))
        # issue #41: the card names the watch's product URL (and, issue #65,
        # its related links), so the edit box counts any of them as X does
        drafted.product_url = input.product_url
        drafted.related_links = input.related_links
        review_docs.save_doc(workflow_id, input.post_id, input.out_slot, drafted)
        # The claim gate reads this copy, not out_slot (which it rewrites), so a
        # retried gate activity gates the same draft
        review_docs.save_doc(workflow_id, input.post_id, review_docs.drafted_slot(input.out_slot), drafted)
        if not drafted.draft:
            marker = "[reply]" if written else PLAN_FAILURE_MARKER
            review_docs.save_doc(
                workflow_id, input.post_id, review_docs.failures_slot(input.out_slot),
                DraftFailures(rows=[[marker, MISSING_DRAFT_REASON]]),
            )
        draft = drafted.draft
        return DraftSummary(
            has_draft=draft is not None,
            has_segments=bool(draft and draft.segments),
            draft_mode=drafted.draft_mode,
            text_sha256=review_docs.text_digest(draft.text) if draft else "",
            plan_failure_count=len(draft.plan_conformance_failures) if draft else 0,
        )
