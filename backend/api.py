"""
FastAPI server for the review UI.

Provides endpoints for:
- Starting a topic watch
- Listing review cards
- Sending signals/updates to Review workflows
"""

import asyncio
from collections import deque
import hashlib
import inspect
import ipaddress
import json
import logging
import math
import sys
import time
import unicodedata
from typing import Annotated, Any, Dict, List, Literal, Optional
from urllib.parse import quote, urlencode, urlsplit
from datetime import datetime, timedelta, timezone
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, HTTPException, Query, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import text as sql_text
from temporalio.api.workflowservice.v1 import GetSystemInfoRequest
from temporalio.client import Client, WorkflowExecutionStatus, WorkflowUpdateFailedError
from temporalio.exceptions import ActivityError, ApplicationError
from temporalio.service import RPCError, RPCStatusCode

from backend.config import get_settings
from backend.models import RelatedLink
from backend.workflows import TopicWatchInput, ReviewInput
from backend.workflows.topic_watch import TopicWatchWorkflow
from backend.search_errors import SEARCH_FAILURE_WARNING_THRESHOLD
from backend.workflows.review import (
    ReviewWorkflow,
    BUSY_ERROR,
    INVALID_REQUEST_ERROR,
    INVALID_STATE_ERROR,
    NOT_READY_ERROR,
    POST_ANYWAY_REQUIRED_ERROR,
    POST_REMOVED_ERROR,
    DRAFT_CHANGED_ERROR,
    NUDGE_REJECTED_ERROR,
    X_POST_URL_RE,
)
from backend.activities.store_activities import (
    POST_TEXT_REMOVED,
    apply_stored_removal,
    card_post_text_removed,
    get_all_cards,
    get_stored_card,
    text_free_card,
)
from backend import review_docs
from backend.gate.failures import DraftFailures, nudge_rejection_message, nudge_rejection_reasons
from backend.database import db_session, init_db
from backend.gate.product_link import product_url_error, related_links_error
from backend.gate.written_check import MAX_FEATURE_TERM_WORDS, clean_feature_terms, feature_term_words
from backend.budget import get_today_budget
from backend.skipped_accounts import (
    HANDLE_PATTERN,
    add_skipped_accounts,
    get_skipped_accounts,
    normalize_handles,
    remove_skipped_accounts,
)
from backend.adapters import FakeXClient, HttpXClient
from backend.adapters.fake_brief_suggester import FakeBriefSuggester
from backend.adapters.http_page_fetcher import HttpPageFetcher
from backend.adapters.plain_brief_suggester import PlainBriefSuggester
from backend.on_demand import (
    OnDemandError,
    ProductContext,
    parse_post_id,
    search_once_and_start_reviews,
    start_single_post_review,
)
from backend.ports import XClientPort
from backend.brief_suggestions import (
    BRIEF_TOO_LONG,
    MAX_BRIEF_BYTES,
    MODEL_ANSWER_UNUSABLE,
    BriefSuggestionError,
    cost_estimate as brief_suggestion_cost_estimate,
    suggest_brief_additions,
)
from backend.ports.page_fetcher import (
    FETCH_FAILED,
    PAGE_NOT_FOUND,
    RATE_LIMITED,
    UNSUPPORTED_CONTENT,
    URL_INVALID,
    URL_REFUSED,
    PageFetchError,
)

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[logging.StreamHandler(sys.stdout)]
)
logger = logging.getLogger(__name__)
temporal_client: Optional[Client] = None
_plain_brief_suggester: Optional[PlainBriefSuggester] = None
_http_x_client: Optional[HttpXClient] = None


_LOOPBACK_HOSTNAMES = frozenset({"localhost", "127.0.0.1", "::1"})


def _is_loopback_host(host: str) -> bool:
    normalized = host.strip().lower().strip("[]")
    if normalized == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def _has_control_chars(value: str) -> bool:
    return any(ord(c) < 32 or ord(c) == 127 or unicodedata.category(c) == "Cc" for c in value)


def _is_allowed_host_header(host: str) -> bool:
    """Only allow loopback Host headers (localhost, 127.0.0.1, [::1], any port)
    to defend against DNS rebinding from malicious browser tabs."""
    if not host or any(c.isspace() or c in "/@\\" for c in host) or _has_control_chars(host):
        return False
    try:
        parts = urlsplit(f"http://{host}")
        _ = parts.port  # validates numeric port range when present
    except ValueError:
        return False
    if parts.username is not None or parts.password is not None:
        return False
    if parts.path or parts.query or parts.fragment:
        return False
    return (parts.hostname or "").lower() in _LOOPBACK_HOSTNAMES


def _is_allowed_origin_header(origin: str) -> bool:
    """When an Origin header is present, only allow loopback http origins
    (http://localhost[:port], http://127.0.0.1[:port], http://[::1][:port])
    to block cross-site requests from other tabs."""
    if not origin or any(c.isspace() for c in origin) or _has_control_chars(origin):
        return False
    try:
        parts = urlsplit(origin)
        _ = parts.port
    except ValueError:
        return False
    if parts.scheme.lower() != "http":
        return False
    if parts.username is not None or parts.password is not None:
        return False
    if not parts.netloc or parts.path or parts.query or parts.fragment:
        return False
    return (parts.hostname or "").lower() in _LOOPBACK_HOSTNAMES


class SlidingWindowRateLimiter:
    """In-memory sliding-window rate limiter."""

    def __init__(self, window_seconds: float = 60.0, clock=time.monotonic):
        self._window_seconds = window_seconds
        self._clock = clock
        self._timestamps: deque[float] = deque()

    def allow(self, limit: int) -> tuple[bool, int, Optional[float]]:
        """Record an attempt if under `limit` within the sliding window.

        Returns (allowed, retry_after_seconds, token). A non-positive `limit`
        disables rate limiting (token is None).
        """
        if limit <= 0:
            return True, 0, None
        now = self._clock()
        cutoff = now - self._window_seconds
        while self._timestamps and self._timestamps[0] <= cutoff:
            self._timestamps.popleft()
        if len(self._timestamps) >= limit:
            retry_after = max(1, math.ceil(self._window_seconds - (now - self._timestamps[0])))
            return False, retry_after, None
        self._timestamps.append(now)
        return True, 0, now

    def refund(self, token: Optional[float]) -> None:
        """Release a recorded slot (e.g., when a request is refused locally before any fetch)."""
        if token is None:
            return
        try:
            self._timestamps.remove(token)
        except ValueError:
            pass

    def reset(self) -> None:
        self._timestamps.clear()


_suggest_rate_limiter = SlidingWindowRateLimiter(window_seconds=60.0)


def reset_suggest_rate_limiter() -> None:
    """Clear the in-memory brief suggestion rate limiter (for tests)."""
    _suggest_rate_limiter.reset()


def _get_plain_brief_suggester() -> PlainBriefSuggester:
    global _plain_brief_suggester
    if _plain_brief_suggester is None:
        _plain_brief_suggester = PlainBriefSuggester()
    return _plain_brief_suggester


async def close_brief_suggester() -> None:
    """Close and clear the cached PlainBriefSuggester OpenAI client."""
    global _plain_brief_suggester
    suggester = _plain_brief_suggester
    _plain_brief_suggester = None
    if suggester is not None:
        close = getattr(suggester.client, "close", None)
        if callable(close):
            result = close()
            if inspect.isawaitable(result):
                await result


def _get_http_x_client() -> HttpXClient:
    global _http_x_client
    if _http_x_client is None:
        settings = get_settings()
        if not settings.x_bearer_token:
            raise ValueError(
                "Real X client selected but X_BEARER_TOKEN is not configured. "
                "Set X_BEARER_TOKEN in environment or use x_client_adapter=fake"
            )
        _http_x_client = HttpXClient(bearer_token=settings.x_bearer_token)
    return _http_x_client


