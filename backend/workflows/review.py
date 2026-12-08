"""
Review workflow - one per post.

Per ADR-0002:
- Signals: approve, skip
- Updates: edit, nudge, confirm_posted
- Query: get_card
- 48h expiry timeout
- Follow-up timer after confirmation
"""

from dataclasses import dataclass
from datetime import timedelta
from typing import Optional, List
import asyncio
import re

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError

# Constants
SECONDS_PER_DAY = 86400
QUICK_ACTIVITY_TIMEOUT_SEC = 10
X_POST_URL_RE = re.compile(
    r"^https://(?:(?:www|mobile)\.)?(?:x|twitter)\.com/(?:i/web|[^/\s]+)/status/(\d+)(?:[/?#][^\s]*)?\Z",
    re.IGNORECASE,
)
_HTTPS_URL_RE = re.compile(r"^https://[^\s/]+(?:/[^\s]*)?\Z", re.IGNORECASE)


def _reply_post_id_from_url(reply_url: str, validated_path: bool) -> str:
    """The post id in a confirm_posted URL; raises ApplicationError, which
    fails just the update, never a workflow task.

    validated_path (the direct-reply patch): the id in the path the
    validator matched, so /STATUS/123?next=/status/456 is post 123. Without
    the patch: the first /status/<id> match, as recorded before (the
    validator then required one, so replays get the same id).
    """
    match = X_POST_URL_RE.match(reply_url) if validated_path else re.search(r'/status/(\d+)', reply_url)
    if match is None:
        raise ApplicationError(f"Invalid X post URL: {reply_url}", non_retryable=True)
    return match.group(1)

# --- Reply plan (issue #5) ---
# Patch id guarding the plan step. Review workflows started before the step
# existed replay without it: workflow.patched() is False for their history.
REPLY_PLAN_PATCH_ID = "reply-plan-step-v1"
# The first plan request plus one re-request; then the post is skipped.
REPLY_PLAN_MAX_ATTEMPTS = 2
# Patch id: a 404 on the founder's reply URL no longer deletes the target
# post's text (found in the issue #5 review).
KEEP_TARGET_ON_REPLY_404_PATCH_ID = "keep-target-on-reply-404-v1"
# --- end reply plan ---
# Patch id (issue #9): approve re-fetches the target post first (removal duty,
# ADR-0006/0086). Reviews approved before this replay without the re-fetch.
TARGET_REFETCH_PATCH_ID = "target-refetch-on-approve-v1"
# Patch id (issue #9): a founder skip is written to the stored card. Before,
# the card stayed "pending" after the workflow ended, so the eval re-fetch
# (backend/target_refetch.py) treated it as live and never checked it.
PERSIST_FOUNDER_SKIP_PATCH_ID = "persist-founder-skip-v1"
# Patch id (issue #9): when the deadline fires in the same task as an approve
# or skip (or during approve's re-fetch), the decision wins over expiry.
# Before, the timeout always expired the Review; old histories keep that.
DECISION_AT_DEADLINE_PATCH_ID = "decision-wins-at-deadline-v1"
# Patch id (issue #22): research_post and plan_reply refuse (PostRemoved) once
# the post's removal is recorded, also for a Review whose input carries the
# post, and that Review then ends as skipped "post removed". Before, the
# refusal could not happen there, so no recorded history reaches the new
# branch; the marker keeps it so (without it the failure stays a failure).
REMOVAL_BEFORE_DRAFT_PATCH_ID = "removal-skips-research-and-plan-v1"
# Patch id: confirm_posted accepts only a direct reply to the target post
# (its X "replied_to" parent is the target) by the watch's account. Before,
# it compared the reply's conversation_id with the target id, which on X
# rejects every reply to a target that is itself a reply (a thread shares the
# root's conversation_id) and would accept any post in a thread whose root
# is the target. Histories recorded before replay the old comparison.
CONFIRM_DIRECT_REPLY_PATCH_ID = "confirm-direct-reply-by-account-v1"
# Patch id: a Review started with only a post id reads the author's own
# thread around the post (fetch_author_thread) after research passes and
# before the plan, so the plan and drafts see it. Histories recorded before
# go from research straight to the plan, and replay that way.
AUTHOR_THREAD_PATCH_ID = "author-thread-before-plan-v1"

# Update rejection types (issue #15). Validators raise ApplicationError with one
# of these types; backend/api.py maps the type to an HTTP status and a "code"
# the UI switches on, so no caller parses the message text. Validators do not
# run when an accepted update replays, so these need no patch.
NOT_READY_ERROR = "NotReady"  # the pending card is not stored yet; retry shortly
BUSY_ERROR = "Busy"  # another edit, nudge or approval is in flight; retry after it
POST_ANYWAY_REQUIRED_ERROR = "PostAnywayRequired"  # details: {"gate_state", "failing_sentences"}
INVALID_STATE_ERROR = "InvalidState"  # not allowed in the Review's current status
INVALID_REQUEST_ERROR = "InvalidRequest"  # bad input (empty text, malformed URL)
POST_REMOVED_ERROR = "PostRemoved"  # approve's re-fetch found the target post gone
DRAFT_CHANGED_ERROR = "DraftChanged"  # approve named a draft that is no longer current
# issue #23: a text-free nudge's redraft failed its check; the reasons quote
# the draft, so they are stored (backend.review_docs) and the API adds them
NUDGE_REJECTED_ERROR = "NudgeRejected"


def _rejection(message: str, error_type: str, *details) -> ApplicationError:
    """An update rejection the API reports as a client error (issue #15)."""
    return ApplicationError(message, *details, type=error_type, non_retryable=True)


def _stored_draft_digest(summary) -> str:
    """The digest of a draft a gate or a recorded check accepted, as it is
    stored: with the product link when code appended it (issue #41). A
    result recorded before the field existed has none, and its text_sha256
    is that draft's digest, so replay takes the recorded value either way."""
    return summary.draft_sha256 or summary.text_sha256


def _is_post_removed(error: ActivityError) -> bool:
    """Whether an activity refused because the post's removal is recorded."""
    cause = error.cause
    return isinstance(cause, ApplicationError) and cause.type == POST_REMOVED_ERROR

with workflow.unsafe.imports_passed_through():
    from backend.models import (
        RelatedLink,
        ReviewCard,
        Post,
        Evidence,
        ClaimGateResult,
        ReplyPlan,
        SentenceGateResult,
        WrittenCheckResult,
    )
    from backend.models.written import DRAFT_MODE_WRITTEN
    from backend.activities import (
        ResearchPostInput,
        DraftReplyInput,
        PlanReplyInput,
        PlanReplyResult,
        StoreCardInput,
        UpdateCardInput,
        LookupPostInput,
        CheckFollowupInput,
        CheckWrittenDraftInput,
        FetchAuthorThreadInput,
    )
    from backend.activities.claim_gate_activity import (
        ClaimGateInput,
        claim_gate,
        EditedTextGateInput,
        verify_edited_text,
    )
    from backend.activities.store_activities import (
        store_card,
        update_card,
        delete_post_text,
        DeletePostTextInput,
        POST_REMOVED_SKIP_REASON,
        redact_removed_card,
        CardRef,
    )
    from backend.config.confidence import CONFIDENCE_THRESHOLD
    from backend.author_thread import DEFAULT_AUTHOR_THREAD_TIMEOUT_SEC, thread_step_timeout_sec
    # issue #23: text kept out of history
    from backend.models.summaries import (
        AuthorThreadSummary,
        DraftSummary,
        GateSummary,
        PostLookup,
        ResearchSummary,
    )
    from backend.review_docs import EVIDENCE_SLOT, check_slot, edit_results_slot, text_digest
    from backend.gate.failures import NUDGE_REJECTED_PREFIX, gate_skip_reason, gate_steer
    from backend.activities.written_check_activities import record_written_check


# The offline redraft harness (issue #29, backend/eval/written_harness.py)
# builds its steer and records its checks with the same functions the
# workflow uses. The steer is an activity input recorded in workflow
# history, so its wording must not change.
redraft_steer = gate_steer


@dataclass(frozen=True)
class ReviewConfig:
    """Workflow config passed through input for determinism."""
    activity_timeout_short_sec: int = 10
    activity_timeout_medium_sec: int = 30
    activity_timeout_long_sec: int = 60
    claim_gate_max_attempts: int = 2
    followup_delay_days: int = 3
    followup_delay_seconds: Optional[int] = None  # Override for E2E testing
    activity_max_attempts: int = 3
    review_timeout_hours: int = 48
    # fetch_author_thread's start-to-close timeout, sized from its X call
    # count (backend.author_thread.thread_step_timeout_sec). A watch started
    # before the field gives its Reviews the default caps' value.
    author_thread_timeout_sec: int = DEFAULT_AUTHOR_THREAD_TIMEOUT_SEC
    
    @staticmethod
    def from_settings(settings):
        """Create ReviewConfig from Settings."""
        return ReviewConfig(
            activity_timeout_short_sec=settings.activity_timeout_short_sec,
            activity_timeout_medium_sec=settings.activity_timeout_medium_sec,
            activity_timeout_long_sec=settings.activity_timeout_long_sec,
            claim_gate_max_attempts=settings.claim_gate_max_attempts,
            followup_delay_days=settings.followup_delay_days,
            followup_delay_seconds=settings.followup_delay_seconds,
            activity_max_attempts=settings.activity_max_attempts,
            review_timeout_hours=settings.review_timeout_hours,
            author_thread_timeout_sec=thread_step_timeout_sec(
                settings.author_thread_max_earlier, settings.author_thread_max_later
            ),
        )


@dataclass
class ReviewInput:
    """Input for Review workflow.

    Issue #23 (George's decision, 2026-11-25, option A): a TopicWatch starts
    each Review with post=None and the post's id, and the activities read the
    stored post, so no post text enters the Review's history. A Review whose
    input carries the post (every history recorded before) runs as before.
    The mode follows from the recorded input, so replay picks the same path.
    """
    
    post: Optional[Post]
    topic: str
    product_brief: str
    account: str
    confidence_threshold: float = CONFIDENCE_THRESHOLD  # dated in backend/config/confidence.py
    config: ReviewConfig = None
    # issue #12: the watch's "Product name" and "Also called" fields, for the
    # written-draft name trigger. Empty on Reviews started by a watch that
    # predates the fields: they stay in assembled mode.
    product_name: str = ""
    product_aliases: Optional[List[str]] = None
    # issue #12 (George's decision, 2026-11-25): the watch's "Key features"
    # field, the only source of feature terms. None on Reviews started by a
    # watch without it: no feature terms, and the card says so.
    key_features: Optional[List[str]] = None
    # issue #23: the target post's id; set from `post` when that is given
    post_id: str = ""
    # issue #41: the watch's "Product URL". The text-free activities append
    # it to a passing draft that names the product. None on Reviews started
    # by a watch without it: their drafts get no link, as before. A Review
    # whose input carries the post (recorded before issue #23) never has one.
    product_url: Optional[str] = None
    # issue #65: the watch's related links. The reply plan picks one, which
    # a passing draft that names the product gets instead of the product URL.
    # None on Reviews started by a watch without them.
    related_links: Optional[List[RelatedLink]] = None
    
    def __post_init__(self):
        """Default config if not provided."""
        if self.config is None:
            object.__setattr__(self, 'config', ReviewConfig())
        if self.post is not None and not self.post_id:
            self.post_id = self.post.id


