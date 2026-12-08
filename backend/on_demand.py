"""On-demand single-post review and one-shot topic search helpers.

Runs read-only X lookups and searches directly from the API process while
preserving every repository invariant:
- Claim-Check boundary (issue #23): fetched posts are stored in SQLite
  (`backend/review_docs.py`) before starting `ReviewWorkflow` with `post=None`
  and `post_id=post.id`, so no post text or author handle enters Temporal
  Event History.
- Removal duty (issues #9, #22): posts whose removal is already recorded are
  refused (409) on single-post start and filtered out on one-shot search.
- Retry-aware daily budget accounting (issue #8, #17): every X lookup/search
  reserves reads atomically via `backend/budget.py`, reconciles to actual
  billable reads, and releases the reservation on unbilled X errors.
- Global skipped accounts (issue #48): one-shot search applies `-from:` query
  exclusions and post-search author filtering identically to `XActivities.search_recent`.
"""

import asyncio
from dataclasses import dataclass, field
import logging
import re
from typing import Any, Callable, Dict, List, Optional
import uuid

import httpx
from temporalio.common import WorkflowIDReusePolicy
from temporalio.exceptions import ApplicationError, WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode

from backend import review_docs
from backend.activities.store_activities import post_removal_recorded
from backend.activities.x_activities import x_billed_nothing
from backend.budget import (
    BudgetExceeded,
    reconcile_x_reads,
    release_x_reservation,
    reserve_x_budget,
)
from backend.config import get_settings
from backend.models import Post, RelatedLink
from backend.ports import XClientPort
from backend.skipped_accounts import (
    X_QUERY_MAX_CHARS,
    drop_skipped_authors,
    get_skipped_accounts,
    query_with_skips,
)
from backend.workflows.review import (
    ReviewConfig,
    ReviewInput,
    ReviewWorkflow,
    X_POST_URL_RE,
)

logger = logging.getLogger(__name__)

TASK_QUEUE = "x-conversation-finder"
_NUMERIC_POST_ID_RE = re.compile(r"^[0-9]+\Z")


class OnDemandError(Exception):
    """Structured error from an on-demand API operation."""

    def __init__(
        self,
        status_code: int,
        code: str,
        detail: str,
        extra: Optional[Dict[str, Any]] = None,
    ):
        super().__init__(detail)
        self.status_code = status_code
        self.code = code
        self.detail = detail
        self.extra = dict(extra or {})


@dataclass(frozen=True)
class ProductContext:
    """Validated product/watch context passed to spawned Review workflows."""

    account: str
    topic: str
    product_brief: str
    product_name: str
    product_url: str
    product_aliases: List[str] = field(default_factory=list)
    key_features: List[str] = field(default_factory=list)
    related_links: List[RelatedLink] = field(default_factory=list)  # issue #65


def parse_post_id(post_url_or_id: str) -> str:
    """Extract a canonical numeric X post ID from a numeric ID or X status URL.

    Raises ValueError if `post_url_or_id` is neither a numeric ID nor a valid
    https://(x|twitter).com/.../status/<id> URL.
    """
    if not isinstance(post_url_or_id, str):
        raise ValueError("Post URL or ID must be a string")
    cleaned = post_url_or_id.strip()
    if not cleaned:
        raise ValueError("Post URL or ID is required")
    if _NUMERIC_POST_ID_RE.fullmatch(cleaned):
        return cleaned
    match = X_POST_URL_RE.match(cleaned)
    if match:
        return match.group(1)
    raise ValueError(
        "Post must be a numeric X post ID or a valid https://x.com/.../status/<id> URL"
    )


def _build_review_input(post_id: str, context: ProductContext, settings) -> ReviewInput:
    """Build a text-free ReviewInput referencing the stored post by ID only."""
    return ReviewInput(
        post=None,
        post_id=post_id,
        topic=context.topic,
        product_brief=context.product_brief,
        account=context.account,
        confidence_threshold=settings.confidence_threshold,
        config=ReviewConfig.from_settings(settings),
        product_name=context.product_name,
        product_aliases=list(context.product_aliases),
        key_features=list(context.key_features),
        product_url=context.product_url,
        related_links=list(context.related_links) or None,
    )


async def _review_workflow_exists(temporal_client, workflow_id: str) -> bool:
    """True if Temporal already has a workflow execution with `workflow_id`."""
    handle = temporal_client.get_workflow_handle(workflow_id)
    try:
        await handle.describe()
        return True
    except RPCError as exc:
        if exc.status == RPCStatusCode.NOT_FOUND:
            return False
        raise