async def close_on_demand_x_client() -> None:
    """Close and clear the cached read-only HttpXClient."""
    global _http_x_client
    client = _http_x_client
    _http_x_client = None
    if client is not None:
        close = getattr(client, "aclose", None)
        if callable(close):
            result = close()
            if inspect.isawaitable(result):
                await result


def on_demand_x_client() -> XClientPort:
    """Read-only X client for on-demand endpoints. Follows X_CLIENT_ADAPTER,
    reusing a singleton HttpXClient in real mode; tests replace this function."""
    settings = get_settings()
    if settings.x_client_adapter == "real":
        return _get_http_x_client()
    return FakeXClient(
        e2e_fixtures_path=settings.e2e_x_fixtures_path if settings.e2e_x_fixtures_path else None
    )


# issue #35: how often a WAL checkpoint the startup backfill could not
# complete is retried
WAL_CHECKPOINT_RETRY_SEC = 30.0


async def retry_wal_checkpoint(interval_sec: float = WAL_CHECKPOINT_RETRY_SEC) -> None:
    """Retry the WAL checkpoint until it completes (issue #35): the startup
    backfill redacted rows of removed posts, but a reader holding an old
    snapshot kept their old pages in the -wal file."""
    from backend.database import checkpoint_wal

    while True:
        await asyncio.sleep(interval_sec)
        try:
            done = await asyncio.to_thread(checkpoint_wal)
        except Exception:
            # A transient database error must not end the retries
            logger.exception("WAL checkpoint after the removal backfill failed; retrying")
            continue
        if done:
            logger.info("WAL checkpoint after the removal backfill completed")
            return


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Lifespan context manager for startup/shutdown."""
    global temporal_client
    settings = get_settings()

    if not _is_loopback_host(settings.api_host):
        logger.warning(
            "API is bound to non-loopback host %r; this app is intended for local loopback access only.",
            settings.api_host,
        )

    # Startup: Initialize database
    needs_checkpoint = await asyncio.to_thread(init_db)
    checkpoint_task = asyncio.create_task(retry_wal_checkpoint()) if needs_checkpoint else None
    logger.info("Database initialized")

    # Startup: Connect to Temporal
    logger.info(f"Connecting to Temporal at {settings.temporal_host}")
    temporal_client = await Client.connect(
        settings.temporal_host,
        namespace=settings.temporal_namespace,
    )
    logger.info("Connected to Temporal")

    try:
        yield
    finally:
        # Shutdown
        if checkpoint_task is not None:
            checkpoint_task.cancel()
        try:
            await close_brief_suggester()
        finally:
            await close_on_demand_x_client()
        logger.info("Shutting down")


app = FastAPI(
    title="X Conversation Finder API",
    version="1.0.0",
    lifespan=lifespan,
)


# CORS middleware for loopback browser origins (Vite dev server on 3000/5173
# or any loopback port). Added before the Host/Origin guard so the guard runs
# outermost and rejects DNS-rebinding or cross-site requests before CORS.
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"^http://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?$",
    allow_credentials=True,
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["Content-Type"],
)


@app.middleware("http")
async def loopback_host_origin_middleware(request: Request, call_next):
    """Defend this local-only API against DNS rebinding and cross-site browser
    requests by requiring a loopback Host header and (when present) a loopback
    http Origin header."""
    host = request.headers.get("host", "")
    if not _is_allowed_host_header(host):
        return error_response(403, "forbidden", "Disallowed Host header")
    origin = request.headers.get("origin")
    if origin is not None and not _is_allowed_origin_header(origin):
        return error_response(403, "forbidden", "Disallowed Origin header")
    return await call_next(request)


@app.exception_handler(Exception)
async def global_exception_handler(request, exc):
    """Catch unhandled exceptions and return 500."""
    logger.error(f"Unhandled exception: {exc}", exc_info=True)
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"code": "server_error", "detail": "Internal server error"},
    )


# --- Review update errors (issue #15) ---
# Every error from a review endpoint is JSON {"code": ..., "detail": <message>}
# plus code-specific fields; the UI switches on "code", never on the message.
# The Review workflow's validators raise ApplicationError with a type
# (backend/workflows/review.py); the type picks the status and code here.
REJECTION_CODES = {
    NOT_READY_ERROR: (409, "not_ready"),  # card not stored yet: retry shortly
    BUSY_ERROR: (409, "busy"),  # another change is in flight: retry after it
    POST_ANYWAY_REQUIRED_ERROR: (409, "post_anyway_required"),  # + gate_state, failing_sentences
    POST_REMOVED_ERROR: (409, "post_removed"),  # review now skipped; reload it
    DRAFT_CHANGED_ERROR: (409, "draft_changed"),  # the draft shown is not current; reload it
    INVALID_STATE_ERROR: (409, "invalid_state"),
    INVALID_REQUEST_ERROR: (400, "invalid_request"),
}
# Any other ApplicationError the Review raises is a business rejection from an
# update handler (a nudged draft the gate refused, a reply URL that is not a
# reply to the post): the request was understood and refused.
OTHER_REJECTION = (422, "rejected")


def error_response(status_code: int, code: str, detail: str, **extra) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"code": code, "detail": detail, **extra})


@app.exception_handler(RequestValidationError)
async def request_validation_handler(request, exc: RequestValidationError):
    """A malformed request body: FastAPI's 422, with a code like every other error."""
    return error_response(422, "invalid_request", "Invalid request body", errors=jsonable_encoder(exc.errors()))


def temporal_not_connected() -> JSONResponse:
    return error_response(500, "server_error", "Temporal client not connected")


# A refusal can quote the draft: a rejected nudge names the failing sentence
# and the checker's reason, and post_anyway_required lists failing sentences.
REFUSAL_DETAILS_REMOVED = "The request was refused. Its details were removed with the post."


def review_error_response(exc: Exception, action: str, workflow_id: Optional[str] = None) -> JSONResponse:
    """Map an exception from a Review update, signal or query to a response.

    A rejected update (validator or handler) is a WorkflowUpdateFailedError
    whose str() is only "Workflow update failed"; the reason is its cause.
    Only failures that are not the Review's own decision (an activity that
    failed, Temporal unreachable) are 500s.

    With `workflow_id`, a refusal that can quote the draft ("rejected",
    "post_anyway_required") is returned without those quotes once the stored
    card records that the post was removed (issue #12; the same rule as the
    edit and nudge success responses).
    """
    cause = exc.cause if isinstance(exc, WorkflowUpdateFailedError) else None
    # issue #23: the API stores an edit or nudge text before the update and
    # is refused once the post's removal is recorded
    if isinstance(exc, ApplicationError) and exc.type == POST_REMOVED_ERROR:
        cause = exc
    # An activity can refuse on purpose too: draft_reply refuses to redraft
    # (nudge) a card whose post was removed by another Review of it. That
    # refusal arrives wrapped in ActivityError; any other activity failure
    # stays a 500.
    if (
        isinstance(cause, ActivityError)
        and isinstance(cause.cause, ApplicationError)
        and cause.cause.type == POST_REMOVED_ERROR
    ):
        cause = cause.cause
    if isinstance(cause, ApplicationError):
        status_code, code = REJECTION_CODES.get(cause.type, OTHER_REJECTION)
        extra = {}
        if code == "post_anyway_required":
            details = cause.details[0] if cause.details and isinstance(cause.details[0], dict) else {}
            extra = {
                "gate_state": details.get("gate_state"),
                "failing_sentences": list(details.get("failing_sentences") or []),
            }
            if details.get("results_ref") and workflow_id:
                # issue #23: a text-free Review does not hold the sentences;
                # it names the stored results of the check it refused on
                extra["failing_sentences"] = stored_failing_sentences(workflow_id, details.get("results_ref"))
        detail = cause.message
        if cause.type == NUDGE_REJECTED_ERROR and workflow_id:
            # issue #23: the reasons quote the redraft and are stored, not in history
            detail = stored_nudge_rejection(workflow_id, cause) or detail
        if code in ("rejected", "post_anyway_required") and workflow_id and card_post_text_removed(workflow_id):
            if code == "rejected":
                detail = REFUSAL_DETAILS_REMOVED
            if "failing_sentences" in extra:
                extra["failing_sentences"] = [POST_TEXT_REMOVED for _ in extra["failing_sentences"]]
        return error_response(status_code, code, detail, **extra)
    if isinstance(exc, RPCError) and exc.status == RPCStatusCode.NOT_FOUND:
        # No such workflow, or (for updates and signals) it has already ended
        return error_response(404, "not_found", f"Review not found or no longer running: {exc.message}")
    reason = exc.cause if isinstance(exc, WorkflowUpdateFailedError) else exc
    logger.error(f"{action} failed: {reason}", exc_info=exc)
    return error_response(500, "server_error", f"{action} failed: {reason}")


