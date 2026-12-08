"""Evidence and claim models."""

from dataclasses import dataclass, field
from typing import List, Dict, Any, Optional, Literal

from .related_link import RelatedLink
from .reply_plan import ReplyPlan
from .written import DRAFT_MODE_ASSEMBLED, SentenceCheck, WrittenDraftInfo


@dataclass
class FounderMaterial:
    """Founder material passage supporting a claim."""
    
    source: str
    passage: str
    relevance: str
    passage_id: Optional[str] = None  # Unique ID for this passage


@dataclass
class Segment:
    """
    A segment of reply text with its classification.
    
    Per Architect decision 3 (2026-11-21):
    Drafts are assembled, not written. The model emits segments by reference only:
    - For claims: {kind: 'claim', source_passage_id, sentence_index} with NO text
    - For non_claims: {kind: 'non_claim', phrase_id} with NO text
    
    Code inserts text:
    - Claims: split the founder passage into sentences and insert the exact sentence
    - Non-claims: look up phrase_id in the fixed phrase list and insert that text
    
    The model authors no free text in a draft.
    
    Fields:
    - kind: 'claim' or 'non_claim' (str literal, not enum)
    - text: segment text (inserted by code, NOT provided by model)
    - source_passage_id: passage ID (for claims only)
    - sentence_index: 0-based index into passage sentences (for claims only)
    - phrase_id: fixed phrase ID (for non_claims only)
    - splitter_version: the sentence split sentence_index counts in (claims
      only; backend.gate.sentence_boundary.SPLITTER_VERSION). Set by code,
      never by the model. None means drafted before versions existed.
    """

    kind: Literal["claim", "non_claim"]
    text: Optional[str] = None
    source_passage_id: Optional[str] = None
    sentence_index: Optional[int] = None
    phrase_id: Optional[str] = None  # QA R13: Fixed phrase ID for non_claims
    splitter_version: Optional[int] = None  # issue #10


@dataclass
class Claim:
    """A product claim with cited evidence (legacy structure for backwards compatibility)."""
    
    text: str
    cited_passage_ids: List[str]
    quoted_spans: List[str]


@dataclass
class ClaimGateResult:
    """Result of claim gate validation."""
    
    passed: bool
    segments: List[Segment]  # New segment-based structure (processed, with text filled in)
    failed_sentences: List[tuple[str, str]]  # (sentence, reason)
    reasoning: str
    draft_text: str = ""  # Constructed draft text from joined segments (properly punctuated)
    # Legacy fields for backwards compatibility
    claims: List[Claim] = field(default_factory=list)
    failed_claims: List[tuple[Claim, str]] = field(default_factory=list)


@dataclass
class Draft:
    """Draft reply with metadata."""
    
    text: str
    segments: List[Segment]  # Structured segments from the model
    claim_gate: ClaimGateResult
    steers_applied: List[str] = field(default_factory=list)
    token_count: int = 0
    model_used: str = ""
    # S-2: Real token usage from model
    input_tokens: int = 0
    output_tokens: int = 0
    # issue #5: reasons the draft does not follow the reply plan (empty = conforms
    # or no plan). Computed by the draft_reply activity, so the verdict is in history.
    plan_conformance_failures: List[str] = field(default_factory=list)
    # --- Written drafts (issue #12; ADR-0006 amendment 2026-11-24) ---
    # "assembled": segments by reference, text inserted by code (the default,
    # and every draft recorded before the setting existed). "written": the
    # model wrote `text`; `segments` is empty and `sentence_checks` holds the
    # per-sentence product-claim check.
    mode: str = DRAFT_MODE_ASSEMBLED
    sentence_checks: List[SentenceCheck] = field(default_factory=list)
    written: Optional[WrittenDraftInfo] = None
    # --- end written drafts ---


# --- Issue #4: "should we reply?" features (self-contained block) ---
@dataclass
class ReplyFit:
    """Should-we-reply features for a post (issue #4, ADR-0006).

    The first four fields start as what the research model proposed, after
    type checks; code never trusts them as they are. After the check in
    backend/gate/reply_fit.py, brief_problem_span holds only text verified to
    be in the post (else None) and a rejected proposal moves to rejected_span.
    The remaining fields are set by code.
    """

    # Proposed by the research model
    post_kind: Optional[str] = None  # one of backend.config.confidence.POST_KINDS
    # The model's "post_problem_quote" (issue #44: the model-facing key names
    # the post; this stored name is kept for existing cards). After the
    # check: verified post text, or None
    brief_problem_span: Optional[str] = None
    in_others_thread: Optional[bool] = None
    is_vendor_post: Optional[bool] = None
    # Set by code
    span_check: str = "not_checked"  # ok | missing | not_in_post | too_short | off_brief
    thread_source: str = "not_checked"  # metadata | model | missing
    in_others_thread_used: Optional[bool] = None  # the value the rules used
    materials_dropped: int = 0  # founder passages removed: not found in the brief
    rejected_span: Optional[str] = None  # a proposed span that failed span_check (untrusted)
    skip_rule: Optional[str] = None  # rule id when a skip rule fired
    rule_version: str = ""  # backend.config.confidence.CONFIDENCE_RULE_VERSION
# --- end issue #4 block ---