def _filter_non_removed_posts(posts: List[Post]) -> List[Post]:
    """Deduplicate by post ID and exclude any post whose removal is recorded."""
    surviving: List[Post] = []
    seen_ids = set()
    for post in posts:
        if post.id in seen_ids:
            continue
        seen_ids.add(post.id)
        if post_removal_recorded(post.id):
            logger.info("Skipping post %s: removal already recorded", post.id)
            continue
        surviving.append(post)
    return surviving


async def _release_x_reservation_safely(
    *,
    reserved_reads: int,
    reservation_date: str,
    workflow_id: str,
    workflow_run_id: str,
    activity_id: str,
    cost_per_read: float,
) -> None:
    """Release an X budget reservation without masking the upstream X error."""
    try:
        await asyncio.to_thread(
            release_x_reservation,
            reserved_reads=reserved_reads,
            reservation_date=reservation_date,
            workflow_id=workflow_id,
            workflow_run_id=workflow_run_id,
            activity_id=activity_id,
            cost_per_read=cost_per_read,
            attempt=1,
        )
    except Exception as release_error:
        logger.error("Could not release X budget reservation: %r", release_error)


def _map_x_error(exc: Exception, action: str) -> OnDemandError:
    """Translate an X client error into an API-facing OnDemandError."""
    if isinstance(exc, ApplicationError) and exc.type == "RateLimitError":
        return OnDemandError(503, "rate_limited", exc.message)
    if isinstance(exc, httpx.HTTPStatusError):
        status_code = exc.response.status_code
        logger.error("%s failed with X HTTP %s", action, status_code)
        return OnDemandError(
            502,
            "x_api_error",
            f"X API returned HTTP {status_code} during {action}.",
        )
    if isinstance(exc, httpx.HTTPError):
        logger.error("%s failed with transport error: %s", action, type(exc).__name__)
        return OnDemandError(
            502,
            "x_api_error",
            f"X API request failed ({type(exc).__name__}) during {action}.",
        )
    if isinstance(exc, ApplicationError):
        logger.error("%s failed with X error: %s", action, exc.type)
        return OnDemandError(
            502,
            "x_api_error",
            f"X API error ({exc.type}) during {action}.",
        )
    logger.error("%s failed: %s", action, exc, exc_info=exc)
    return OnDemandError(
        502,
        "x_api_error",
        f"X API request failed ({type(exc).__name__}) during {action}.",
    )


async def start_single_post_review(
    *,
    post_url_or_id: str,
    context: ProductContext,
    temporal_client,
    x_client_factory: Callable[[], XClientPort],
) -> Dict[str, Any]:
    """Fetch a single X post (read-only), store it in SQLite, and start a text-free ReviewWorkflow.

    Checks removal status and existing workflow presence BEFORE reserving or
    spending X API budget.
    """
    post_id = parse_post_id(post_url_or_id)

    if await asyncio.to_thread(post_removal_recorded, post_id):
        raise OnDemandError(
            409,
            "post_removed",
            f"Post {post_id} was already removed; not fetching or starting a review.",
        )

    review_id = f"review:{context.account}:{post_id}"
    if await _review_workflow_exists(temporal_client, review_id):
        return {
            "workflow_id": review_id,
            "post_id": post_id,
            "already_exists": True,
            "cost_usd": 0.0,
            "message": f"Review {review_id} already exists",
        }

    settings = get_settings()
    x_client = x_client_factory()
    meter_wf_id = f"api:on_demand_lookup:{post_id}"
    meter_run_id = uuid.uuid4().hex
    meter_activity_id = "lookup_post"

    try:
        _, reservation_date = await asyncio.to_thread(
            reserve_x_budget,
            reads_needed=1,
            cost_per_read=settings.x_post_read_cost,
            workflow_id=meter_wf_id,
            workflow_run_id=meter_run_id,
            activity_id=meter_activity_id,
            attempt=1,
        )
    except BudgetExceeded as exc:
        raise OnDemandError(429, "budget_exceeded", exc.message) from exc

    try:
        post = await x_client.lookup_post(post_id)
    except Exception as exc:
        if x_billed_nothing(exc):
            await _release_x_reservation_safely(
                reserved_reads=1,
                reservation_date=reservation_date,
                workflow_id=meter_wf_id,
                workflow_run_id=meter_run_id,
                activity_id=meter_activity_id,
                cost_per_read=settings.x_post_read_cost,
            )
        raise _map_x_error(exc, "post lookup") from exc

    actual_reads = 1 if post is not None else 0
    actual_cost = await asyncio.to_thread(
        reconcile_x_reads,
        reserved_reads=1,
        actual_reads=actual_reads,
        reservation_date=reservation_date,
        workflow_id=meter_wf_id,
        workflow_run_id=meter_run_id,
        activity_id=meter_activity_id,
        cost_per_read=settings.x_post_read_cost,
        attempt=1,
    )

    if post is None:
        raise OnDemandError(404, "post_not_found", f"Post {post_id} was not found on X.")

    if post.id != post_id and await asyncio.to_thread(post_removal_recorded, post.id):
        raise OnDemandError(
            409,
            "post_removed",
            f"Post {post.id} was already removed; not starting a review.",
        )

    await asyncio.to_thread(review_docs.store_posts, [post])

    review_id = f"review:{context.account}:{post.id}"
    review_input = _build_review_input(post.id, context, settings)

    try:
        await temporal_client.start_workflow(
            ReviewWorkflow.run,
            review_input,
            id=review_id,
            task_queue=TASK_QUEUE,
            id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
        )
    except WorkflowAlreadyStartedError:
        return {
            "workflow_id": review_id,
            "post_id": post.id,
            "already_exists": True,
            "cost_usd": actual_cost,
            "message": f"Review {review_id} already exists",
        }

    return {
        "workflow_id": review_id,
        "post_id": post.id,
        "already_exists": False,
        "cost_usd": actual_cost,
        "message": f"Started review for post {post.id}",
    }