def stored_failing_sentences(workflow_id: str, results_ref: Optional[dict] = None) -> List[str]:
    """The failing sentences of the edit check a text-free Review's
    post_anyway_required names (issue #23): those stored results exactly,
    so a later edit cannot change what the founder is shown. No reference
    (a "not_checked" edit) means no sentences; after a removal, none."""
    from backend.activities.claim_gate_activity import SentenceGateResult
    from backend.models.written import WrittenCheckResult

    card = get_stored_card(workflow_id)
    if not isinstance(results_ref, dict) or not card:
        return []
    post_id = card["post"]["id"]
    results = None
    if isinstance(results_ref.get("results_slot"), str):
        results = review_docs.find_doc(workflow_id, post_id, results_ref["results_slot"], List[SentenceGateResult])
    elif isinstance(results_ref.get("check_slot"), str):
        check = review_docs.find_doc(workflow_id, post_id, results_ref["check_slot"], WrittenCheckResult)
        results = check.sentences if check else None
    return [r.sentence for r in results or [] if not r.passed]


def stored_nudge_rejection(workflow_id: str, cause: ApplicationError) -> Optional[str]:
    """A text-free nudge rejection's message with its stored reasons (issue #23)."""
    details = cause.details[0] if cause.details and isinstance(cause.details[0], dict) else {}
    card = get_stored_card(workflow_id)
    slot = details.get("slot")
    if not card or not isinstance(slot, str):
        return None
    failures = review_docs.find_doc(
        workflow_id, card["post"]["id"], review_docs.failures_slot(slot), DraftFailures
    )
    return nudge_rejection_message(nudge_rejection_reasons(failures)) if failures else None


async def send_founder_text(handle, workflow_id: str, update: str, kind: str, text: str, client_request_id: str):
    """Send an edit or a nudge (issue #23).

    A Review that keeps text out of its history (its get_card says
    "text_free") is sent a reference: the text is stored in the database
    first, and the update names its slot and digest. Any other Review is
    sent the text, as before. Returns (update result, text_free).
    """
    state = await handle.query("get_card")
    if not state.get("text_free"):
        return await handle.execute_update(update, args=[text, client_request_id]), False
    text_ref = None
    if text and text.strip():
        slot = await asyncio.to_thread(
            review_docs.store_founder_text, workflow_id, state["post_id"], kind, client_request_id, text
        )
        text_ref = {"slot": slot, "sha256": review_docs.text_digest(text)}
    return await handle.execute_update(update, args=["", client_request_id, text_ref]), True


def stored_draft_text(workflow_id: str) -> Optional[str]:
    """The draft text on the stored card (issue #23: a text-free Review's
    edit and nudge return a digest)."""
    card = get_stored_card(workflow_id) or {}
    draft = (card.get("evidence") or {}).get("draft") or {}
    return draft.get("text")


def validate_review_workflow_id(workflow_id: str) -> Optional[JSONResponse]:
    """Validate a review workflow_id path parameter."""
    if (
        not workflow_id
        or not workflow_id.strip()
        or workflow_id.lower().startswith("watch:")
        or ".." in workflow_id
        or any(c in "/?#" for c in workflow_id)
        or _has_control_chars(workflow_id)
    ):
        return error_response(400, "invalid_request", "Invalid workflow_id")
    return None


def validate_watch_workflow_id(workflow_id: str) -> Optional[JSONResponse]:
    """Validate a watch workflow_id path parameter (watch:{account}:{topic}).

    Topics may hold '/', ':', '?' and '#' (as StartWatchRequest allows), so
    unlike review ids we validate the watch prefix, X handle, topic bounds,
    and absence of control characters.
    """
    if not workflow_id or _has_control_chars(workflow_id):
        return error_response(400, "invalid_request", "Invalid watch workflow_id")
    parts = workflow_id.split(":", 2)
    if len(parts) != 3 or parts[0] != "watch":
        return error_response(400, "invalid_request", "Invalid watch workflow_id")
    account, topic = parts[1], parts[2]
    if not HANDLE_PATTERN.match(account):
        return error_response(400, "invalid_request", "Invalid watch workflow_id")
    if not topic.strip() or len(topic) > MAX_TOPIC_CHARS:
        return error_response(400, "invalid_request", "Invalid watch workflow_id")
    return None


HEALTH_CHECK_TIMEOUT_SEC = 2.0


def _check_database_health() -> bool:
    """Lightweight SQLite connectivity check (run off the event loop)."""
    try:
        with db_session() as db:
            db.execute(sql_text("SELECT 1")).scalar()
        return True
    except Exception as e:
        logger.warning("Database health check failed: %s", e)
        return False


async def _check_temporal_health() -> bool:
    """Check whether the Temporal client is connected and responsive."""
    if temporal_client is None:
        return False
    workflow_service = getattr(temporal_client, "workflow_service", None)
    if workflow_service is None:
        return True
    try:
        await asyncio.wait_for(
            workflow_service.get_system_info(GetSystemInfoRequest()),
            timeout=HEALTH_CHECK_TIMEOUT_SEC,
        )
        return True
    except Exception as e:
        logger.warning("Temporal health check failed: %s", e)
        return False


@app.get("/api/health")
async def get_health():
    """Readiness check for local agents, CLIs, and process supervisors."""
    settings = get_settings()
    database_ok, temporal_connected = await asyncio.gather(
        asyncio.to_thread(_check_database_health),
        _check_temporal_health(),
    )
    healthy = database_ok and temporal_connected
    payload = {
        "status": "ok" if healthy else "degraded",
        "temporal_connected": temporal_connected,
        "database_ok": database_ok,
        "adapters": {
            "x_client": settings.x_client_adapter,
            "reply_agent": settings.reply_agent_adapter,
            "draft_mode": settings.draft_mode,
        },
    }
    return JSONResponse(
        status_code=status.HTTP_200_OK if healthy else status.HTTP_503_SERVICE_UNAVAILABLE,
        content=payload,
    )


def _etag_for_reviews(payload: dict) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return f'"{hashlib.sha256(encoded).hexdigest()[:32]}"'


def _etag_matches(if_none_match: Optional[str], etag: str) -> bool:
    if not isinstance(if_none_match, str) or not if_none_match.strip():
        return False
    for part in if_none_match.split(","):
        candidate = part.strip()
        if candidate == "*":
            return True
        if candidate.startswith("W/"):
            candidate = candidate[2:].strip()
        if candidate == etag:
            return True
    return False


MAX_TOPIC_CHARS = 100
MAX_QUERY_CHARS = 512
MAX_PRODUCT_NAME_CHARS = 80
MAX_PRODUCT_ALIASES = 10
MAX_KEY_FEATURES = 20


class RelatedLinkRequest(BaseModel):
    """One of the Start Watch form's related links (issue #65)."""
    url: str
    about: str