# --- The author's thread around the post (self-contained block) ---
# status of Evidence.author_thread
THREAD_READ = "read"  # the author's posts around this one were read (maybe none found)
THREAD_NOT_IN_THREAD = "not_in_thread"  # nothing suggests a thread by the author: no X read
THREAD_NOT_READ = "not_read"  # the read failed or the X budget refused it; drafted without
THREAD_OFF = "off"  # AUTHOR_THREAD_ENABLED=false: not looked for, no X read; the card shows nothing


@dataclass
class ThreadPost:
    """One post of the author's own thread around the matched post.

    Its author is the matched post's author (only those posts are kept), so
    no author fields are repeated. The text is the post's whole text
    (note_tweet for a long post)."""

    id: str
    text: str
    created_at: str = ""
    url: str = ""


@dataclass
class AuthorThread:
    """The matched post's place in a thread written by its own author.

    earlier: the author's posts the matched post replies to, up the chain of
    self-replies, oldest first. later: the author's own follow-ups that
    continue the thread from the matched post (each replies to the matched
    post or to a kept follow-up), oldest first. Written by the
    fetch_author_thread activity (backend/author_thread.py), which keeps
    every read inside the X budget and the caps there.
    """

    status: str = THREAD_NOT_IN_THREAD
    earlier: List[ThreadPost] = field(default_factory=list)
    later: List[ThreadPost] = field(default_factory=list)
    # False when the thread may go on past what was kept: a cap stopped the
    # walk, a post up the chain is gone, an X error or budget refusal
    # stopped the side, the post is older than recent search's window, or
    # the prompt budget left posts out
    earlier_complete: bool = True
    later_complete: bool = True
    # THREAD_NOT_READ: the error's type name (code-written, never X's message)
    not_read_reason: Optional[str] = None
    # "earlier: <type>" / "later: <type>" for each side an error stopped
    # (code-written type names only)
    read_errors: List[str] = field(default_factory=list)
    x_reads: int = 0  # posts X returned (and billed) for this thread
    rule_version: str = ""
# --- end author thread block ---


@dataclass
class Evidence:
    """Evidence trail for a post."""
    
    post_id: str
    matched_topic: str
    why_it_fits: str
    confidence_score: float
    confidence_inputs: Dict[str, Any]
    founder_materials: List[FounderMaterial]
    draft: Optional[Draft] = None
    skip_reason: Optional[str] = None
    # Issue #4: should-we-reply features and the code's checks of them
    reply_fit: Optional[ReplyFit] = None
    # --- Reply plan (issue #5) ---
    # The validated plan passed to draft(). When planning failed validation
    # twice, the last rejected plan is kept here with its errors for the card.
    reply_plan: Optional[ReplyPlan] = None
    reply_plan_errors: List[str] = field(default_factory=list)  # empty when the plan is valid
    reply_plan_attempts: int = 0
    # A plan-stage skip rule that fired on a valid plan (e.g. needs_written_drafts)
    reply_plan_skip_rule: Optional[str] = None
    # --- end reply plan ---
    # --- Written drafts (issue #12) ---
    # The draft mode the plan_reply activity fixed for this Review: "assembled"
    # or "written". None on Reviews planned before the setting existed; they
    # stay assembled. The note says why written mode was asked for but not
    # used (the watch has no product name).
    draft_mode: Optional[str] = None
    draft_mode_note: Optional[str] = None
    # --- end written drafts ---
    # Issue #41: the watch's product URL, recorded by the text-free
    # draft_reply with each draft, so every card the founder edits names it
    # (the edit box counts the link as the check does). None for a watch
    # started without one, and on cards drafted before the field existed.
    product_url: Optional[str] = None
    # Issue #65: the watch's related links, recorded with the product URL
    # for the same reason. None for a watch without them.
    related_links: Optional[List[RelatedLink]] = None
    # The author's own thread around the post, read after research and
    # before the plan (Reviews started with only a post id). The plan and
    # drafts see it as context; the card shows it. None on cards researched
    # before the step existed, and on Reviews whose input carries the post.
    author_thread: Optional[AuthorThread] = None
    
    def compute_confidence(self) -> float:
        """
        Compute confidence from evidence shape.
        Per ADR-0006: confidence is computed, never asserted by the model.

        Rule v2 (backend/config/confidence.py, dated there):
        - gates (lookup_succeeded, replies_open, has_founder_material):
          any gate at 0 makes the score 0;
        - weighted sum of kind_score, asks_question, brief_overlap,
          author_reach and direct_post;
        - multiplied by a freshness factor that can only lower the score.

        Every input is set by code (backend/gate/reply_fit.py); a missing
        input counts as 0.
        """
        from backend.config.confidence import (
            CONFIDENCE_GATES,
            CONFIDENCE_WEIGHTS,
            FRESHNESS_FLOOR,
        )

        inputs = self.confidence_inputs

        def value(key: str) -> float:
            v = inputs.get(key, 0.0)
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                return 0.0
            return min(1.0, max(0.0, float(v)))

        if any(value(g) <= 0.0 for g in CONFIDENCE_GATES):
            return 0.0

        score = sum(value(k) * w for k, w in CONFIDENCE_WEIGHTS.items())
        score *= FRESHNESS_FLOOR + (1.0 - FRESHNESS_FLOOR) * value("freshness")
        return round(min(1.0, max(0.0, score)), 4)