async def search_once_and_start_reviews(
    *,
    query: str,
    max_results: Optional[int],
    context: ProductContext,
    temporal_client,
    x_client_factory: Callable[[], XClientPort],
) -> Dict[str, Any]:
    """Run a single read-only X recent search and fan out text-free ReviewWorkflows.

    Never starts a TopicWatch workflow. Applies global skipped accounts, meters
    reads via `backend/budget.py`, excludes removed posts, stores surviving
    posts in SQLite, and deduplicates review workflow IDs.
    """
    settings = get_settings()
    effective_max_results = max_results if max_results is not None else settings.watch_max_results
    x_client = x_client_factory()

    skipped = await asyncio.to_thread(get_skipped_accounts)
    effective_query, left_out = query_with_skips(query, skipped)
    if left_out:
        logger.warning(
            "Skipped accounts left out of the X query (%d-character limit); "
            "their posts are dropped after the search: %s",
            X_QUERY_MAX_CHARS,
            ", ".join(left_out),
        )

    reserved_reads = x_client.billable_max_results(effective_max_results)
    meter_wf_id = f"api:search_once:{context.account}"
    meter_run_id = uuid.uuid4().hex
    meter_activity_id = "search_recent"

    try:
        _, reservation_date = await asyncio.to_thread(
            reserve_x_budget,
            reads_needed=reserved_reads,
            cost_per_read=settings.x_post_read_cost,
            workflow_id=meter_wf_id,
            workflow_run_id=meter_run_id,
            activity_id=meter_activity_id,
            attempt=1,
        )
    except BudgetExceeded as exc:
        raise OnDemandError(429, "budget_exceeded", exc.message) from exc

    try:
        result = await x_client.search_recent(
            query=effective_query,
            max_results=effective_max_results,
        )
    except Exception as exc:
        if x_billed_nothing(exc):
            await _release_x_reservation_safely(
                reserved_reads=reserved_reads,
                reservation_date=reservation_date,
                workflow_id=meter_wf_id,
                workflow_run_id=meter_run_id,
                activity_id=meter_activity_id,
                cost_per_read=settings.x_post_read_cost,
            )
        raise _map_x_error(exc, "recent search") from exc

    actual_reads = result.billable_reads
    actual_cost = await asyncio.to_thread(
        reconcile_x_reads,
        reserved_reads=reserved_reads,
        actual_reads=actual_reads,
        reservation_date=reservation_date,
        workflow_id=meter_wf_id,
        workflow_run_id=meter_run_id,
        activity_id=meter_activity_id,
        cost_per_read=settings.x_post_read_cost,
        attempt=1,
    )

    posts = drop_skipped_authors(result.posts, skipped)
    if len(posts) != len(result.posts):
        logger.info(
            "Dropped %d posts written by skipped accounts",
            len(result.posts) - len(posts),
        )

    posts = await asyncio.to_thread(_filter_non_removed_posts, posts)
    if posts:
        await asyncio.to_thread(review_docs.store_posts, posts)

    started_workflow_ids: List[str] = []
    already_existing_workflow_ids: List[str] = []

    for post in posts:
        review_id = f"review:{context.account}:{post.id}"
        review_input = _build_review_input(post.id, context, settings)
        try:
            await temporal_client.start_workflow(
                ReviewWorkflow.run,
                review_input,
                id=review_id,
                task_queue=TASK_QUEUE,
                id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
            )
            started_workflow_ids.append(review_id)
        except WorkflowAlreadyStartedError:
            already_existing_workflow_ids.append(review_id)

    return {
        "found_count": len(posts),
        "started_workflow_ids": started_workflow_ids,
        "already_existing_workflow_ids": already_existing_workflow_ids,
        "cost_usd": actual_cost,
    }