class _ProductContextRequest(BaseModel):
    """Shared validated product/watch fields for watch, on-demand review, and one-shot search."""
    account: str
    topic: str
    product_brief: str
    # issue #12 (George's decision, 2026-11-24): the Start Watch form's
    # "Product name" (required) and "Also called" (optional) fields. The
    # written-draft name trigger reads only these, never the brief text.
    product_name: str
    product_aliases: List[str] = Field(default_factory=list)
    # issue #12 (George's decision, 2026-11-25): the form's optional "Key
    # features" list. The written-draft feature-term trigger reads only this
    # field, never the brief text.
    key_features: List[str] = Field(default_factory=list)
    # issue #41 (George's decision, 2026-11-26): the form's required "Product
    # URL" (https). Code appends it to drafts that name the product.
    product_url: str
    # issue #65 (George's decision, 2026-12-08): the form's optional related
    # links. The reply plan picks the one that fits a post, and a draft that
    # names the product ends with it instead of the product URL.
    related_links: List[RelatedLinkRequest] = Field(default_factory=list)

    @field_validator("account")
    @classmethod
    def account_is_valid(cls, value: str) -> str:
        account = value.strip()
        if account.startswith("@"):
            account = account[1:].strip()
        if not account:
            raise ValueError("Account is required")
        if not HANDLE_PATTERN.match(account):
            raise ValueError("Account must be a valid X handle (1-15 letters, digits or underscores)")
        return account

    @field_validator("topic")
    @classmethod
    def topic_is_valid(cls, value: str) -> str:
        topic = value.strip()
        if not topic:
            raise ValueError("Topic is required")
        if len(topic) > MAX_TOPIC_CHARS:
            raise ValueError(f"Topic must be at most {MAX_TOPIC_CHARS} characters")
        if _has_control_chars(topic):
            raise ValueError("Topic cannot contain control characters")
        return topic

    @field_validator("product_brief")
    @classmethod
    def product_brief_is_valid(cls, value: str) -> str:
        brief = value.strip()
        if not brief:
            raise ValueError("Product brief is required")
        if len(brief.encode("utf-8")) > MAX_BRIEF_BYTES:
            raise ValueError(f"Product brief must be at most {MAX_BRIEF_BYTES} bytes")
        return brief

    @field_validator("product_url")
    @classmethod
    def product_url_is_https(cls, value: str) -> str:
        url = value.strip()
        error = product_url_error(url)
        if error:
            raise ValueError(error)
        return url

    @field_validator("product_name")
    @classmethod
    def product_name_is_set(cls, value: str) -> str:
        name = " ".join(value.split())
        if not name:
            raise ValueError("Product name is required")
        if len(name) > MAX_PRODUCT_NAME_CHARS:
            raise ValueError(f"Product name must be at most {MAX_PRODUCT_NAME_CHARS} characters")
        return name

    @field_validator("product_aliases")
    @classmethod
    def product_aliases_are_names(cls, value: List[str]) -> List[str]:
        aliases: List[str] = []
        for alias in value:
            alias = " ".join(alias.split())
            if not alias or alias.casefold() in (a.casefold() for a in aliases):
                continue  # blanks and repeats from the comma-separated field
            if len(alias) > MAX_PRODUCT_NAME_CHARS:
                raise ValueError(f"Each alias must be at most {MAX_PRODUCT_NAME_CHARS} characters")
            aliases.append(alias)
        if len(aliases) > MAX_PRODUCT_ALIASES:
            raise ValueError(f"At most {MAX_PRODUCT_ALIASES} aliases")
        return aliases

    @field_validator("key_features")
    @classmethod
    def key_features_are_short_terms(cls, value: List[str]) -> List[str]:
        """A key feature is the short name of a feature, not a sentence about
        it. An entry the trigger could not use is refused, so the founder is
        told, instead of being dropped."""
        for feature in value:
            feature = " ".join(feature.split())
            if not feature:
                continue  # a blank from the comma-separated field
            if not feature_term_words(feature):
                raise ValueError(f'Key feature "{feature}" has no letter or digit')
            if len(feature.split()) > MAX_FEATURE_TERM_WORDS:
                raise ValueError(
                    f"Each key feature must be at most {MAX_FEATURE_TERM_WORDS} words "
                    f'(got {len(feature.split())}: "{feature}")'
                )
            if len(feature) > MAX_PRODUCT_NAME_CHARS:
                raise ValueError(f"Each key feature must be at most {MAX_PRODUCT_NAME_CHARS} characters")
        features = clean_feature_terms(value)  # trimmed, without blanks and repeats
        if len(features) > MAX_KEY_FEATURES:
            raise ValueError(f"At most {MAX_KEY_FEATURES} key features")
        return features

    @model_validator(mode="after")
    def related_links_are_valid(self) -> "_ProductContextRequest":
        """Trims each link and refuses a list the watch could not use; checked
        after the fields so a repeat of the product URL is found."""
        links = [RelatedLink(url=link.url.strip(), about=" ".join(link.about.split())) for link in self.related_links]
        error = related_links_error(links, self.product_url)
        if error:
            raise ValueError(error)
        self.related_links = [RelatedLinkRequest(url=link.url, about=link.about) for link in links]
        return self

    def to_product_context(self) -> ProductContext:
        return ProductContext(
            account=self.account,
            topic=self.topic,
            product_brief=self.product_brief,
            product_name=self.product_name,
            product_url=self.product_url,
            product_aliases=list(self.product_aliases),
            key_features=list(self.key_features),
            related_links=[RelatedLink(url=link.url, about=link.about) for link in self.related_links],
        )


class StartWatchRequest(_ProductContextRequest):
    """Request to start a topic watch."""
    query: str

    @field_validator("query")
    @classmethod
    def query_is_valid(cls, value: str) -> str:
        query = value.strip()
        if not query:
            raise ValueError("Query is required")
        if len(query) > MAX_QUERY_CHARS:
            raise ValueError(f"Query must be at most {MAX_QUERY_CHARS} characters")
        return query


class StartReviewRequest(_ProductContextRequest):
    """Request to start an on-demand review for a single X post."""
    post_url_or_id: str

    @field_validator("post_url_or_id")
    @classmethod
    def post_url_or_id_is_valid(cls, value: str) -> str:
        parse_post_id(value)
        return value.strip()

    @property
    def post_id(self) -> str:
        return parse_post_id(self.post_url_or_id)


class StartReviewResponse(BaseModel):
    """Response from starting an on-demand single-post review."""
    workflow_id: str
    post_id: str
    already_exists: bool
    cost_usd: float = 0.0
    message: str


class SearchOnceRequest(StartWatchRequest):
    """Request for a one-shot X search and review fan-out (no persistent watch)."""
    max_results: Optional[int] = Field(default=None, ge=1, le=100)


class SearchOnceResponse(BaseModel):
    """Response from a one-shot X search and review fan-out."""
    found_count: int
    started_workflow_ids: List[str]
    already_existing_workflow_ids: List[str]
    cost_usd: float


class StartWatchResponse(BaseModel):
    """Response from starting a watch."""
    workflow_id: str
    message: str


class ApproveRequest(BaseModel):
    """Request to approve a review."""
    posted_url: str
    client_request_id: str
    post_anyway: bool = False  # Per ADR-0006 Amendment E
    # The draft the founder saw (issue #15 review): its text and its
    # edited-text gate state (null if never edited). A mismatch is 409
    # draft_changed. Both required (draft_gate_state may be null), so no
    # caller approves a draft unchecked. (The workflow argument stays
    # optional: approvals recorded before it replay with three arguments,
    # and validators do not run on replay.)
    draft_text: str
    draft_gate_state: Optional[str]

    @field_validator("posted_url")
    @classmethod
    def trim_posted_url(cls, value: str) -> str:
        # A pasted URL often carries a space or newline; the workflow's
        # validator accepts only the bare URL
        return value.strip()


class SkipRequest(BaseModel):
    """Request to skip a review."""
    reason: str
    client_request_id: str


class EditRequest(BaseModel):
    """Request to edit a draft."""
    new_text: str
    client_request_id: str


class NudgeRequest(BaseModel):
    """Request to nudge a draft."""
    instruction: str
    client_request_id: str