@workflow.defn(name="Review")
class ReviewWorkflow:
    """
    Review workflow for a single post.
    
    Workflow ID: review:{account}:{post_id}
    
    Steps:
    1. Research the post
    1b. Plan the reply (issue #5): reply type, target point, product mention.
        The plan step also fixes the draft mode (issue #12)
    2. Draft a reply (steered by the plan)
    3. Run claim gate (assembled mode), or the product-claim check of the
       written text (written mode; ADR-0006 amendment 2026-11-24)
    4. Wait for human (approve/skip/edit/nudge)
    5. If approved, wait for confirm_posted with reply URL
    6. Start follow-up timer (3 days)
    7. Check for replies and resurface
    """
    
    def __init__(self):
        self.evidence: Optional[Evidence] = None
        self.status = "pending"
        self.approved = False
        self.confirmed = False
        self.skipped = False
        self.posted_url: Optional[str] = None
        self.reply_post_id: Optional[str] = None
        self.skip_reason: Optional[str] = None
        self.client_request_id: Optional[str] = None
        # R4-NN5: Store workflow metadata for get_card query
        self.workflow_id: Optional[str] = None
        self.created_at: Optional[str] = None
        # B9: Separate dedupe sets per handler
        self._approve_requests: set[str] = set()
        self._skip_requests: set[str] = set()
        self._edit_requests: set[str] = set()
        self._confirm_requests: set[str] = set()
        self._nudge_requests: set[str] = set()
        # Edit re-gate fields (ADR-0006 Amendment E)
        self.edited_text_gate_results: Optional[List[SentenceGateResult]] = None
        self.edited_text_gate_state: Optional[str] = None  # "passed", "failed", or "not_checked"
        # QA R12: edited_text_hash removed (dead code, see validate_approve)
        self.post_anyway: Optional[bool] = None
        self.post_anyway_failing_sentences: Optional[List[str]] = None
        # S-3: Concurrency guard for edit-in-flight (B3: counter instead of bool)
        self._edit_in_flight_count = 0
        # QA R13: Monotonic edit sequence to prevent stale card writes
        self._edit_seq = 0
        # issue #5: set once delete_post_text ran, so get_card stops returning
        # the post text and the reply plan's copied target_point
        self._post_text_removed = False
        # issue #5: nudges and edits change the draft across activity awaits;
        # validators use this to serialize them (and to block approve)
        self._nudge_in_flight_count = 0
        # issue #9: approve's target re-fetch (and any removal it triggers) is
        # in flight; validators block edits, nudges and other approves meanwhile
        self._approve_in_flight_count = 0
        # issue #9: set once the pending card is stored. Before that, approve's
        # re-fetch would find no card to remove the text from, and the card
        # stored afterwards would hold it.
        self._card_ready = False
        # issue #20: set once any card row (pending or skipped) is stored.
        # Until then get_card returns no post or evidence: there is no stored
        # row for a removal recorded elsewhere to be checked against.
        self._card_stored = False
        # issue #20: what a pending Review is doing before its card is stored
        # ("researching", "planning", "drafting"); get_card reports it then.
        # Plain state, no commands, so replaying old histories is unaffected.
        self._stage = "researching"
        # issue #12: the written check's result for each text this Review has
        # checked, by kind: ("draft", text) for the model's drafts and nudged
        # redrafts, ("edit", text) for founder edits (not held to the plan).
        # The checker is a model, so asking it twice about the same text
        # could give two answers. The first finished check stands, in every
        # path, so that the draft text and gate state still identify one
        # result, which is what approve's expected_draft relies on
        # (issue #15), and a repeated text costs no second call. A check that
        # could not run raises and is not kept: that text is checked again.
        self._written_checks: dict = {}
        # --- issue #23: a Review started with only a post id keeps its text
        # in the database. The workflow then holds what it branches on: the
        # draft's digest, mode and product decision, and the edit's counts.
        self._text_free = False
        self._has_draft = False
        self._draft_sha256 = ""
        self._draft_mode: Optional[str] = None
        self._mention_product: Optional[bool] = None
        self._edit_result_count = 0
        self._edit_failing_count = 0
        # issue #23: the stored check results a post_anyway approval
        # acknowledged (a copy of _edit_results_ref at approve)
        self._post_anyway_results_ref: Optional[dict] = None
        # Edit requests whose handler is still running (a duplicate waits)
        self._edit_requests_running: set[str] = set()
        # The stored results of the current edit's check, by slot name
        # ({"results_slot"} or {"check_slot"}); approve's post_anyway
        # rejection names them so the API shows that check's sentences
        self._edit_results_ref: Optional[dict] = None
        # The edit_seq of the edit whose write committed last: a write that
        # finishes later with a lower seq is stale (update_card ignores it)
        self._committed_edit_seq = 0

    def _build_card(self, workflow_id: str, post: Post, created_at: str) -> ReviewCard:
        """Helper to build a ReviewCard from current state (R4-B1: convert enum to str)."""
        return ReviewCard(
            workflow_id=workflow_id,
            post=post,
            evidence=self.evidence,
            status=self.status,  # R5-N1: Now using string literals, not enum
            created_at=created_at,
            updated_at=workflow.now().isoformat(),
            skip_reason=self.skip_reason if self.skipped else None,
            posted_url=self.posted_url,
            reply_post_id=self.reply_post_id,
            edited_text_gate_results=self.edited_text_gate_results,
            edited_text_gate_state=self.edited_text_gate_state,
            post_anyway=self.post_anyway,
            post_anyway_failing_sentences=self.post_anyway_failing_sentences,
        )

    async def _research_post(self, workflow_id: str, created_at: str) -> Optional[Evidence]:
        """Research post and return evidence, or None if skipped before drafting.

        Skips (issue #4) when a should-we-reply rule fired in research_post or
        the computed confidence is below the threshold.
        """
        input = self.input
        
        evidence = await workflow.execute_activity(
            "research_post",
            ResearchPostInput(
                post=input.post,
                topic=input.topic,
                product_brief=input.product_brief,
                idempotency_key=f"{input.post.id}:research",
            ),
            start_to_close_timeout=timedelta(seconds=input.config.activity_timeout_medium_sec),
            retry_policy=RetryPolicy(maximum_attempts=input.config.activity_max_attempts),
            result_type=Evidence,
        )
        
        workflow.logger.info(f"Research complete: confidence={evidence.confidence_score:.2f}")
        
        # --- Issue #4: decide whether to reply before any draft is made ---
        # research_post applied the skip rules in code (backend/gate/reply_fit.py)
        # and set evidence.skip_reason; then the computed confidence must clear
        # the threshold. Either way no draft_reply call is made.
        skip_reason = evidence.skip_reason
        # A research result recorded before the rules existed has no reply_fit
        # and an old-rule score. New workflow tasks skip it; replaying a history
        # that already went on to draft keeps the old path (no patch marker).
        if evidence.reply_fit is None and workflow.patched("issue-4-reply-fit-gate"):
            skip_reason = skip_reason or "Research predates the should-we-reply rules; not drafting"
        if not skip_reason and evidence.confidence_score < input.confidence_threshold:
            skip_reason = f"Low confidence: {evidence.confidence_score:.2f} < {input.confidence_threshold}"
        if skip_reason:
            self.status = "skipped"
            self.skipped = True
            self.skip_reason = skip_reason
            evidence.skip_reason = skip_reason
            self.evidence = evidence
            workflow.logger.info(f"Skipped before drafting: {skip_reason}")
            # --- end issue #4 block ---
            
            card = self._build_card(workflow_id, input.post, created_at)
            
            await workflow.execute_activity(
                store_card,
                StoreCardInput(card=card, idempotency_key=f"{workflow_id}:store:skip"),
                start_to_close_timeout=timedelta(seconds=input.config.activity_timeout_short_sec),
            )
            self._card_stored = True
            
            return None
        
        return evidence

    async def _plan_reply(self, evidence: Evidence, workflow_id: str, created_at: str) -> Optional[Evidence]:
        """
        Plan the reply before drafting (issue #5). Returns None if the post is skipped.
        
        The plan_reply activity asks the reply agent for a plan and validates it
        in code (target_point is a substring of the post; answer_question needs a
        question). An invalid plan is re-requested once with the errors as
        feedback; a second invalid plan skips the post with the reasons recorded.
        """
        input = self.input
        result: Optional[PlanReplyResult] = None
        feedback: Optional[List[str]] = None
        attempts = 0
        
        while attempts < REPLY_PLAN_MAX_ATTEMPTS:
            attempts += 1
            result = await workflow.execute_activity(
                "plan_reply",
                PlanReplyInput(
                    post=input.post,
                    evidence=evidence,
                    idempotency_key=f"{input.post.id}:plan:attempt{attempts}",
                    feedback=feedback,
                    product_name=input.product_name,
                ),
                start_to_close_timeout=timedelta(seconds=input.config.activity_timeout_long_sec),
                retry_policy=RetryPolicy(maximum_attempts=input.config.activity_max_attempts),
                result_type=PlanReplyResult,
            )
            if not result.errors:
                break
            workflow.logger.warning(f"Reply plan invalid on attempt {attempts}: {result.errors}")
            feedback = list(result.errors)
        
        evidence.reply_plan = result.plan
        evidence.reply_plan_errors = list(result.errors)
        evidence.reply_plan_attempts = attempts
        # issue #12: the draft mode comes from the plan_reply result, so it is
        # read from history on replay. A result recorded before the setting
        # existed has none, and that Review stays assembled: no patch marker
        # is needed, because every command below depends only on this value.
        evidence.draft_mode = result.draft_mode
        evidence.draft_mode_note = result.draft_mode_note
        
        if not result.errors and not result.skip_reason:
            workflow.logger.info(
                f"Reply plan: {result.plan.reply_type}, mention_product={result.plan.mention_product}"
            )
            return evidence
        
        if result.errors:
            skip_reason = f"Reply plan invalid after {attempts} attempts: " + "; ".join(result.errors[:3])
            store_key = f"{workflow_id}:store:plan_invalid"
        else:
            # A valid plan that a plan-stage skip rule rejects (needs_written_drafts);
            # the verdict comes from the plan_reply activity result.
            evidence.reply_plan_skip_rule = result.skip_rule
            skip_reason = result.skip_reason
            store_key = f"{workflow_id}:store:plan_skip"
        
        self.status = "skipped"
        self.skipped = True
        self.skip_reason = skip_reason
        evidence.skip_reason = skip_reason
        self.evidence = evidence
        workflow.logger.info(f"Skipped: {self.skip_reason}")
        
        card = self._build_card(workflow_id, input.post, created_at)
        await workflow.execute_activity(
            store_card,
            StoreCardInput(card=card, idempotency_key=store_key),
            start_to_close_timeout=timedelta(seconds=input.config.activity_timeout_short_sec),
        )
        self._card_stored = True
        return None

    def _draft_reply_input(
        self, evidence: Evidence, steer: Optional[str], key: str, plan: Optional[ReplyPlan]
    ) -> DraftReplyInput:
        """Input for draft_reply. A written-mode Review (issue #12) also sends
        the post, the brief and the product name; any other Review sends what
        it sent before the mode existed."""
        if evidence.draft_mode != DRAFT_MODE_WRITTEN:
            return DraftReplyInput(evidence=evidence, steer=steer, idempotency_key=key, plan=plan)
        input = self.input
        return DraftReplyInput(
            evidence=evidence,
            steer=steer,
            idempotency_key=key,
            plan=plan,
            draft_mode=DRAFT_MODE_WRITTEN,
            post=input.post,
            product_brief=input.product_brief,
            product_name=input.product_name,
            product_aliases=input.product_aliases,
            key_features=input.key_features,
        )

    async def _check_written_text(
        self, text: str, key: str, mention_product: Optional[bool]
    ) -> WrittenCheckResult:
        """Run the product-claim check of a written text (issue #12).

        The activity gets the text, the brief, the product name and the
        watch's key features. It is not given the post, the plan or the
        drafter's hints, only the plan's product decision (None for a founder
        edit).
        """
        input = self.input
        return await workflow.execute_activity(
            "check_written_draft",
            CheckWrittenDraftInput(
                text=text,
                product_brief=input.product_brief,
                product_name=input.product_name,
                idempotency_key=key,
                product_aliases=input.product_aliases,
                key_features=input.key_features,
                mention_product=mention_product,
                post_id=input.post.id,
            ),
            start_to_close_timeout=timedelta(seconds=input.config.activity_timeout_long_sec),
            retry_policy=RetryPolicy(maximum_attempts=input.config.activity_max_attempts),
            result_type=WrittenCheckResult,
        )

    async def _written_check(
        self, kind: str, text: str, key: str, mention_product: Optional[bool]
    ) -> WrittenCheckResult:
        """The check result of a text: asked once per kind, then reused
        (see _written_checks). `kind` is "draft" or "edit"."""
        result = self._written_checks.get((kind, text))
        if result is None:
            checked = await self._check_written_text(text, key, mention_product)
            # setdefault: if another update checked the same text meanwhile,
            # the result that finished first stands
            result = self._written_checks.setdefault((kind, text), checked)
        return result

    @staticmethod
    def _record_written_check(draft, result: WrittenCheckResult) -> None:
        """Put a written draft's check result on the draft (issue #12).

        claim_gate mirrors the outcome, so everything that reads a draft's
        gate verdict (the card, the skip path) works for both modes.
        """
        # One implementation with the text-free check activity (issue #23)
        record_written_check(draft, result)

    async def _draft_and_validate(self, evidence: Evidence, workflow_id: str, created_at: str) -> Optional[Evidence]:
        """Draft and check the reply; None if the post is skipped.

        issues #12, #22: draft_reply and check_written_draft refuse
        (PostRemoved) once the post's removal is recorded, for example by
        another account's Review while this one was still drafting. The
        Review then ends as skipped "post removed", with its card stored
        redacted, instead of failing. Before issue #22 an assembled draft
        was refused only when this Review's own card recorded the removal;
        either way the refusal ends here, so no patch is needed.
        """
        try:
            return await self._draft_and_check(evidence, workflow_id, created_at)
        except ActivityError as e:
            if not _is_post_removed(e):
                raise
        workflow.logger.warning(f"Post {self.input.post.id} was removed while its reply was drafted; skipping")
        await self._end_as_post_removed(workflow_id, created_at, evidence)
        return None

    async def _end_as_post_removed(
        self, workflow_id: str, created_at: str, evidence: Optional[Evidence]
    ) -> None:
        """End a Review whose input carries the post as skipped "post
        removed" before its pending card exists: store its card (redacted by
        store_card, since the removal is recorded). `evidence` is None when
        research itself was refused."""
        if evidence is None:
            evidence = Evidence(
                post_id=self.input.post.id,
                matched_topic=self.input.topic,
                why_it_fits="",
                confidence_score=0.0,
                confidence_inputs={},
                founder_materials=[],
            )
        self.status = "skipped"
        self.skipped = True
        self.skip_reason = POST_REMOVED_SKIP_REASON
        evidence.skip_reason = POST_REMOVED_SKIP_REASON
        # The drafts in progress are dropped: a written draft can quote the post
        evidence.draft = None
        self.evidence = evidence
        self._post_text_removed = True
        card = self._build_card(workflow_id, self.input.post, created_at)
        await workflow.execute_activity(
            store_card,
            StoreCardInput(card=card, idempotency_key=f"{workflow_id}:store:post_removed"),
            start_to_close_timeout=timedelta(seconds=self.input.config.activity_timeout_short_sec),
        )
        self._card_stored = True

    async def _draft_and_check(self, evidence: Evidence, workflow_id: str, created_at: str) -> Optional[Evidence]:
        """
        Draft reply with claim gate validation retries. Returns None if validation fails.
        
        Per ADR-0006 Amendment 2026-11-21:
        - First draft with no steer
        - On failure: exactly one redraft with per-sentence reasons as steer
        - Second failure: end as skipped with reasons recorded
        """
        input = self.input
        claim_gate_attempts = 0
        max_claim_gate_attempts = input.config.claim_gate_max_attempts
        # (sentence, reason) pairs from the last failed attempt: claim-gate
        # failures, preceded by reply-plan failures (issue #5) when there is a plan
        last_failures: List[tuple] = []
        
        while claim_gate_attempts < max_claim_gate_attempts:
            claim_gate_attempts += 1
            
            # Build steer from the last attempt's per-sentence failures
            # (shared with the text-free draft_reply, issue #23)
            steer = gate_steer(last_failures) if claim_gate_attempts > 1 else None
            
            # Draft reply
            evidence = await workflow.execute_activity(
                "draft_reply",
                self._draft_reply_input(
                    evidence,
                    steer,
                    f"{input.post.id}:draft:attempt{claim_gate_attempts}",
                    evidence.reply_plan,
                ),
                start_to_close_timeout=timedelta(seconds=input.config.activity_timeout_long_sec),
                retry_policy=RetryPolicy(maximum_attempts=input.config.activity_max_attempts),
                result_type=Evidence,
            )
            
            # issue #12: a written draft is checked by check_written_draft
            # instead of the claim gate (ADR-0006 amendment 2026-11-24, steps
            # 2-4). Failure handling is the same: a failed attempt is
            # redrafted once with the reasons as the steer, then skipped.
            if evidence.draft_mode == DRAFT_MODE_WRITTEN:
                if not evidence.draft:
                    last_failures = [("[reply]", "the draft is missing")]
                    continue
                check = await self._written_check(
                    "draft",
                    evidence.draft.text,
                    f"{input.post.id}:check:attempt{claim_gate_attempts}",
                    evidence.reply_plan.mention_product if evidence.reply_plan else None,
                )
                self._record_written_check(evidence.draft, check)
                last_failures = [("[reply plan]", r) for r in check.plan_failures] + [
                    (sentence, reason) for sentence, reason in check.failures
                ]
                if check.passed:
                    workflow.logger.info(f"Written draft passed its check on attempt {claim_gate_attempts}")
                    return evidence
                workflow.logger.warning(
                    f"Written draft failed its check on attempt {claim_gate_attempts}: {check.reasoning}"
                )
                continue
            
            # issue #5: does the draft follow the reply plan? The verdict comes
            # from the draft_reply activity result (draft.plan_conformance_failures,
            # kept separate from the claim-gate verdict) and is only consulted
            # when there is a plan, so pre-plan workflows replay as before. A
            # non-conforming draft counts as a failed attempt: one redraft with
            # the reasons as the steer, then skip. Plan reasons come first so
            # the steer and skip reason (cut to 3 entries) always carry them.
            plan_failures: List[tuple] = []
            if evidence.reply_plan is not None:
                reasons = (
                    list(evidence.draft.plan_conformance_failures)
                    if evidence.draft
                    else ["the draft is missing"]
                )
                plan_failures = [("[reply plan]", r) for r in reasons]
            
            # Run deterministic claim gate with segments
            if evidence.draft and evidence.draft.segments:
                claim_gate_result = await workflow.execute_activity(
                    claim_gate,
                    ClaimGateInput(
                        segments=evidence.draft.segments,
                        founder_materials=evidence.founder_materials,
                        idempotency_key=f"{input.post.id}:gate:attempt{claim_gate_attempts}",
                    ),
                    start_to_close_timeout=timedelta(seconds=input.config.activity_timeout_short_sec),
                )
                
                # Update evidence with gate result
                evidence.draft.claim_gate = claim_gate_result
                # Update draft text with properly constructed version from claim_gate
                if claim_gate_result.draft_text:
                    evidence.draft.text = claim_gate_result.draft_text
                # Update segments with processed versions (text filled in)
                evidence.draft.segments = claim_gate_result.segments
                last_failures = plan_failures + list(claim_gate_result.failed_sentences)
                
                if claim_gate_result.passed and not plan_failures:
                    workflow.logger.info(f"Claim gate passed on attempt {claim_gate_attempts}")
                    return evidence
                else:
                    workflow.logger.warning(
                        f"Draft failed on attempt {claim_gate_attempts}: "
                        f"{len(claim_gate_result.failed_sentences)} failed sentences, "
                        f"{len(plan_failures)} reply-plan failures"
                    )
            elif plan_failures:
                # issue #5: an empty draft under a plan is redrafted, not ended.
                # The claim gate did not run; say so instead of keeping the
                # adapter's placeholder result.
                last_failures = plan_failures
                if evidence.draft:
                    evidence.draft.claim_gate = ClaimGateResult(
                        passed=False,
                        segments=[],
                        failed_sentences=[],
                        reasoning="Claim gate not run: the draft has no segments",
                    )
                workflow.logger.warning(
                    f"Draft does not follow the reply plan on attempt {claim_gate_attempts}: {plan_failures}"
                )
            else:
                workflow.logger.error("No draft or segments generated")
                break
        
        # Skip if the draft failed after retries
        # Record the per-sentence reasons from the last attempt
        skip_reason = gate_skip_reason(last_failures)
        
        self.status = "skipped"
        self.skipped = True
        self.skip_reason = skip_reason
        self.evidence = evidence
        workflow.logger.info(f"Skipped: {skip_reason}")
        
        card = self._build_card(workflow_id, input.post, created_at)
        
        await workflow.execute_activity(
            store_card,
            StoreCardInput(card=card, idempotency_key=f"{workflow_id}:store:gate_fail"),
            start_to_close_timeout=timedelta(seconds=input.config.activity_timeout_short_sec),
        )
        self._card_stored = True

        return None

    # ---------- issue #23: Reviews that keep text out of their history ----------
    #
    # A Review started with post=None (by a TopicWatch since issue #23) never
    # holds the post, the evidence or a draft. Each activity reads what it
    # needs from the database (backend/review_docs.py) by the Review's slot
    # names and returns a summary. Slots:
    # - "evidence": the current evidence (research, then the plan, then the
    #   accepted draft, then edits and accepted nudges);
    # - "draft:attemptN", "nudge:<request id>": draft candidates.
    # The steps and their failure handling are the ones above; the comments
    # there apply.

    def _card_ref(self, status: str, skip_reason: Optional[str] = None, **fields) -> CardRef:
        return CardRef(
            post_id=self.input.post_id,
            evidence_slot=fields.pop("evidence_slot", EVIDENCE_SLOT),
            status=status,
            created_at=self.created_at,
            updated_at=workflow.now().isoformat(),
            skip_reason=skip_reason,
            **fields,
        )

    async def _store_card_ref(self, key: str, ref: CardRef) -> None:
        await workflow.execute_activity(
            store_card,
            StoreCardInput(card=None, idempotency_key=key, ref=ref),
            start_to_close_timeout=timedelta(seconds=self.input.config.activity_timeout_short_sec),
        )
        self._card_stored = True

    def _mark_skipped(self, reason: str) -> None:
        self.status = "skipped"
        self.skipped = True
        self.skip_reason = reason
        workflow.logger.info(f"Skipped: {reason}")

    async def _draft_card_text_free(self, workflow_id: str) -> bool:
        """Research, plan, draft and store the pending card; False if skipped.

        A removal recorded meanwhile (another account's Review of the post, or
        the eval re-fetch) makes the next activity refuse with PostRemoved:
        the Review then ends as skipped "post removed" (see
        _draft_and_validate), at any of these steps.
        """
        try:
            if not await self._research_text_free(workflow_id):
                return False
            if workflow.patched(AUTHOR_THREAD_PATCH_ID):
                # A query-only state, no command: histories without the
                # patch never reach it
                self._stage = "reading_thread"
                await self._read_author_thread()
            self._stage = "planning"
            if not await self._plan_text_free(workflow_id):
                return False
            self._stage = "drafting"
            slot = await self._draft_text_free(workflow_id)
            if slot is None:
                return False
            await self._store_card_ref(
                f"{workflow_id}:store:pending",
                # A founder skip during drafting is kept, as _build_card does
                self._card_ref(self.status, self.skip_reason, evidence_slot=slot, make_current=True),
            )
            return True
        except ActivityError as e:
            if not _is_post_removed(e):
                raise
        workflow.logger.warning(f"Post {self.input.post_id} was removed while its reply was prepared; skipping")
        self._mark_skipped(POST_REMOVED_SKIP_REASON)
        self._has_draft = False
        self._post_text_removed = True
        await self._store_card_ref(
            f"{workflow_id}:store:post_removed",
            self._card_ref("skipped", POST_REMOVED_SKIP_REASON, evidence_skip_reason=True, drop_draft=True),
        )
        return False

    async def _research_text_free(self, workflow_id: str) -> bool:
        input = self.input
        summary = await workflow.execute_activity(
            "research_post",
            ResearchPostInput(
                post=None,
                topic=input.topic,
                product_brief=input.product_brief,
                idempotency_key=f"{input.post_id}:research",
                post_id=input.post_id,
            ),
            start_to_close_timeout=timedelta(seconds=input.config.activity_timeout_medium_sec),
            retry_policy=RetryPolicy(maximum_attempts=input.config.activity_max_attempts),
            result_type=ResearchSummary,
        )
        workflow.logger.info(f"Research complete: confidence={summary.confidence_score:.2f}")
        # issue #4: a rule's reason (code-written), or the threshold
        skip_reason = summary.skip_reason
        if not skip_reason and summary.confidence_score < input.confidence_threshold:
            skip_reason = f"Low confidence: {summary.confidence_score:.2f} < {input.confidence_threshold}"
        if not skip_reason:
            return True
        self._mark_skipped(skip_reason)
        await self._store_card_ref(
            f"{workflow_id}:store:skip", self._card_ref("skipped", skip_reason, evidence_skip_reason=True)
        )
        return False

    async def _read_author_thread(self) -> None:
        """The author's thread around the post, stored on the evidence for the
        plan, the drafts and the card. The activity records a thread it could
        not read (budget, X errors on its last attempt) and succeeds; a
        failure it could not record (its last attempt timed out) leaves the
        evidence without a thread, and the Review drafts as before. A removal
        of the post fails it with PostRemoved, which ends the Review."""
        input = self.input
        try:
            summary = await workflow.execute_activity(
                "fetch_author_thread",
                FetchAuthorThreadInput(
                    post_id=input.post_id,
                    idempotency_key=f"{input.post_id}:author_thread",
                ),
                # Up to max_earlier + max_later + 1 sequential X calls
                start_to_close_timeout=timedelta(seconds=input.config.author_thread_timeout_sec),
                retry_policy=RetryPolicy(maximum_attempts=input.config.activity_max_attempts),
                result_type=AuthorThreadSummary,
            )
        except ActivityError as e:
            if _is_post_removed(e):
                raise
            workflow.logger.warning("Author thread not read; drafting without it")
            return
        workflow.logger.info(
            f"Author thread: {summary.status}, {summary.earlier_count} earlier, "
            f"{summary.later_count} later, {summary.x_reads} X reads"
        )

    async def _plan_text_free(self, workflow_id: str) -> bool:
        """issue #5's plan step; plan_reply writes the plan into the evidence."""
        input = self.input
        result: Optional[PlanReplyResult] = None
        feedback: Optional[List[str]] = None
        attempts = 0
        while attempts < REPLY_PLAN_MAX_ATTEMPTS:
            attempts += 1
            result = await workflow.execute_activity(
                "plan_reply",
                PlanReplyInput(
                    post=None,
                    evidence=None,
                    idempotency_key=f"{input.post_id}:plan:attempt{attempts}",
                    feedback=feedback,
                    product_name=input.product_name,
                    post_id=input.post_id,
                    attempt=attempts,
                    related_links=input.related_links,
                ),
                start_to_close_timeout=timedelta(seconds=input.config.activity_timeout_long_sec),
                retry_policy=RetryPolicy(maximum_attempts=input.config.activity_max_attempts),
                result_type=PlanReplyResult,
            )
            if not result.errors:
                break
            # The errors are code-written and never quote the post
            # (backend/planning/reply_plan_check.py)
            workflow.logger.warning(f"Reply plan invalid on attempt {attempts}: {result.errors}")
            feedback = list(result.errors)
        self._draft_mode = result.draft_mode
        self._mention_product = result.mention_product
        if not result.errors and not result.skip_reason:
            return True
        if result.errors:
            skip_reason = f"Reply plan invalid after {attempts} attempts: " + "; ".join(result.errors[:3])
            store_key = f"{workflow_id}:store:plan_invalid"
        else:
            skip_reason = result.skip_reason
            store_key = f"{workflow_id}:store:plan_skip"
        self._mark_skipped(skip_reason)
        await self._store_card_ref(store_key, self._card_ref("skipped", skip_reason, evidence_skip_reason=True))
        return False

    def _draft_input_text_free(self, key: str, source: str, out: str, **steer) -> DraftReplyInput:
        input = self.input
        return DraftReplyInput(
            evidence=None,
            idempotency_key=key,
            product_brief=input.product_brief,
            product_name=input.product_name,
            product_aliases=input.product_aliases,
            key_features=input.key_features,
            post_id=input.post_id,
            source_slot=source,
            out_slot=out,
            product_url=input.product_url,
            related_links=input.related_links,
            **steer,
        )

    async def _draft_text_free(self, workflow_id: str) -> Optional[str]:
        """_draft_and_check without the text: returns the slot of the
        accepted draft, or None after storing the skipped card."""
        input = self.input
        attempts = 0
        source = EVIDENCE_SLOT  # each redraft starts from the last attempt's result
        failed_slot = ""  # the last attempt whose failures are stored
        slot = EVIDENCE_SLOT
        while attempts < input.config.claim_gate_max_attempts:
            attempts += 1
            slot = f"draft:attempt{attempts}"
            draft = await workflow.execute_activity(
                "draft_reply",
                self._draft_input_text_free(
                    f"{input.post_id}:draft:attempt{attempts}",
                    source,
                    slot,
                    steer_from_slot=failed_slot if attempts > 1 else "",
                ),
                start_to_close_timeout=timedelta(seconds=input.config.activity_timeout_long_sec),
                retry_policy=RetryPolicy(maximum_attempts=input.config.activity_max_attempts),
                result_type=DraftSummary,
            )
            source = slot
            if draft.draft_mode == DRAFT_MODE_WRITTEN:
                if draft.has_draft:
                    check = await self._written_check_text_free(
                        slot, "draft", f"{input.post_id}:check:attempt{attempts}", self._mention_product,
                        record=True,
                    )
                    if check.passed:
                        workflow.logger.info(f"Written draft passed its check on attempt {attempts}")
                        self._accept_draft(_stored_draft_digest(check))
                        return slot
                    workflow.logger.warning(f"Written draft failed its check on attempt {attempts}")
                failed_slot = slot  # draft_reply stored a missing draft as a failure
                continue
            if draft.has_draft and draft.has_segments:
                gate = await self._gate_text_free(slot, f"{input.post_id}:gate:attempt{attempts}")
                failed_slot = slot
                if gate.passed and gate.plan_failure_count == 0:
                    workflow.logger.info(f"Claim gate passed on attempt {attempts}")
                    self._accept_draft(_stored_draft_digest(gate))
                    return slot
                workflow.logger.warning(
                    f"Draft failed on attempt {attempts}: {gate.failure_count} failures, "
                    f"{gate.plan_failure_count} reply-plan failures"
                )
            elif not draft.has_draft or draft.plan_failure_count:
                # issue #5: redrafted, not ended; the gate records "not run"
                if draft.has_draft:
                    await self._gate_text_free(slot, f"{input.post_id}:gate:attempt{attempts}")
                failed_slot = slot
                workflow.logger.warning(f"Draft does not follow the reply plan on attempt {attempts}")
            else:
                workflow.logger.error("No draft or segments generated")
                break
        self._mark_skipped(gate_skip_reason([]))
        await self._store_card_ref(
            f"{workflow_id}:store:gate_fail",
            self._card_ref(
                "skipped", gate_skip_reason([]), evidence_slot=slot, skip_reason_from_slot=failed_slot
            ),
        )
        return None

    def _accept_draft(self, digest: str) -> None:
        self._has_draft = True
        self._draft_sha256 = digest

    async def _gate_text_free(self, slot: str, key: str) -> GateSummary:
        return await workflow.execute_activity(
            claim_gate,
            ClaimGateInput(
                segments=[], founder_materials=[], idempotency_key=key, post_id=self.input.post_id, slot=slot,
                product_url=self.input.product_url,
            ),
            start_to_close_timeout=timedelta(seconds=self.input.config.activity_timeout_short_sec),
            result_type=GateSummary,
        )

    async def _written_check_text_free(
        self,
        source_slot: str,
        kind: str,
        key: str,
        mention_product: Optional[bool],
        record: bool = False,
        founder_text: bool = False,
    ) -> GateSummary:
        """check_written_draft on a stored text. The activity keeps the first
        finished result per (kind, text digest), as _written_checks does."""
        input = self.input
        return await workflow.execute_activity(
            "check_written_draft",
            CheckWrittenDraftInput(
                text="",
                product_brief=input.product_brief,
                product_name=input.product_name,
                idempotency_key=key,
                product_aliases=input.product_aliases,
                key_features=input.key_features,
                mention_product=mention_product,
                post_id=input.post_id,
                source_slot=source_slot,
                source_is_founder_text=founder_text,
                kind=kind,
                record_slot=source_slot if record else "",
                product_url=input.product_url,
                related_links=input.related_links,
            ),
            start_to_close_timeout=timedelta(seconds=input.config.activity_timeout_long_sec),
            retry_policy=RetryPolicy(maximum_attempts=input.config.activity_max_attempts),
            result_type=GateSummary,
        )

    # ---------- end issue #23 block ----------

    async def _wait_for_decision(self, workflow_id: str) -> Optional[str]:
        """Wait for human decision (approve/skip). Returns None if timed out."""
        input = self.input
        timeout_hours = input.config.review_timeout_hours
        workflow.logger.info(f"Waiting for human decision ({timeout_hours}h timeout)")
        
        try:
            await workflow.wait_condition(
                lambda: self.approved or self.skipped,
                timeout=timedelta(hours=timeout_hours),
            )
            timed_out = False
        except asyncio.TimeoutError:
            timed_out = True

        # issue #9: an approve whose target re-fetch is still running must
        # finish (approve, or remove the text) before the workflow decides, or
        # Temporal would abandon it with a 404's removal undone. Without a
        # re-fetch in flight (always so on old histories) this adds no commands.
        if self._approve_in_flight_count > 0:
            await workflow.wait_condition(lambda: self._approve_in_flight_count == 0)

        decided_at_deadline = (
            timed_out
            and (self.approved or self.skipped)
            and workflow.patched(DECISION_AT_DEADLINE_PATCH_ID)
        )
        if timed_out and not decided_at_deadline:
            self.status = "expired"
            workflow.logger.info(f"Review expired after {timeout_hours}h")
            
            await workflow.execute_activity(
                update_card,
                UpdateCardInput(
                    workflow_id=workflow_id,
                    idempotency_key=f"{workflow_id}:update:expire",
                    status="expired",
                ),
                start_to_close_timeout=timedelta(seconds=QUICK_ACTIVITY_TIMEOUT_SEC),
            )
            
            return "expired"
        
        if self.skipped:
            workflow.logger.info("Skipped by founder")
            if workflow.patched(PERSIST_FOUNDER_SKIP_PATCH_ID):
                await workflow.execute_activity(
                    update_card,
                    UpdateCardInput(
                        workflow_id=workflow_id,
                        idempotency_key=f"{workflow_id}:update:skip",
                        status="skipped",
                        skip_reason=self.skip_reason,
                    ),
                    start_to_close_timeout=timedelta(seconds=QUICK_ACTIVITY_TIMEOUT_SEC),
                )
            return "skipped"
        
        return None

    @workflow.run
    async def run(self, input: ReviewInput) -> str:
        """Run the review workflow."""
        workflow.logger.info(f"Starting review for post {input.post_id}")
        
        # Determinism: Store input for access in handlers
        self.input = input
        # issue #23: fixed by the recorded input (see ReviewInput)
        self._text_free = input.post is None
        
        # R4-NN5: Store for get_card query
        self.workflow_id = workflow.info().workflow_id
        self.created_at = workflow.now().isoformat()
        
        workflow_id = self.workflow_id
        created_at = self.created_at
        
        if self._text_free:
            # issue #23: steps 1-2 and the pending card, without the text
            if not await self._draft_card_text_free(workflow_id):
                return "skipped"
            self._card_ready = True
        else:
            result = await self._draft_card(workflow_id, created_at)
            if result is not None:
                return result
        
        return await self._after_card_stored(workflow_id)

    async def _draft_card(self, workflow_id: str, created_at: str) -> Optional[str]:
        """Steps 1-2 and the pending card for a Review whose input carries the
        post (histories recorded before issue #23). None once the card is
        stored, else the workflow result."""
        input = self.input
        evidence: Optional[Evidence] = None
        try:
            # Step 1: Research
            evidence = await self._research_post(workflow_id, created_at)
            if evidence is None:
                return "skipped"

            # Step 1b: Plan the reply (issue #5). Guarded by a patch so Review
            # workflows started before this step replay unchanged.
            if workflow.patched(REPLY_PLAN_PATCH_ID):
                self._stage = "planning"
                planned = await self._plan_reply(evidence, workflow_id, created_at)
                if planned is None:
                    return "skipped"
                evidence = planned
        except ActivityError as e:
            # issue #22: the post's removal was recorded (by another account's
            # Review of it, or the eval re-fetch) before this step's model call
            if not (_is_post_removed(e) and workflow.patched(REMOVAL_BEFORE_DRAFT_PATCH_ID)):
                raise
            workflow.logger.warning(f"Post {input.post.id} was removed before its reply was drafted; skipping")
            await self._end_as_post_removed(workflow_id, created_at, evidence)
            return "skipped"

        # Step 2: Draft (with claim gate retry logic)
        self._stage = "drafting"
        evidence = await self._draft_and_validate(evidence, workflow_id, created_at)
        if evidence is None:
            return "skipped"
        
        self.evidence = evidence
        
        # Store pending card
        card = self._build_card(workflow_id, input.post, created_at)
        
        await workflow.execute_activity(
            store_card,
            StoreCardInput(card=card, idempotency_key=f"{workflow_id}:store:pending"),
            start_to_close_timeout=timedelta(seconds=input.config.activity_timeout_short_sec),
        )
        self._card_ready = True
        self._card_stored = True
        return None

    async def _after_card_stored(self, workflow_id: str) -> str:
        """Steps 3-6, for both kinds of Review."""
        input = self.input
        # Step 3: Wait for human decision
        result = await self._wait_for_decision(workflow_id)
        if result:
            return result
        
        # Handle approval (approved is True at this point)
        workflow.logger.info(f"Approved by founder")
        
        # Update to approved status (including post_anyway if used)
        await workflow.execute_activity(
            update_card,
            UpdateCardInput(
                workflow_id=workflow_id,
                idempotency_key=f"{workflow_id}:update:approve",
                status="approved",
                posted_url=self.posted_url,
                post_anyway=self.post_anyway,
                post_anyway_failing_sentences=self.post_anyway_failing_sentences,
                # issue #23: the failing sentences are read from the card
                post_id=self.input.post_id if self._post_anyway_results_ref else "",
                post_anyway_results_slot=(self._post_anyway_results_ref or {}).get("results_slot", ""),
                post_anyway_check_slot=(self._post_anyway_results_ref or {}).get("check_slot", ""),
            ),
            start_to_close_timeout=timedelta(seconds=10),
        )
        
        # Step 4: Wait for confirm_posted and update completion
        timeout_hours = input.config.review_timeout_hours
        workflow.logger.info(f"Waiting for reply URL confirmation ({timeout_hours}h timeout)")
        
        try:
            await workflow.wait_condition(
                lambda: self.confirmed,
                timeout=timedelta(hours=timeout_hours),
            )
        except asyncio.TimeoutError:
            self.status = "approved_not_confirmed"
            workflow.logger.info(f"Approved but not confirmed after {timeout_hours}h")
            
            await workflow.execute_activity(
                update_card,
                UpdateCardInput(
                    workflow_id=workflow_id,
                    idempotency_key=f"{workflow_id}:update:not_confirmed",
                    status="approved_not_confirmed",
                ),
                start_to_close_timeout=timedelta(seconds=QUICK_ACTIVITY_TIMEOUT_SEC),
            )
            
            return "approved_not_confirmed"
        
        # Step 5: Start follow-up timer (from config) - cannot be cancelled (R4-SF2)
        if input.config.followup_delay_seconds is not None:
            followup_seconds = input.config.followup_delay_seconds
            workflow.logger.info(f"Confirmed reply {self.reply_post_id}, starting {followup_seconds}s follow-up timer")
        else:
            followup_delay = input.config.followup_delay_days
            followup_seconds = followup_delay * SECONDS_PER_DAY
            workflow.logger.info(f"Confirmed reply {self.reply_post_id}, starting {followup_delay}d follow-up timer")
        
        # Wait for follow-up delay
        await asyncio.sleep(followup_seconds)
        workflow.logger.info("Follow-up timer completed")
        
        # Step 6: Check for follow-up replies (capped)
        workflow.logger.info("Follow-up timer fired, checking for replies")
        
        if self._text_free:
            # issue #23: the replies (other people's posts) go straight to the card
            count = await workflow.execute_activity(
                "check_followup",
                CheckFollowupInput(
                    reply_post_id=self.reply_post_id,
                    idempotency_key=f"{workflow_id}:followup",
                    store_on_card=True,
                ),
                start_to_close_timeout=timedelta(seconds=input.config.activity_timeout_medium_sec),
                retry_policy=RetryPolicy(maximum_attempts=input.config.activity_max_attempts),
                result_type=int,
            )
            workflow.logger.info(f"Found {count} follow-up replies")
            # The query reports this state over the stored row (issue #23)
            self.status = "followup_due"
            await workflow.execute_activity(
                update_card,
                UpdateCardInput(
                    workflow_id=workflow_id,
                    idempotency_key=f"{workflow_id}:update:followup_due",
                    status="followup_due",
                ),
                start_to_close_timeout=timedelta(seconds=10),
            )
            return "followup_due"
        
        followup_posts = await workflow.execute_activity(
            "check_followup",
            CheckFollowupInput(
                reply_post_id=self.reply_post_id,
                idempotency_key=f"{workflow_id}:followup",
            ),
            start_to_close_timeout=timedelta(seconds=input.config.activity_timeout_medium_sec),
            retry_policy=RetryPolicy(maximum_attempts=input.config.activity_max_attempts),
            result_type=List[Post],
        )
        
        workflow.logger.info(f"Found {len(followup_posts)} follow-up replies")
        
        # Update card with followup_due status and replies (no auto-draft)
        followup_replies = [
            {
                "id": p.id,
                "text": p.text,
                "author": p.author.username,
                "url": p.url,
            }
            for p in followup_posts
        ]
        
        await workflow.execute_activity(
            update_card,
            UpdateCardInput(
                workflow_id=workflow_id,
                idempotency_key=f"{workflow_id}:update:followup_due",
                status="followup_due",
                followup_replies=followup_replies,
            ),
            start_to_close_timeout=timedelta(seconds=10),
        )
        
        return "followup_due"
    
    @workflow.update
    async def approve(
        self,
        posted_url: str,
        client_request_id: str,
        post_anyway: bool = False,
        expected_draft: Optional[dict] = None,
    ) -> str:
        """
        Approve update - founder will post this.
        
        Per ADR-0004: approve just yields the copy text.
        The founder posts manually and then calls confirm_posted.
        
        Per ADR-0006 Amendment E: If edited text failed re-gate, requires post_anyway=True.
        Validator rejects approve without post_anyway when edited text fails gate.

        expected_draft (issue #15 review): {"text", "gate_state"} of the draft
        the founder saw; only the validator reads it. Approvals recorded with
        three arguments replay with the default.
        """
        # Deduplicate (B9: per-handler set)
        if client_request_id in self._approve_requests:
            workflow.logger.info(f"Ignoring duplicate approve: {client_request_id}")
            return "Approved"
        
        workflow.logger.info(f"Received approve (post_anyway={post_anyway})")
        self._approve_requests.add(client_request_id)

        # issue #9: re-fetch the target post before the first approval (removal
        # duty, ADR-0006/0086). Approvals recorded before this step replay
        # without it (no patch marker in their history).
        if self.status == "pending" and workflow.patched(TARGET_REFETCH_PATCH_ID):
            try:
                await self._refetch_target_before_approve(client_request_id)
            except Exception:
                # Not approved: a retry with the same request id must run again
                # rather than report "Approved" through the dedupe path.
                self._approve_requests.discard(client_request_id)
                raise

        self.approved = True
        self.posted_url = posted_url
        self.status = "approved"
        self.post_anyway = post_anyway if post_anyway else None
        
        # If post_anyway was used, record the failing sentences
        if post_anyway and self._text_free:
            # issue #23: update_card reads them from the stored results of
            # the check the founder acknowledged, named here, so a later draft
            # change cannot alter what is recorded
            self._post_anyway_results_ref = dict(self._edit_results_ref) if self._edit_results_ref else None
        elif post_anyway and self.edited_text_gate_results:
            failing = [r.sentence for r in self.edited_text_gate_results if not r.passed]
            self.post_anyway_failing_sentences = failing
            workflow.logger.info(f"Approved with post_anyway: {len(failing)} failing sentences")
        
        return "Approved"

    async def _refetch_target_before_approve(self, client_request_id: str) -> None:
        """Re-fetch the target post for approve (issue #9); raise if not approvable.

        A 404 removes the post text and the model-written copies of it, ends the
        Review as skipped ("post removed") and fails the update with type
        PostRemoved. The in-flight count keeps edits, nudges and other approves
        out until the re-fetch and any removal finish.
        """
        self._approve_in_flight_count += 1
        try:
            found = await self._refetch_target(f"approve:{client_request_id}")
        finally:
            self._approve_in_flight_count -= 1
        if not found:
            raise ApplicationError(POST_REMOVED_SKIP_REASON, type=POST_REMOVED_ERROR, non_retryable=True)
        if self.status != "pending":
            # The founder skipped, or the review expired, during the re-fetch
            # Handler-body failures keep their pre-issue-#15 shape (they are
            # recorded as update outcomes); the API reports an untyped one as
            # 422 "rejected"
            raise ApplicationError(f"Cannot approve in status {self.status}", non_retryable=True)

    async def _refetch_target(self, key: str) -> bool:
        """Look up the target post again (issue #9). Returns False after a 404.

        Uses the lookup_post activity, which reserves one X read through
        backend.budget before the call; activity retries reuse that
        reservation, and over budget it raises (never reports not-found).
        On a 404 the removal duty runs before returning.
        """
        workflow_id = workflow.info().workflow_id
        post = await workflow.execute_activity(
            "lookup_post",
            LookupPostInput(
                post_id=self.input.post_id,
                idempotency_key=f"{workflow_id}:refetch_target:{key}",
                # issue #23: only whether it is there
                summary_only=self._text_free,
            ),
            # Longer than HttpXClient's 30 s request timeout
            start_to_close_timeout=timedelta(seconds=self.input.config.activity_timeout_long_sec),
            retry_policy=RetryPolicy(maximum_attempts=self.input.config.activity_max_attempts),
            result_type=Optional[PostLookup] if self._text_free else Optional[Post],
        )
        if post is not None:
            return True
        workflow.logger.warning(f"Target post {self.input.post_id} not found on re-fetch (404); removing its text")
        await self._remove_target_post_text()
        return False

    async def _remove_target_post_text(self) -> None:
        """Removal duty for a 404 on the target post (ADR-0006/0086, issue #9).

        delete_post_text replaces the stored post text and every evidence copy
        of it (redact_post_text_copies: why_it_fits, the problem span, the plan
        target point, ...) and marks the card, on every stored card of this
        post; get_card applies the same redaction. A pending Review (or one
        the founder skipped meanwhile) then ends as skipped "post removed". The
        card is written before the state changes, so the main loop cannot
        finish the workflow with the card still pending.
        """
        workflow_id = workflow.info().workflow_id
        await workflow.execute_activity(
            delete_post_text,
            DeletePostTextInput(
                workflow_id=workflow_id,
                idempotency_key=f"{workflow_id}:delete_text:target",
                post_id=self.input.post_id,
            ),
            start_to_close_timeout=timedelta(seconds=self.input.config.activity_timeout_short_sec),
        )
        self._post_text_removed = True
        self._has_draft = self._has_draft and not self._text_free
        # Pending, or skipped by the founder during the re-fetch (the main loop
        # waits for this handler): either way the card ends as "post removed".
        if self.status not in ("pending", "skipped"):
            return
        await workflow.execute_activity(
            update_card,
            UpdateCardInput(
                workflow_id=workflow_id,
                idempotency_key=f"{workflow_id}:update:post_removed",
                status="skipped",
                skip_reason=POST_REMOVED_SKIP_REASON,
            ),
            start_to_close_timeout=timedelta(seconds=self.input.config.activity_timeout_short_sec),
        )
        self.status = "skipped"
        self.skipped = True
        self.skip_reason = POST_REMOVED_SKIP_REASON
        if self.evidence:
            self.evidence.skip_reason = POST_REMOVED_SKIP_REASON

    @approve.validator
    def validate_approve(
        self,
        posted_url: str,
        client_request_id: str,
        post_anyway: bool = False,
        expected_draft: Optional[dict] = None,
    ) -> None:
        """
        Validator for approve Update.
        
        Per ADR-0006 Amendment E + QA R11 B2/C fixes:
        - Rejects approve without post_anyway=True when edited text fails gate or is not_checked
        - B2: Validates gate results correspond to CURRENT text (via hash)
        - B3: Uses counter instead of bool for edit-in-flight check
        - S-3: Concurrency guard - rejects if edit is in flight
        Rejections are typed for the API (issue #15, see NOT_READY_ERROR).
        """
        if self.status not in ["pending", "approved"]:
            raise _rejection(f"Cannot approve in status {self.status}", INVALID_STATE_ERROR)

        # issue #9: nothing to approve until the draft card is stored (a
        # Review starts as "pending" while it is still researching/drafting).
        # Validators do not run when an accepted update replays. issue #20: the
        # card row is written inside store_card, and this flag is set only when
        # the workflow handles that activity's completion, so for a moment the
        # UI can show a card this rejects: NotReady tells it to retry.
        if not self._card_ready:
            raise _rejection("Cannot approve before the draft card is ready", NOT_READY_ERROR)

        # S-3 + B3: Reject if any edit is currently in flight (count > 0)
        if self._edit_in_flight_count > 0:
            raise _rejection("Cannot approve while edit gate is in progress. Retry after edit completes.", BUSY_ERROR)

        # issue #5: likewise, do not approve a draft a nudge is about to replace
        if self._nudge_in_flight_count > 0:
            raise _rejection("Cannot approve while a nudge is in progress. Retry after it completes.", BUSY_ERROR)

        # issue #9: one approve at a time (its target re-fetch awaits an activity)
        if self._approve_in_flight_count > 0:
            raise _rejection(
                "Cannot approve while another approval is in progress. Retry after it completes.", BUSY_ERROR
            )

        if posted_url and (not isinstance(posted_url, str) or not _HTTPS_URL_RE.match(posted_url)):
            raise _rejection("Invalid posted URL: must be an https:// URL", INVALID_REQUEST_ERROR)

        # issue #15 review: the founder approves the draft they saw (ADR-0004),
        # and a post_anyway acknowledges that draft's gate result. If either
        # changed since (an edit or nudge from elsewhere, a reload that has
        # not arrived, the same text re-gated after a "not_checked"), refuse
        # rather than approve what nobody has seen. The re-gate of a given
        # text is deterministic apart from "not_checked", so text and gate
        # state identify the result. (In written mode the check is a model
        # call; the Review keeps the first result per text for drafts and for
        # edits, _written_checks, so this holds there too: a null gate state
        # names the one check of that draft text, a non-null one the one
        # check of that edited text.) Callers that send none are not checked.
        if expected_draft is not None and not self._names_current_draft(expected_draft):
            raise _rejection(
                "The draft changed since it was shown. Review the current draft and approve again.",
                DRAFT_CHANGED_ERROR,
            )

        # QA R12: Hash check removed (dead code).
        # The edit Update atomically sets both draft.text and edited_text_hash from the same
        # new_text. There is no path to tamper with draft.text after gating without calling
        # edit again (which would recompute the hash). Temporal's deterministic replay protects
        # workflow state. No honest tamper path exists, so the check could never fail.
        
        # B2 + C: Check if edited text exists and require post_anyway for failed/not_checked states
        if self.edited_text_gate_state:
            # C: Require post_anyway=True for both failed and not_checked states
            if self.edited_text_gate_state in ["failed", "not_checked"] and not post_anyway:
                # issue #15: the details carry what the UI's override prompt
                # shows. issue #23: a text-free Review does not hold the
                # sentences; the API adds them from the stored card.
                failing = [r.sentence for r in (self.edited_text_gate_results or []) if not r.passed]
                failing_count = self._edit_failing_count if self._text_free else len(failing)
                details = {"gate_state": self.edited_text_gate_state, "failing_sentences": failing}
                if self._text_free and self._edit_results_ref:
                    details["results_ref"] = dict(self._edit_results_ref)
                if self.edited_text_gate_state == "failed":
                    raise _rejection(
                        f"Edited text has {failing_count} failing sentence(s). "
                        f"Set post_anyway=true to approve anyway.",
                        POST_ANYWAY_REQUIRED_ERROR,
                        details,
                    )
                else:  # not_checked
                    raise _rejection(
                        "Edited text gate check failed (retries exhausted). "
                        "Set post_anyway=true to approve anyway.",
                        POST_ANYWAY_REQUIRED_ERROR,
                        details,
                    )
    
    def _names_current_draft(self, expected: dict) -> bool:
        """Whether approve's expected_draft names the current draft and gate
        state (issue #15 review). issue #23: the API sends the draft's
        digest ("text_sha256"), so the text stays out of history; a Review
        that holds its draft text compares the digest of it. A caller that
        sends "text" is compared on the text, as before."""
        if expected.get("gate_state") != self.edited_text_gate_state:
            return False
        if self._text_free:
            current_digest = self._draft_sha256 if self._has_draft else None
            if "text_sha256" in expected:
                return expected.get("text_sha256") == current_digest
            text = expected.get("text")
            return (text_digest(text) if text is not None else None) == current_digest
        current = self.evidence.draft.text if self.evidence and self.evidence.draft else None
        if "text_sha256" in expected:
            return expected.get("text_sha256") == (text_digest(current) if current is not None else None)
        return expected.get("text") == current

    @workflow.signal
    async def skip(self, reason: str, client_request_id: str):
        """Skip signal - founder declines to post."""
        # Deduplicate (B9: per-handler set)
        if client_request_id in self._skip_requests:
            workflow.logger.info(f"Ignoring duplicate skip signal: {client_request_id}")
            return
        
        workflow.logger.info(f"Received skip signal")
        self._skip_requests.add(client_request_id)
        
        self.skipped = True
        self.skip_reason = reason
        self.status = "skipped"
    
    @workflow.update
    async def confirm_posted(self, reply_url: str, client_request_id: str) -> str:
        """
        Confirm posted Update - verify the reply was actually posted.
        
        Parses reply post ID from URL, verifies it's a reply to our target post.
        Returns success message or raises error if invalid.
        """
        # Deduplicate (B9: per-handler set)
        if client_request_id in self._confirm_requests:
            workflow.logger.info(f"Ignoring duplicate confirm_posted: {client_request_id}")
            return f"Already confirmed reply {self.reply_post_id}"
        
        workflow.logger.info(f"Received confirm_posted: {reply_url}")
        
        self._confirm_requests.add(client_request_id)
        try:
            return await self._run_confirm_posted(reply_url, client_request_id)
        except Exception:
            # A failed confirmation is not "done": a retry with the same request
            # id must check again, not report "Already confirmed" (issue #5
            # review; these failures used to leave the update unresolved).
            self._confirm_requests.discard(client_request_id)
            raise
    
    async def _run_confirm_posted(self, reply_url: str, client_request_id: str) -> str:
        """Body of the confirm_posted update."""
        # Histories recorded before the patch parse the URL and check the
        # reply's conversation_id as main did; the marker (recorded before the
        # lookup is scheduled) selects the validated parse and the direct-reply
        # check
        direct_reply_check = workflow.patched(CONFIRM_DIRECT_REPLY_PATCH_ID)
        reply_post_id = _reply_post_id_from_url(reply_url, validated_path=direct_reply_check)
        summary_lookup = self._text_free or direct_reply_check
        
        # Lookup the reply post to verify it exists
        reply_post = await workflow.execute_activity(
            "lookup_post",
            LookupPostInput(
                post_id=reply_post_id,
                idempotency_key=f"{workflow.info().workflow_id}:confirm:{reply_post_id}",
                # issue #23: the founder's reply is a post too; only its
                # conversation is needed. With the patch also in a Review whose
                # input carries the post: a pasted URL can name someone else's
                # post, whose text must not enter the history either
                summary_only=summary_lookup,
                author_account=self.input.account if direct_reply_check else "",
            ),
            start_to_close_timeout=timedelta(seconds=self.input.config.activity_timeout_short_sec),
            retry_policy=RetryPolicy(maximum_attempts=self.input.config.activity_max_attempts),
            result_type=Optional[PostLookup] if summary_lookup else Optional[Post],
        )
        
        if not reply_post:
            # A missing *reply* says nothing about the target post, so its text
            # stays (the removal duty, ADR-0006/0086, is about a 404 on the
            # target itself). Histories recorded before this fix scheduled
            # delete_post_text here; the patch keeps them replaying.
            if not workflow.patched(KEEP_TARGET_ON_REPLY_404_PATCH_ID):
                workflow.logger.warning(f"Reply post {reply_post_id} not found (404), deleting post text")
                
                from backend.activities import DeletePostTextInput, delete_post_text
                
                await workflow.execute_activity(
                    delete_post_text,
                    DeletePostTextInput(
                        workflow_id=workflow.info().workflow_id,
                        idempotency_key=f"{workflow.info().workflow_id}:delete_text:{reply_post_id}",
                    ),
                    start_to_close_timeout=timedelta(seconds=self.input.config.activity_timeout_short_sec),
                )
                self._post_text_removed = True
            else:
                workflow.logger.warning(f"Reply post {reply_post_id} not found (404)")
            
            # A plain ValueError raised in an update handler body (not a
            # validator) fails the workflow task and retries it forever, so the
            # update never resolves. ApplicationError fails just the update.
            raise ApplicationError(
                f"Reply post {reply_post_id} not found (deleted or 404)", non_retryable=True
            )
        
        # Verify it's a reply to our target post
        target_id = self.input.post_id if self._text_free else self.evidence.post_id
        if direct_reply_check:
            self._check_direct_reply_by_account(reply_post, reply_post_id, target_id)
        elif reply_post.conversation_id != target_id:
            # The check as recorded before the patch (main 9da2078): replays
            # of those histories must take the same branch
            raise ApplicationError(
                f"Post {reply_post_id} (conversation_id={reply_post.conversation_id}) "
                f"is not a reply to target post {target_id}",
                non_retryable=True,
            )
        
        workflow.logger.info(f"Confirmed reply {reply_post_id} is valid")
        
        self.confirmed = True
        self.reply_post_id = reply_post_id
        
        # Update card with reply_post_id
        await workflow.execute_activity(
            update_card,
            UpdateCardInput(
                workflow_id=workflow.info().workflow_id,
                idempotency_key=f"{workflow.info().workflow_id}:update:reply_id:{client_request_id}",
                reply_post_id=reply_post_id,
            ),
            start_to_close_timeout=timedelta(seconds=10),
        )
        
        return f"Confirmed reply {reply_post_id}"
    
    def _check_direct_reply_by_account(self, reply_post: PostLookup, reply_post_id: str, target_id: str) -> None:
        """Raise unless reply_post replies to target_id and is the watch account's.

        In X API v2 every post in a thread carries the root's conversation_id,
        so only the "replied_to" parent identifies a direct reply. The author
        is checked when the lookup reports one (the real client always does;
        the fake client only when given a founder handle). The Review gets
        only the activity's verdict (PostLookup.by_author_account), not the
        author's handle (issue #23).
        """
        # PostLookup (text-free) has "" for "not a reply"; Post has None
        parent_id = reply_post.replied_to_id or None
        if parent_id != target_id:
            raise ApplicationError(
                f"Post {reply_post_id} is not a reply to target post {target_id} "
                f"(it replies to {f'post {parent_id}' if parent_id else 'no post'})",
                non_retryable=True,
            )
        account = (self.input.account or "").strip().lstrip("@")
        if not account:
            # Nothing to check the author against (a watch started with a
            # blank account): do not confirm someone else's reply
            raise ApplicationError(
                f"Cannot confirm post {reply_post_id}: this watch has no X account to check its author against",
                non_retryable=True,
            )
        if reply_post.by_author_account is False:
            raise ApplicationError(
                f"Post {reply_post_id} is not a reply to target post {target_id} "
                f"by this watch's account @{account}",
                non_retryable=True,
            )

    @confirm_posted.validator
    def validate_confirm_posted(self, reply_url: str, client_request_id: str) -> None:
        """Validator for confirm_posted Update - checks state and URL format. S-4: Fix .value reference."""
        # Check state
        if not self.approved:
            raise _rejection("Cannot confirm: draft not approved yet", INVALID_STATE_ERROR)

        # S-4: status is already a string, not an enum
        if self.status != "approved":
            raise _rejection(f"Cannot confirm in status {self.status}", INVALID_STATE_ERROR)

        # Validate URL format (must be an https:// x.com or twitter.com status URL)
        if not isinstance(reply_url, str) or not X_POST_URL_RE.match(reply_url):
            raise _rejection(f"Invalid X post URL: {reply_url}", INVALID_REQUEST_ERROR)
    
    @workflow.update
    async def edit(self, new_text: str, client_request_id: str, text_ref: Optional[dict] = None) -> str:
        """
        Edit update - founder edits the draft text.
        
        Re-gate the edited text per ADR-0006 Amendment E + QA R11 B2/B3/C fixes:
        - B2: Don't commit text until gate returns; record failures instead of raising
        - B3: Use counter for edit-in-flight (two concurrent edits)
        - C: Handle activity errors → record "not_checked" state
        Results stored for evidence trail; not a hard block (approve requires post_anyway if fails/not_checked).
        
        QA R12: Concurrent edits resolve as last-writer-wins by finish order. Each edit
        runs its gate independently; the last to complete sets the final draft.text and
        gate state. This is documented in ADR-0006.

        issue #23: a text-free Review is sent new_text="" and text_ref
        {"slot", "sha256"}: the API stored the text in the database first.
        It returns the edited draft's digest instead of its text. Edits
        recorded with two arguments replay with the default.
        """
        # Deduplicate (B9: per-handler set)
        if client_request_id in self._edit_requests:
            workflow.logger.info(f"Ignoring duplicate edit: {client_request_id}")
            if self._text_free:
                return self._draft_sha256
            return self.evidence.draft.text if self.evidence and self.evidence.draft else ""
        
        workflow.logger.info(f"Received edit update: {len(new_text)} chars")
        self._edit_requests.add(client_request_id)
        if self._text_free:
            self._edit_in_flight_count += 1
            self._edit_requests_running.add(client_request_id)
            try:
                return await self._edit_text_free(client_request_id, text_ref)
            except Exception:
                # Not saved: a retry with the same request id runs again
                # rather than report success through the dedupe path
                self._edit_requests.discard(client_request_id)
                raise
            finally:
                self._edit_in_flight_count -= 1
                self._edit_requests_running.discard(client_request_id)
        
        workflow_id = workflow.info().workflow_id
        
        # S-3 + B3: Increment edit-in-flight counter (not bool) to handle concurrent edits
        # Concurrency scenario: Client A calls edit (awaits gate activity), Client B calls approve
        # while gate is running. Without this guard, B's validator sees old edited_text_gate_results
        # and incorrectly allows approval. The counter ensures A's validator rejects until all edits complete.
        self._edit_in_flight_count += 1
        
        try:
            # Re-gate edited text (ADR-0006 Amendment E)
            workflow.logger.info(f"Running re-gate on edited text")
            
            # B2 + C: Wrap activity call in try/except to handle errors
            gate_results = None
            gate_state = "not_checked"  # Default if activity fails
            
            try:
                if self.evidence.draft_mode == DRAFT_MODE_WRITTEN:
                    # issue #12: an edit of a written draft runs through the
                    # same check as the draft (amendment item 5). It is not
                    # held to the reply plan: the founder decides that.
                    check = await self._written_check(
                        "edit", new_text, f"{workflow_id}:edit_check:{client_request_id}", None
                    )
                    gate_results = list(check.sentences)
                    has_failures = not check.passed or any(not r.passed for r in gate_results)
                else:
                    gate_results = await workflow.execute_activity(
                        verify_edited_text,
                        EditedTextGateInput(
                            edited_text=new_text,
                            gated_segments=self.evidence.draft.segments,
                            founder_materials=self.evidence.founder_materials,
                            idempotency_key=f"{workflow_id}:edit_gate:{client_request_id}",
                        ),
                        start_to_close_timeout=timedelta(seconds=self.input.config.activity_timeout_medium_sec),
                        retry_policy=RetryPolicy(
                            maximum_attempts=self.input.config.activity_max_attempts,
                        ),
                        result_type=List[SentenceGateResult],
                    )
                    
                    # Activity succeeded - determine state from results
                    has_failures = any(not r.passed for r in gate_results)
                gate_state = "failed" if has_failures else "passed"
                
                passed_count = sum(1 for r in gate_results if r.passed)
                workflow.logger.info(
                    f"Edit gate: {passed_count}/{len(gate_results)} sentences passed (state: {gate_state})"
                )
                
            except Exception as e:
                # C: Activity failed (retries exhausted or other error)
                workflow.logger.error(f"Edit gate activity failed: {e}")
                gate_state = "not_checked"
                gate_results = []  # Empty results
            
            # B2: Only NOW commit the edited text and gate results (after activity returns)
            self.evidence.draft.text = new_text
            self.evidence.draft.steers_applied.append("manual_edit")
            
            # Store gate results and state
            self.edited_text_gate_results = gate_results if gate_results else []
            self.edited_text_gate_state = gate_state
            
            # QA R12: Hash removed (dead code, see validate_approve)
            
            # QA R12+R13: Increment edit_seq AFTER gate completes, so last-to-finish wins
            # This implements "last-writer-wins by finish order" (R12) while preventing
            # stale writes (R13): whichever edit finishes last gets highest edit_seq.
            self._edit_seq += 1
            current_edit_seq = self._edit_seq
            
            # QA R13: Update card with edited text, gate results, and edit_seq
            await workflow.execute_activity(
                update_card,
                UpdateCardInput(
                    workflow_id=workflow_id,
                    idempotency_key=f"{workflow_id}:update:edit:{client_request_id}",
                    evidence=self.evidence,
                    edited_text_gate_results=self.edited_text_gate_results,
                    edited_text_gate_state=gate_state,
                    edit_seq=current_edit_seq,
                ),
                start_to_close_timeout=timedelta(seconds=10),
            )
            
            return self.evidence.draft.text
            
        finally:
            # S-3 + B3: Decrement counter (was bool, now counter)
            self._edit_in_flight_count -= 1
    
    async def _edit_text_free(self, client_request_id: str, text_ref: dict) -> str:
        """The edit for a text-free Review (issue #23): as above, with the
        text, the check results and the draft in the database."""
        workflow_id = workflow.info().workflow_id
        text_slot = text_ref["slot"]
        results_slot = written_check = ""
        result_count = failing_count = 0
        try:
            if self._draft_mode == DRAFT_MODE_WRITTEN:
                check = await self._written_check_text_free(
                    text_slot, "edit", f"{workflow_id}:edit_check:{client_request_id}", None, founder_text=True
                )
                has_failures = not check.passed or check.failing_count > 0
                written_check = check_slot("edit", check.text_sha256)
            else:
                results_slot = edit_results_slot(client_request_id)
                check = await workflow.execute_activity(
                    verify_edited_text,
                    EditedTextGateInput(
                        edited_text="",
                        gated_segments=[],
                        founder_materials=[],
                        idempotency_key=f"{workflow_id}:edit_gate:{client_request_id}",
                        post_id=self.input.post_id,
                        text_slot=text_slot,
                        evidence_slot=EVIDENCE_SLOT,
                        results_slot=results_slot,
                        product_url=self.input.product_url,
                        related_links=self.input.related_links,
                    ),
                    start_to_close_timeout=timedelta(seconds=self.input.config.activity_timeout_medium_sec),
                    retry_policy=RetryPolicy(maximum_attempts=self.input.config.activity_max_attempts),
                    result_type=GateSummary,
                )
                has_failures = check.failing_count > 0
            gate_state = "failed" if has_failures else "passed"
            result_count, failing_count = check.result_count, check.failing_count
            workflow.logger.info(
                f"Edit gate: {result_count - failing_count}/{result_count} sentences passed (state: {gate_state})"
            )
        except ActivityError as e:
            cause = e.cause
            if isinstance(cause, ApplicationError) and cause.type == POST_REMOVED_ERROR:
                raise _rejection(POST_REMOVED_SKIP_REASON, POST_REMOVED_ERROR)
            workflow.logger.error(f"Edit gate activity failed: {e}")
            gate_state = "not_checked"
            results_slot = written_check = ""
            result_count = failing_count = 0

        # The seq is taken when the check finishes, so the last edit to
        # finish wins (QA R12); the workflow's state changes only once its
        # card write committed, and only for the newest seq, so it always
        # describes the stored card
        self._edit_seq += 1
        edit_seq = self._edit_seq
        try:
            await workflow.execute_activity(
                update_card,
                UpdateCardInput(
                    workflow_id=workflow_id,
                    idempotency_key=f"{workflow_id}:update:edit:{client_request_id}",
                    edited_text_gate_state=gate_state,
                    edit_seq=edit_seq,
                    post_id=self.input.post_id,
                    edit_text_slot=text_slot,
                    edit_results_slot=results_slot,
                    edit_check_slot=written_check,
                ),
                start_to_close_timeout=timedelta(seconds=10),
            )
        except ActivityError as e:
            cause = e.cause
            if isinstance(cause, ApplicationError) and cause.type == POST_REMOVED_ERROR:
                raise _rejection(POST_REMOVED_SKIP_REASON, POST_REMOVED_ERROR)
            raise
        if edit_seq > self._committed_edit_seq:
            self._committed_edit_seq = edit_seq
            self._draft_sha256 = text_ref["sha256"]
            self.edited_text_gate_state = gate_state
            self._edit_result_count = result_count
            self._edit_failing_count = failing_count
            self._edit_results_ref = (
                {"results_slot": results_slot} if results_slot
                else {"check_slot": written_check} if written_check else None
            )
        return self._draft_sha256

    @edit.validator
    def validate_edit(self, new_text: str, client_request_id: str, text_ref: Optional[dict] = None) -> None:
        """Validator for edit Update - checks state and input. S-1: Reject edits once approved. S-4: Fix AttributeError."""
        # S-4: Use string comparison, not .value (status is already a string)
        if self.status == "approved":
            # S-1: Reject edits once approved
            raise _rejection("Cannot edit after approval", INVALID_STATE_ERROR)

        if self.status not in ["pending"]:
            raise _rejection(f"Cannot edit in status {self.status}", INVALID_STATE_ERROR)

        # issue #20: the draft exists before the card row is stored; an edit
        # accepted then would write update_card to a row that does not exist
        # yet, and the stored card would keep the unedited draft
        if not self._card_ready or not self._holds_draft():
            raise _rejection("Cannot edit before the draft card is ready", NOT_READY_ERROR)

        # issue #5: a nudge in flight would overwrite this edit (or be
        # overwritten by it) across its activity awaits
        if self._nudge_in_flight_count > 0:
            raise _rejection("Cannot edit while a nudge is in progress. Retry after it completes.", BUSY_ERROR)

        # issue #9: an edit during approve's re-fetch would change the draft
        # after the validator checked its gate state
        if self._approve_in_flight_count > 0:
            raise _rejection("Cannot edit while an approval is in progress. Retry after it completes.", BUSY_ERROR)

        # issue #23: a retry of an edit that is still running would be
        # reported as saved before it is; it waits for the outcome instead
        if client_request_id in self._edit_requests_running:
            raise _rejection("This edit is still being checked. Retry after it completes.", BUSY_ERROR)

        self._validate_text_arg(new_text, text_ref, "New text")
    
    def _holds_draft(self) -> bool:
        """Whether there is a draft to edit, nudge or approve."""
        if self._text_free:
            return self._has_draft
        return bool(self.evidence and self.evidence.draft)

    def _validate_text_arg(self, text: str, text_ref: Optional[dict], name: str) -> None:
        """An edit's text or a nudge's instruction: given in the update, or
        (issue #23, text-free Reviews only) stored by the API and named by
        text_ref {"slot", "sha256"}."""
        if self._text_free:
            if text:
                raise _rejection(f"{name} must be stored, not sent in the update", INVALID_REQUEST_ERROR)
            if not (
                isinstance(text_ref, dict)
                and isinstance(text_ref.get("slot"), str) and text_ref["slot"]
                and isinstance(text_ref.get("sha256"), str) and len(text_ref["sha256"]) == 64
            ):
                raise _rejection(f"{name} cannot be empty", INVALID_REQUEST_ERROR)
            return
        if text_ref is not None:
            raise _rejection(f"{name} must be sent in the update", INVALID_REQUEST_ERROR)
        if not text or not text.strip():
            raise _rejection(f"{name} cannot be empty", INVALID_REQUEST_ERROR)

    @workflow.update
    async def nudge(self, instruction: str, client_request_id: str, text_ref: Optional[dict] = None) -> str:
        """Nudge update - steer a redraft."""
        # Deduplicate (B9: per-handler set)
        if client_request_id in self._nudge_requests:
            workflow.logger.info(f"Ignoring duplicate nudge: {client_request_id}")
            if self._text_free:
                return self._draft_sha256
            return self.evidence.draft.text if self.evidence and self.evidence.draft else ""
        
        workflow.logger.info(f"Received nudge update: {len(instruction)} chars")
        self._nudge_requests.add(client_request_id)
        
        self._nudge_in_flight_count += 1
        try:
            if self._text_free:
                try:
                    return await self._nudge_text_free(client_request_id, text_ref)
                except Exception:
                    # as _run_nudge under a plan: a failed nudge runs again on retry
                    self._nudge_requests.discard(client_request_id)
                    raise
            return await self._run_nudge(instruction, client_request_id)
        finally:
            self._nudge_in_flight_count -= 1

    async def _nudge_text_free(self, client_request_id: str, text_ref: dict) -> str:
        """_nudge_with_plan for a text-free Review (issue #23). Every such
        Review ran the plan step. The redraft is stored in its own slot and
        becomes the current evidence only after it passed and the card was
        written. A rejection's reasons quote the redraft: they stay in the
        database and the API adds them (NUDGE_REJECTED_ERROR). Returns the
        new draft's digest."""
        input = self.input
        slot = f"nudge:{client_request_id}"
        try:
            draft = await workflow.execute_activity(
                "draft_reply",
                self._draft_input_text_free(
                    f"{input.post_id}:nudge:{client_request_id}", EVIDENCE_SLOT, slot, steer_slot=text_ref["slot"]
                ),
                start_to_close_timeout=timedelta(seconds=input.config.activity_timeout_long_sec),
                retry_policy=RetryPolicy(maximum_attempts=input.config.activity_max_attempts),
                result_type=DraftSummary,
            )
            digest = draft.text_sha256
            if draft.draft_mode == DRAFT_MODE_WRITTEN:
                rejected = not draft.has_draft
                if draft.has_draft:
                    check = await self._written_check_text_free(
                        slot, "draft", f"{input.post_id}:nudge_check:{client_request_id}",
                        self._mention_product, record=True,
                    )
                    rejected = check.failure_count > 0
                    # issue #41: the digest of the draft with the product link
                    digest = check.draft_sha256 or digest
            else:
                rejected = not draft.has_draft or draft.plan_failure_count > 0
                if draft.has_draft:
                    gate = await self._gate_text_free(slot, f"{input.post_id}:nudge_gate:{client_request_id}")
                    digest = _stored_draft_digest(gate)
                    rejected = rejected or (draft.has_segments and not gate.passed)
            if rejected:
                raise ApplicationError(
                    f"{NUDGE_REJECTED_PREFIX}", {"slot": slot}, type=NUDGE_REJECTED_ERROR, non_retryable=True
                )
            workflow_id = workflow.info().workflow_id
            await workflow.execute_activity(
                update_card,
                UpdateCardInput(
                    workflow_id=workflow_id,
                    idempotency_key=f"{workflow_id}:update:nudge:{client_request_id}",
                    clear_edited_text_gate=True,
                    post_id=input.post_id,
                    evidence_slot=slot,
                ),
                start_to_close_timeout=timedelta(seconds=10),
            )
        except ActivityError as e:
            cause = e.cause
            if isinstance(cause, ApplicationError) and cause.type == POST_REMOVED_ERROR:
                raise _rejection(POST_REMOVED_SKIP_REASON, POST_REMOVED_ERROR)
            raise
        self._accept_draft(digest)
        self.edited_text_gate_results = None
        self.edited_text_gate_state = None
        self._edit_result_count = self._edit_failing_count = 0
        self._edit_results_ref = None
        return self._draft_sha256
    
    async def _run_nudge(self, instruction: str, client_request_id: str) -> str:
        """Body of the nudge update (the handler wraps it in the in-flight count)."""
        plan = self.evidence.reply_plan
        if plan is not None:
            # issue #5: under a plan, a nudge that fails for any reason (an
            # activity error, or a draft rejected by _check_nudged_draft) is not
            # "done": a retry with the same request id must run again, not
            # report success via the dedupe path. Pre-plan workflows keep the
            # old dedupe behaviour so their histories replay unchanged.
            try:
                return await self._nudge_with_plan(instruction, client_request_id, plan)
            except Exception:
                self._nudge_requests.discard(client_request_id)
                raise
        
        self.evidence = await workflow.execute_activity(
            "draft_reply",
            DraftReplyInput(
                evidence=self.evidence,
                steer=instruction,
                idempotency_key=f"{self.evidence.post_id}:nudge:{client_request_id}",
            ),
            start_to_close_timeout=timedelta(seconds=self.input.config.activity_timeout_long_sec),
            retry_policy=RetryPolicy(maximum_attempts=self.input.config.activity_max_attempts),
            result_type=Evidence,
        )
        
        workflow_id = workflow.info().workflow_id
        
        await workflow.execute_activity(
            update_card,
            UpdateCardInput(
                workflow_id=workflow_id,
                idempotency_key=f"{workflow_id}:update:nudge:{client_request_id}",
                evidence=self.evidence,
            ),
            start_to_close_timeout=timedelta(seconds=10),
        )
        
        return self.evidence.draft.text
    
    async def _nudge_with_plan(self, instruction: str, client_request_id: str, plan: ReplyPlan) -> str:
        """Nudge for a workflow that ran the plan step (issue #5).
        
        The redraft is steered by the plan, must follow it and pass the
        unchanged claim gate before it replaces the current draft.
        """
        redrafted = await workflow.execute_activity(
            "draft_reply",
            self._draft_reply_input(
                self.evidence,
                instruction,
                f"{self.evidence.post_id}:nudge:{client_request_id}",
                plan,
            ),
            start_to_close_timeout=timedelta(seconds=self.input.config.activity_timeout_long_sec),
            retry_policy=RetryPolicy(maximum_attempts=self.input.config.activity_max_attempts),
            result_type=Evidence,
        )
        await self._check_nudged_draft(redrafted, client_request_id)
        
        # Persist first, then commit to workflow state, so a failed card
        # update leaves both the query and the stored card on the old draft.
        # The new draft is model-assembled and gated, so any earlier edit's
        # gate results describe text that is gone: clear them in both places.
        workflow_id = workflow.info().workflow_id
        await workflow.execute_activity(
            update_card,
            UpdateCardInput(
                workflow_id=workflow_id,
                idempotency_key=f"{workflow_id}:update:nudge:{client_request_id}",
                evidence=redrafted,
                clear_edited_text_gate=True,
            ),
            start_to_close_timeout=timedelta(seconds=10),
        )
        self.evidence = redrafted
        self.edited_text_gate_results = None
        self.edited_text_gate_state = None
        return self.evidence.draft.text
    
    async def _check_nudged_draft(self, redrafted: Evidence, client_request_id: str) -> None:
        """Gate a nudged draft under a plan (issue #5); raise to reject the nudge.
        
        On success, the draft's text and segments are the gate's assembled
        versions, as on the initial draft path. On failure the update fails
        with the reasons and the current draft stays unchanged.
        """
        draft = redrafted.draft
        if redrafted.draft_mode == DRAFT_MODE_WRITTEN:
            # issue #12: the nudged text goes through the written check
            failures: List[str] = ["the draft is missing"]
            if draft:
                check = await self._written_check(
                    "draft",
                    draft.text,
                    f"{redrafted.post_id}:nudge_check:{client_request_id}",
                    redrafted.reply_plan.mention_product if redrafted.reply_plan else None,
                )
                self._record_written_check(draft, check)
                failures = list(check.plan_failures) + [
                    f"{sentence[:50]}: {reason}" for sentence, reason in check.failures
                ]
            if failures:
                raise ApplicationError(
                    "Nudged draft rejected; the current draft is unchanged: " + "; ".join(failures[:3]),
                    non_retryable=True,
                )
            return
        failures: List[str] = list(draft.plan_conformance_failures) if draft else ["the draft is missing"]
        if draft and draft.segments:
            gate_result = await workflow.execute_activity(
                claim_gate,
                ClaimGateInput(
                    segments=draft.segments,
                    founder_materials=redrafted.founder_materials,
                    idempotency_key=f"{redrafted.post_id}:nudge_gate:{client_request_id}",
                ),
                start_to_close_timeout=timedelta(seconds=self.input.config.activity_timeout_short_sec),
            )
            draft.claim_gate = gate_result
            if gate_result.draft_text:
                draft.text = gate_result.draft_text
            draft.segments = gate_result.segments
            if not gate_result.passed:
                failures += [f"{sentence[:50]}: {reason}" for sentence, reason in gate_result.failed_sentences]
                if not gate_result.failed_sentences:
                    failures.append(gate_result.reasoning)
        if failures:
            raise ApplicationError(
                "Nudged draft rejected; the current draft is unchanged: " + "; ".join(failures[:3]),
                non_retryable=True,
            )
    
    @nudge.validator
    def validate_nudge(self, instruction: str, client_request_id: str, text_ref: Optional[dict] = None) -> None:
        """Validator for nudge Update - checks state and input. S-4: Fix .value reference."""
        # S-4: status is already a string, not an enum
        if self.status not in ["pending", "approved"]:
            raise _rejection(f"Cannot nudge in status {self.status}", INVALID_STATE_ERROR)

        # issue #20: as for edit, the nudge's update_card needs the stored row
        if not self._card_ready or not self._holds_draft():
            raise _rejection("Cannot nudge before the draft card is ready", NOT_READY_ERROR)

        # issue #5: serialize draft changes; a nudge overlapping an edit or
        # another nudge could leave the card and the query on different drafts
        if self._edit_in_flight_count > 0 or self._nudge_in_flight_count > 0:
            raise _rejection(
                "Cannot nudge while another draft change is in progress. Retry after it completes.", BUSY_ERROR
            )

        # issue #9: likewise during approve's target re-fetch
        if self._approve_in_flight_count > 0:
            raise _rejection("Cannot nudge while an approval is in progress. Retry after it completes.", BUSY_ERROR)

        self._validate_text_arg(instruction, text_ref, "Instruction")
    
    @workflow.query
    def get_card(self) -> dict:
        """
        R4-NN5: Query to get the current card state using _build_card helper.
        
        Returns a dict matching ReviewCard schema (see models/review.py).
        S-4: Fix .value references - status is already a string.

        issue #20: until a card row is stored (the pending card, or a skip
        card), returns only {"workflow_id", "status", "in_progress": True,
        "created_at", "evidence": None}. "status" names the
        stage ("researching", "planning", "drafting") while the Review is
        pending, else its status (a founder skip during research: the
        workflow still drafts and stores the card). Before, building the card
        from evidence that did not exist yet failed the query and the API
        reported "Review not found". The post, the evidence and the skip
        reason (a gate-failure reason quotes model-written sentences) are left
        out until the row exists: only then can the API apply a removal
        recorded by another Review of the post (apply_stored_removal), and
        store_card stores a removed post's card redacted.
        """
        if (
            not self.workflow_id
            or not self.created_at
            or (self.evidence is None and not self._text_free)
            or not self._card_stored
        ):
            state = {
                "workflow_id": self.workflow_id,
                "status": self._stage if self.status == "pending" else self.status,
                "in_progress": True,
                "created_at": self.created_at,
                "evidence": None,
            }
            if self._text_free:
                # issue #23: tells the API how to send edits and nudges
                state.update({"text_free": True, "post_id": self.input.post_id})
            return state

        if self._text_free:
            # issue #23: the card's content is in the database; the API reads
            # it there (backend.activities.store_activities.text_free_card)
            # and applies this state, which can be ahead of the stored row
            return {
                "workflow_id": self.workflow_id,
                "text_free": True,
                "post_id": self.input.post_id,
                "status": self.status,
                "created_at": self.created_at,
                "posted_url": self.posted_url,
                "reply_post_id": self.reply_post_id,
                "post_anyway": self.post_anyway,
                "edited_text_gate_state": self.edited_text_gate_state,
                "draft_sha256": self._draft_sha256 if self._has_draft else None,
                # A founder's reason or a code-written one; a gate failure's
                # reason quotes the draft and is only on the stored card
                "skip_reason": self.skip_reason if self.skipped else None,
            }
        # Use _build_card helper to ensure consistency with ReviewCard structure
        card = self._build_card(self.workflow_id, self.input.post, self.created_at)
        card_dict = card.to_dict()
        if self._post_text_removed:
            # issue #5: match the stored card after delete_post_text (X removal
            # duty): the post text and every copy of it on the card are gone
            # (issue #9 marks the post; issue #12 adds a written draft's text)
            card_dict = redact_removed_card(card_dict)
        return card_dict