class ConfirmPostedRequest(BaseModel):
    """Request to confirm posted reply."""
    reply_url: str
    client_request_id: str

    @field_validator("reply_url")
    @classmethod
    def canonical_reply_url(cls, value: str) -> str:
        """Trim the pasted URL (a paste often carries a space or newline; the
        workflow's validator accepts only the bare URL), and send an X status
        URL as https://x.com/i/web/status/<id>: the URL is an update argument,
        recorded in the Review's history, and a pasted URL can carry someone
        else's handle (issue #23). Other values go on unchanged for the
        validator to reject (a rejected update is not recorded)."""
        value = value.strip()
        match = X_POST_URL_RE.match(value)
        return f"https://x.com/i/web/status/{match.group(1)}" if match else value


@app.post("/api/watch/start", response_model=StartWatchResponse)
async def start_watch(request: StartWatchRequest):
    """Start a topic watch workflow."""
    if not temporal_client:
        raise HTTPException(status_code=500, detail="Temporal client not connected")
    
    settings = get_settings()
    workflow_id = f"watch:{request.account}:{request.topic}"
    
    # Create configs for determinism
    from backend.workflows.review import ReviewConfig
    from backend.workflows.topic_watch import TopicWatchConfig
    review_config = ReviewConfig.from_settings(settings)
    # S-3: Allow sub-floor poll interval only with fake adapter (test-only)
    allow_sub_floor = (
        settings.watch_poll_interval_hours == 0 and 
        settings.x_client_adapter == 'fake'
    )
    topic_watch_config = TopicWatchConfig(
        poll_interval_hours=settings.watch_poll_interval_hours,
        activity_timeout_medium_sec=settings.activity_timeout_medium_sec,
        activity_max_attempts=settings.activity_max_attempts,
        allow_sub_floor_poll=allow_sub_floor,
    )
    
    try:
        await temporal_client.start_workflow(
            TopicWatchWorkflow.run,
            TopicWatchInput(
                account=request.account,
                topic=request.topic,
                query=request.query,
                product_brief=request.product_brief,
                max_results=settings.watch_max_results,
                confidence_threshold=settings.confidence_threshold,
                config=topic_watch_config,
                review_config=review_config,
                product_name=request.product_name,
                product_aliases=request.product_aliases,
                key_features=request.key_features,
                product_url=request.product_url,
                # None, not [], for a watch without them: its input is as before
                related_links=[RelatedLink(url=link.url, about=link.about) for link in request.related_links] or None,
            ),
            id=workflow_id,
            task_queue="x-conversation-finder",
        )
        
        return StartWatchResponse(
            workflow_id=workflow_id,
            message=f"Started watch for topic '{request.topic}'",
        )
    
    except Exception as e:
        if "already exists" in str(e).lower():
            # A running watch keeps the brief, product name, other names, key
            # features and product URL it was started with (issues #12, #41:
            # stop it first to change them)
            return StartWatchResponse(
                workflow_id=workflow_id,
                message=(
                    f"Watch already running for topic '{request.topic}'. Its product name, other "
                    "names, key features, product URL and brief were not changed; stop the watch "
                    "first to change them."
                ),
            )
        logger.error("Start watch failed for %s: %s", workflow_id, e, exc_info=e)
        return error_response(500, "server_error", f"Failed to start watch: {e}")


# --- Watch list: search health of each watch ---
# A running watch answers its get_status query (backend/workflows/
# topic_watch.py): after SEARCH_FAILURE_WARNING_THRESHOLD transient search
# failures in a row it is flagged, so the owner sees that it finds nothing.
# A watch whose newest run failed (a permanent search error, or any error on
# code from before the transient-error patch) is listed too, until it is
# restarted under the same id or WATCH_FAILED_LIST_DAYS pass. Each id is
# judged by its newest run, so a failure followed by a restart that was
# later stopped is not listed.

WATCH_FAILED_LIST_DAYS = 7
WATCH_STATUS_QUERY_TIMEOUT_SEC = 5.0
WATCH_LIST_PAGE_SIZE = 100


def watch_account_and_topic(workflow_id: str) -> tuple[str, str]:
    """Split "watch:{account}:{topic}" (start_watch's id); the topic may hold ':'."""
    parts = workflow_id.split(":", 2)
    if len(parts) == 3 and parts[0] == "watch":
        return parts[1], parts[2]
    return "", workflow_id


def _newer_run(a, b):
    """The run started later (a running run wins a tie)."""
    a_key = (a.start_time or datetime.min.replace(tzinfo=timezone.utc), a.close_time is None)
    b_key = (b.start_time or datetime.min.replace(tzinfo=timezone.utc), b.close_time is None)
    return b if b_key > a_key else a


async def _watch_status(workflow_id: str, run_id: str) -> tuple[Optional[dict], Optional[str]]:
    """A running watch's get_status answer, or why there is none (for
    example no worker is running to answer it)."""
    try:
        handle = temporal_client.get_workflow_handle(workflow_id, run_id=run_id)
        status = await asyncio.wait_for(handle.query("get_status"), WATCH_STATUS_QUERY_TIMEOUT_SEC)
        return status, None
    except asyncio.TimeoutError:
        return None, "The watch did not answer in time. Is the worker running?"
    except Exception as e:
        logger.warning("get_status query failed for %s: %s", workflow_id, e)
        return None, f"The watch's status could not be read: {e}"


def _watch_row(wf, state, status=None, status_error=None):
    account, topic = watch_account_and_topic(wf.id)
    failures = (status or {}).get("consecutive_search_failures") or 0
    return {
        "workflow_id": wf.id,
        "account": account,
        "topic": topic,
        "state": state,
        "started_at": wf.start_time.isoformat() if wf.start_time else None,
        "closed_at": wf.close_time.isoformat() if wf.close_time and state == "failed" else None,
        "status": status,
        "status_error": status_error,
        "search_warning": state == "running" and failures >= SEARCH_FAILURE_WARNING_THRESHOLD,
        # the last search was refused by the daily X budget; the watch
        # searches again at its next poll
        "budget_paused": state == "running" and bool((status or {}).get("budget_paused_at")),
    }


@app.get("/api/watches")
async def list_watches():
    """The watches: running ones with their search health, and recently
    failed ones that were not restarted."""
    if not temporal_client:
        return temporal_not_connected()

    since = (datetime.now(timezone.utc) - timedelta(days=WATCH_FAILED_LIST_DAYS)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    # Every running run and every run closed in the window (failed, stopped,
    # continued as new), newest run per id. The SDK's iterator reads every
    # page, so no watch is left out.
    newest = {}
    try:
        async for wf in temporal_client.list_workflows(
            f'WorkflowType="TopicWatch" AND (ExecutionStatus="Running" OR CloseTime > "{since}")',
            page_size=WATCH_LIST_PAGE_SIZE,
        ):
            kept = newest.get(wf.id)
            newest[wf.id] = wf if kept is None else _newer_run(kept, wf)
    except Exception as e:
        logger.error("Listing watches failed: %s", e, exc_info=e)
        return error_response(500, "server_error", f"Failed to list watches: {e}")

    running = [wf for wf in newest.values() if wf.status == WorkflowExecutionStatus.RUNNING]
    failed = [wf for wf in newest.values() if wf.status == WorkflowExecutionStatus.FAILED]
    statuses = await asyncio.gather(*(_watch_status(wf.id, wf.run_id) for wf in running))
    watches = [_watch_row(wf, "running", status, error) for wf, (status, error) in zip(running, statuses)]
    watches += [_watch_row(wf, "failed") for wf in failed]
    watches.sort(key=lambda w: (w["state"] != "failed", not w["search_warning"], w["workflow_id"]))
    return {
        "watches": watches,
        "search_failure_warning_threshold": SEARCH_FAILURE_WARNING_THRESHOLD,
    }


_WORKFLOW_STATUS_NAMES = {
    WorkflowExecutionStatus.RUNNING: "running",
    WorkflowExecutionStatus.COMPLETED: "completed",
    WorkflowExecutionStatus.FAILED: "failed",
    WorkflowExecutionStatus.CANCELED: "canceled",
    WorkflowExecutionStatus.TERMINATED: "terminated",
    WorkflowExecutionStatus.CONTINUED_AS_NEW: "continued_as_new",
    WorkflowExecutionStatus.TIMED_OUT: "timed_out",
}


@app.post("/api/watches/{workflow_id:path}/stop")
async def stop_watch(workflow_id: str):
    """Send a stop signal to a running TopicWatch workflow."""
    invalid = validate_watch_workflow_id(workflow_id)
    if invalid is not None:
        return invalid
    if not temporal_client:
        return temporal_not_connected()

    try:
        handle = temporal_client.get_workflow_handle(workflow_id)
        await handle.signal("stop")
        return {"workflow_id": workflow_id, "message": "Stop requested"}
    except Exception as e:
        if isinstance(e, RPCError) and e.status == RPCStatusCode.NOT_FOUND:
            return error_response(404, "not_found", f"Watch not found or no longer running: {e.message}")
        logger.error("Stop watch failed for %s: %s", workflow_id, e, exc_info=e)
        return error_response(500, "server_error", f"Failed to stop watch: {e}")


@app.get("/api/watches/{workflow_id:path}")
async def get_watch(workflow_id: str):
    """Describe one TopicWatch workflow and (when running) its search health."""
    invalid = validate_watch_workflow_id(workflow_id)
    if invalid is not None:
        return invalid
    if not temporal_client:
        return temporal_not_connected()

    try:
        handle = temporal_client.get_workflow_handle(workflow_id)
        desc = await handle.describe()
    except Exception as e:
        if isinstance(e, RPCError) and e.status == RPCStatusCode.NOT_FOUND:
            return error_response(404, "not_found", f"Watch not found: {e.message}")
        logger.error("Describe watch failed for %s: %s", workflow_id, e, exc_info=e)
        return error_response(500, "server_error", f"Failed to describe watch: {e}")

    state = _WORKFLOW_STATUS_NAMES.get(desc.status, "unknown")
    watch_status, status_error = (
        await _watch_status(desc.id, desc.run_id) if state == "running" else (None, None)
    )
    row = _watch_row(desc, state, watch_status, status_error)
    if desc.close_time:
        row["closed_at"] = desc.close_time.isoformat()
    return row


def build_reply_intent_url(post_id: Optional[str], draft_text: Optional[str]) -> Optional[str]:
    """Build a pre-filled X Web Intent URL for replying by hand (ADR-0004).

    Never produces a URL for a missing/removed post or empty/redacted draft.
    """
    if (
        not isinstance(post_id, str)
        or not post_id.strip()
        or not isinstance(draft_text, str)
        or not draft_text.strip()
        or draft_text == POST_TEXT_REMOVED
    ):
        return None
    params = urlencode({"in_reply_to": post_id.strip(), "text": draft_text}, quote_via=quote)
    return f"https://x.com/intent/post?{params}"


def _review_card_account(card: Dict[str, Any]) -> str:
    workflow_id = card.get("workflow_id")
    if not isinstance(workflow_id, str):
        return ""
    parts = workflow_id.split(":", 2)
    return parts[1].lower() if len(parts) == 3 and parts[0] == "review" else ""


def _card_confidence(card: Dict[str, Any]) -> float:
    evidence = card.get("evidence")
    score = evidence.get("confidence_score") if isinstance(evidence, dict) else None
    if isinstance(score, bool) or not isinstance(score, (int, float)) or math.isnan(score):
        return 0.0
    return float(score)


def _card_queue_priority(card: Dict[str, Any]) -> float:
    priority = card.get("queue_priority")
    if isinstance(priority, bool) or not isinstance(priority, (int, float)) or math.isnan(priority):
        return _card_confidence(card)
    return float(priority)


def compact_review_card(card: Dict[str, Any]) -> Dict[str, Any]:
    """Return a slim, context-efficient representation of a review card for
    agents and CLIs while preserving removal redactions."""
    post = card.get("post") if isinstance(card.get("post"), dict) else {}
    evidence = card.get("evidence") if isinstance(card.get("evidence"), dict) else {}
    draft = evidence.get("draft") if isinstance(evidence.get("draft"), dict) else None
    reach = card.get("reach") if isinstance(card.get("reach"), dict) else None
    text_removed = bool(post.get("text_removed"))
    post_id = post.get("id")

    compact_post: Dict[str, Any] = {
        "id": post_id,
        "text": post.get("text"),
        "text_removed": text_removed,
        "created_at": post.get("created_at"),
    }
    if not text_removed:
        author = post.get("author") if isinstance(post.get("author"), dict) else None
        compact_post["url"] = post.get("url")
        compact_post["author"] = (
            {
                "username": author.get("username"),
                "name": author.get("name"),
                "followers_count": author.get("followers_count"),
            }
            if author is not None
            else None
        )

    draft_text = draft.get("text") if draft is not None else None
    compact_draft = None
    if draft is not None:
        gate = draft.get("claim_gate") if isinstance(draft.get("claim_gate"), dict) else None
        compact_draft = {
            "text": draft_text,
            "mode": draft.get("mode"),
            "gate_passed": gate.get("passed") if gate is not None else None,
            "edited_text_gate_state": card.get("edited_text_gate_state"),
        }

    reply_intent_url = (
        None if text_removed else build_reply_intent_url(post_id, draft_text)
    )

    return {
        "workflow_id": card.get("workflow_id"),
        "status": card.get("status"),
        "created_at": card.get("created_at"),
        "updated_at": card.get("updated_at"),
        "post": compact_post,
        "matched_topic": evidence.get("matched_topic"),
        "why_it_fits": evidence.get("why_it_fits"),
        "confidence_score": evidence.get("confidence_score"),
        "reach_score": reach.get("score") if reach is not None else None,
        "reach_highlighted": bool(card.get("reach_highlighted")),
        "queue_priority": card.get("queue_priority"),
        "draft": compact_draft,
        "skip_reason": card.get("skip_reason"),
        "posted_url": card.get("posted_url"),
        "reply_post_id": card.get("reply_post_id"),
        "reply_intent_url": reply_intent_url,
    }


@app.get("/api/reviews")
async def list_reviews(
    status: Optional[str] = None,
    account: Optional[str] = None,
    topic: Optional[str] = None,
    min_confidence: Annotated[Optional[float], Query(ge=0.0, le=1.0)] = None,
    sort: Annotated[Optional[Literal["priority", "newest", "confidence"]], Query()] = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[Optional[int], Query(ge=1, le=500)] = None,
    compact: Annotated[bool, Query()] = False,
    if_none_match: Optional[str] = Header(default=None),
    response: Response = None,
):
    """List review cards with optional filtering, sorting, pagination, compact
    mode, and ETag support."""
    cards = await asyncio.to_thread(get_all_cards)
    if isinstance(status, str) and status.strip():
        wanted = status.strip().lower()
        if wanted == "active":
            cards = [c for c in cards if c.get("status") != "skipped"]
        else:
            cards = [c for c in cards if c.get("status") == wanted]

    if isinstance(account, str) and account.strip():
        wanted_account = account.strip().lstrip("@").lower()
        cards = [c for c in cards if _review_card_account(c) == wanted_account]

    if isinstance(topic, str) and topic.strip():
        wanted_topic = topic.strip().lower()
        filtered_topic = []
        for card in cards:
            evidence = card.get("evidence") if isinstance(card.get("evidence"), dict) else {}
            matched = evidence.get("matched_topic")
            if isinstance(matched, str) and matched != POST_TEXT_REMOVED and wanted_topic in matched.lower():
                filtered_topic.append(card)
        cards = filtered_topic

    if min_confidence is not None:
        cards = [c for c in cards if _card_confidence(c) >= min_confidence]

    if sort == "priority":
        pending = [c for c in cards if c.get("status") == "pending"]
        other = [c for c in cards if c.get("status") != "pending"]
        pending.sort(key=lambda c: c.get("created_at") or "", reverse=True)
        pending.sort(key=_card_queue_priority, reverse=True)
        other.sort(key=lambda c: c.get("created_at") or "", reverse=True)
        cards = pending + other
    elif sort == "newest":
        cards.sort(key=lambda c: c.get("created_at") or "", reverse=True)
    elif sort == "confidence":
        cards.sort(key=lambda c: c.get("created_at") or "", reverse=True)
        cards.sort(key=_card_confidence, reverse=True)

    total_count = len(cards)
    if offset:
        cards = cards[offset:]
    if limit is not None:
        cards = cards[:limit]
    if compact:
        cards = [compact_review_card(c) for c in cards]

    # get_all_cards() returns dicts directly (NN1: no double JSON encoding)
    payload = {
        "cards": cards,
        "count": len(cards),
    }
    etag = _etag_for_reviews(payload)
    headers = {
        "ETag": etag,
        "Cache-Control": "no-cache",
        "X-Total-Count": str(total_count),
    }
    if _etag_matches(if_none_match, etag):
        return Response(status_code=304, headers=headers)
    if response is not None:
        for key, value in headers.items():
            response.headers[key] = value
    return payload


@app.post("/api/reviews/start", response_model=StartReviewResponse)
async def start_review(request: StartReviewRequest):
    """Fetch a single X post (read-only), store it in SQLite, and start a
    text-free ReviewWorkflow without creating a TopicWatch."""
    if not temporal_client:
        return temporal_not_connected()

    try:
        result = await start_single_post_review(
            post_url_or_id=request.post_url_or_id,
            context=request.to_product_context(),
            temporal_client=temporal_client,
            x_client_factory=on_demand_x_client,
        )
        return StartReviewResponse(**result)
    except OnDemandError as e:
        return error_response(e.status_code, e.code, e.detail, **e.extra)
    except Exception as e:
        logger.error("Start review failed for %s: %s", request.post_id, e, exc_info=e)
        return error_response(500, "server_error", f"Failed to start review: {e}")


@app.post("/api/search/once", response_model=SearchOnceResponse)
async def search_once(request: SearchOnceRequest):
    """Run a single read-only X recent search and fan out text-free ReviewWorkflows
    without starting a persistent TopicWatch."""
    if not temporal_client:
        return temporal_not_connected()

    try:
        result = await search_once_and_start_reviews(
            query=request.query,
            max_results=request.max_results,
            context=request.to_product_context(),
            temporal_client=temporal_client,
            x_client_factory=on_demand_x_client,
        )
        return SearchOnceResponse(**result)
    except OnDemandError as e:
        return error_response(e.status_code, e.code, e.detail, **e.extra)
    except Exception as e:
        logger.error("One-shot search failed for account %s: %s", request.account, e, exc_info=e)
        return error_response(500, "server_error", f"Failed to run one-shot search: {e}")


@app.post("/api/reviews/{workflow_id}/approve")
async def approve_review(workflow_id: str, request: ApproveRequest):
    """
    Send approve update to a review workflow.
    
    Per ADR-0006 Amendment E: Now an Update (not Signal) with validation.
    Requires post_anyway=true if edited text failed re-gate: otherwise 409
    with code "post_anyway_required", "gate_state" and "failing_sentences"
    (issue #15). 409 "post_removed" means the target post was gone on the
    re-fetch and the review is skipped (issue #9); 409 "not_ready" means the
    card is not stored yet (issue #20). See REJECTION_CODES.
    """
    invalid = validate_review_workflow_id(workflow_id)
    if invalid is not None:
        return invalid
    if not temporal_client:
        return temporal_not_connected()
    
    try:
        handle = temporal_client.get_workflow_handle(workflow_id)
        result = await handle.execute_update(
            "approve",
            args=[
                request.posted_url,
                request.client_request_id,
                request.post_anyway,
                # issue #23: the draft's digest, not its text, enters the history
                {
                    "text_sha256": review_docs.text_digest(request.draft_text),
                    "gate_state": request.draft_gate_state,
                },
            ]
        )
        
        return {"message": result}

    except Exception as e:
        return await asyncio.to_thread(review_error_response, e, "Approve", workflow_id)


@app.post("/api/reviews/{workflow_id}/skip")
async def skip_review(workflow_id: str, request: SkipRequest):
    """Send skip signal to a review workflow."""
    invalid = validate_review_workflow_id(workflow_id)
    if invalid is not None:
        return invalid
    if not temporal_client:
        return temporal_not_connected()
    
    try:
        handle = temporal_client.get_workflow_handle(workflow_id)
        await handle.signal(
            "skip",
            args=[request.reason, request.client_request_id]
        )
        
        return {"message": "Skipped"}
    
    except Exception as e:
        return await asyncio.to_thread(review_error_response, e, "Skip")


@app.post("/api/reviews/{workflow_id}/edit")
async def edit_review(workflow_id: str, request: EditRequest):
    """Send edit update to a review workflow (errors: see REJECTION_CODES)."""
    invalid = validate_review_workflow_id(workflow_id)
    if invalid is not None:
        return invalid
    if not temporal_client:
        return temporal_not_connected()
    
    try:
        handle = temporal_client.get_workflow_handle(workflow_id)
        result, text_free = await send_founder_text(
            handle, workflow_id, "edit", "edit", request.new_text, request.client_request_id
        )
        if text_free:
            result = await asyncio.to_thread(stored_draft_text, workflow_id)
        
        # As for a nudge below: if the post's removal was recorded while the
        # edit was checked, the stored card is redacted and the text is not
        # echoed back either
        if await asyncio.to_thread(card_post_text_removed, workflow_id):
            result = POST_TEXT_REMOVED
        
        return {"message": "Edited", "new_text": result}
    
    except Exception as e:
        return await asyncio.to_thread(review_error_response, e, "Edit", workflow_id)


@app.post("/api/reviews/{workflow_id}/nudge")
async def nudge_review(workflow_id: str, request: NudgeRequest):
    """Send nudge update to a review workflow (errors: see REJECTION_CODES;
    a redraft the gate refuses is 422 "rejected" with its reasons)."""
    invalid = validate_review_workflow_id(workflow_id)
    if invalid is not None:
        return invalid
    if not temporal_client:
        return temporal_not_connected()
    
    try:
        handle = temporal_client.get_workflow_handle(workflow_id)
        result, text_free = await send_founder_text(
            handle, workflow_id, "nudge", "nudge", request.instruction, request.client_request_id
        )
        if text_free:
            result = await asyncio.to_thread(stored_draft_text, workflow_id)
        
        # issue #9 / #12: another Review of the post can record its removal
        # while this redraft runs. The card write is stored redacted; the
        # redraft returned here is model text that can quote the post, so it
        # is withheld too (as GET /api/reviews/{id} applies a stored removal).
        if await asyncio.to_thread(card_post_text_removed, workflow_id):
            result = POST_TEXT_REMOVED
        
        return {"message": "Nudged", "new_draft": result}
    
    except Exception as e:
        return await asyncio.to_thread(review_error_response, e, "Nudge", workflow_id)


@app.get("/api/reviews/{workflow_id}/reply-intent")
async def get_review_reply_intent(workflow_id: str):
    """Return the current draft and a pre-filled X Web Intent URL for posting
    by hand (ADR-0004), respecting post-removal redaction."""
    invalid = validate_review_workflow_id(workflow_id)
    if invalid is not None:
        return invalid
    if not temporal_client:
        return temporal_not_connected()

    try:
        handle = temporal_client.get_workflow_handle(workflow_id)
        card = await handle.query("get_card")
    except Exception as e:
        return await asyncio.to_thread(review_error_response, e, "Get reply intent")
    if card.get("text_free"):
        card = await asyncio.to_thread(text_free_card, workflow_id, card)
    card = await asyncio.to_thread(apply_stored_removal, workflow_id, card)

    if card.get("in_progress"):
        return error_response(409, "not_ready", "Review is still in progress and has no draft yet.")
    post = card.get("post") if isinstance(card.get("post"), dict) else {}
    if post.get("text_removed"):
        return error_response(409, "post_removed", "The target post was removed.")
    evidence = card.get("evidence") if isinstance(card.get("evidence"), dict) else {}
    draft = evidence.get("draft") if isinstance(evidence.get("draft"), dict) else None
    draft_text = draft.get("text") if draft is not None else None
    post_id = post.get("id")
    reply_intent_url = build_reply_intent_url(post_id, draft_text)
    if reply_intent_url is None:
        return error_response(409, "not_ready", "Review does not have a draft ready to post.")

    return {
        "workflow_id": workflow_id,
        "status": card.get("status"),
        "post_id": post_id,
        "post_url": post.get("url"),
        "draft_text": draft_text,
        "draft_gate_state": card.get("edited_text_gate_state"),
        "reply_intent_url": reply_intent_url,
    }


@app.get("/api/reviews/{workflow_id}")
async def get_review(workflow_id: str):
    """Get a review card by workflow ID.

    issue #20: while the Review is still researching, planning or drafting,
    the result is the in-progress state from get_card ("in_progress": true,
    "status" names the stage, "evidence": null), not a 404. 404 only when
    there is no such workflow.
    """
    invalid = validate_review_workflow_id(workflow_id)
    if invalid is not None:
        return invalid
    if not temporal_client:
        return temporal_not_connected()
    
    try:
        handle = temporal_client.get_workflow_handle(workflow_id)
        result = await handle.query("get_card")
    except Exception as e:
        return await asyncio.to_thread(review_error_response, e, "Get review")
    if result.get("text_free"):
        # issue #23: the content is on the stored card
        result = await asyncio.to_thread(text_free_card, workflow_id, result)

    # issue #9: a removal recorded outside this workflow (eval re-fetch,
    # another account's Review of the post) applies to the query too
    return await asyncio.to_thread(apply_stored_removal, workflow_id, result)


@app.post("/api/reviews/{workflow_id}/confirm_posted")
async def confirm_posted_review(workflow_id: str, request: ConfirmPostedRequest):
    """Send confirm_posted update to a review workflow (errors: see
    REJECTION_CODES; a URL that is not a reply to the post is 422 "rejected")."""
    invalid = validate_review_workflow_id(workflow_id)
    if invalid is not None:
        return invalid
    if not temporal_client:
        return temporal_not_connected()
    
    try:
        handle = temporal_client.get_workflow_handle(workflow_id)
        result = await handle.execute_update(
            "confirm_posted",
            args=[request.reply_url, request.client_request_id]
        )
        
        return {"message": "Confirmed", "result": result}
    
    except Exception as e:
        return await asyncio.to_thread(review_error_response, e, "Confirm posted", workflow_id)


@app.get("/api/budget")
async def get_budget():
    """Get today's budget usage for the spend meter."""
    return await asyncio.to_thread(get_today_budget)


# --- Skipped accounts (issue #48) ---
# One list for every watch. Each watch reads it at its next search
# (backend/skipped_accounts.py), so a change needs no watch restart. A
# request adds or removes handles, never replaces the list, so a delayed or
# retried request cannot undo another change.

class SkippedAccountsRequest(BaseModel):
    """Handles to add."""
    handles: List[str]

    @field_validator("handles")
    @classmethod
    def handles_are_x_handles(cls, value: List[str]) -> List[str]:
        return normalize_handles(value)


@app.get("/api/settings/skipped-accounts")
async def get_skipped_accounts_setting():
    """The skipped accounts, lowercase and without "@"."""
    return {"handles": await asyncio.to_thread(get_skipped_accounts)}


@app.post("/api/settings/skipped-accounts")
async def add_skipped_accounts_setting(request: SkippedAccountsRequest):
    """Add handles; returns the list. A value that is not an X handle is 422
    "invalid_request" with the reason in "errors", and nothing is added."""
    try:
        return {"handles": await asyncio.to_thread(add_skipped_accounts, request.handles)}
    except ValueError as e:  # the list would pass the maximum
        return error_response(422, "invalid_request", str(e))


@app.delete("/api/settings/skipped-accounts/{handle}")
async def remove_skipped_account_setting(handle: str):
    """Remove one handle (removing one not on the list changes nothing);
    returns the list."""
    try:
        return {"handles": await asyncio.to_thread(remove_skipped_accounts, [handle])}
    except ValueError as e:
        return error_response(422, "invalid_request", str(e))


# --- Brief suggestions from the product page (issue #42) ---
# The Start Watch form reads the page at the Product URL and asks the model
# once for brief sentences the page supports. It runs here, in the API, not
# in a workflow: the page text stays out of Temporal history, and nothing is
# stored (backend/brief_suggestions.py).

class BriefSuggestionsRequest(BaseModel):
    product_url: str
    product_brief: str = ""
    product_name: Optional[str] = None


# code -> HTTP status. The UI shows "detail" and keeps the form usable.
BRIEF_SUGGESTION_ERRORS = {
    URL_INVALID: 400,
    URL_REFUSED: 400,
    BRIEF_TOO_LONG: 400,
    PAGE_NOT_FOUND: 422,
    UNSUPPORTED_CONTENT: 422,
    FETCH_FAILED: 502,
    RATE_LIMITED: 503,
    MODEL_ANSWER_UNUSABLE: 502,
}


def brief_suggestion_adapters() -> tuple:
    """(page fetcher, suggester) for this API process. The suggester follows
    REPLY_AGENT_ADAPTER, as the drafter and the checker do; tests replace
    this function with fakes."""
    settings = get_settings()
    fetcher = HttpPageFetcher(max_text_bytes=settings.suggest_max_page_bytes)
    if settings.reply_agent_adapter == "plain":
        return fetcher, _get_plain_brief_suggester()
    return fetcher, FakeBriefSuggester()


@app.get("/api/brief/suggestions/cost")
async def get_brief_suggestion_cost():
    """The worst-case cost of one "Suggest brief additions" click."""
    return brief_suggestion_cost_estimate()


@app.post("/api/brief/suggestions")
async def post_brief_suggestions(request: BriefSuggestionsRequest):
    """Read the product page and return checked suggestions; store nothing."""
    settings = get_settings()
    allowed, retry_after, rate_token = _suggest_rate_limiter.allow(settings.suggest_rate_limit_per_min)
    if not allowed:
        response = error_response(
            429,
            "rate_limited",
            f"Too many brief suggestion requests. Try again in {retry_after} seconds.",
        )
        response.headers["Retry-After"] = str(retry_after)
        return response
    try:
        fetcher, suggester = brief_suggestion_adapters()
        return await suggest_brief_additions(
            request.product_url, request.product_brief, request.product_name, fetcher, suggester,
        )
    except (PageFetchError, BriefSuggestionError) as e:
        if e.code in (URL_INVALID, URL_REFUSED, BRIEF_TOO_LONG):
            _suggest_rate_limiter.refund(rate_token)
        return error_response(BRIEF_SUGGESTION_ERRORS.get(e.code, 422), e.code, e.message)
    except ApplicationError as e:
        # The budget's own refusals (daily cap, kill switch) say why; any
        # other ApplicationError of the call (a truncated answer, an
        # unmetered call) is reported by type only
        if e.type == "BudgetExceeded":
            return error_response(429, "budget_exceeded", f"No suggestion call was made: {e.message}")
        logger.error("Brief suggestion call failed: %s", e.type)
        return error_response(502, "model_failed", f"The suggestion call failed ({e.type}). Try again.")
    except Exception as e:
        # A provider error can echo the request, which holds the page text:
        # log and return the error's type only
        logger.error("Brief suggestion call failed: %s", type(e).__name__)
        return error_response(502, "model_failed", f"The suggestion call failed ({type(e).__name__}). Try again.")


if __name__ == "__main__":
    import uvicorn
    settings = get_settings()
    
    logging.basicConfig(level=logging.INFO)
    
    uvicorn.run(
        "backend.api:app",
        host=settings.api_host,
        port=settings.api_port,
        reload=settings.api_reload,
    )
