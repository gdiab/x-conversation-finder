"""
TopicWatch workflow - one per account+topic.

Per ADR-0002:
- Long-lived loop with durable timer
- Polls X search every few hours
- Tracks since_id
- Uses Continue-As-New after N iterations
- Spawns Review child workflows per new post
"""

from dataclasses import dataclass
from datetime import timedelta
from typing import Optional
import asyncio

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError, WorkflowAlreadyStartedError

# Patch id: pause until the next poll when daily X budget is exhausted
# instead of permanently failing the long-lived watch workflow.
PAUSE_ON_BUDGET_EXCEEDED_PATCH_ID = "pause-on-budget-exceeded-v1"

# Patch id: a transient search failure (network down, timeout, X 5xx/408/429;
# backend/search_errors.py) is recorded and the watch searches again at its
# next poll, instead of failing. A history recorded before this patch failed
# at its first transient error, so replay takes the old path.
CONTINUE_ON_TRANSIENT_SEARCH_ERROR_PATCH_ID = "continue-on-transient-search-error-v1"


def _is_budget_exceeded(error: Exception) -> bool:
    """True when an activity failed with non-retryable BudgetExceeded."""
    if not isinstance(error, ActivityError):
        return False
    cause = error.cause
    return isinstance(cause, ApplicationError) and cause.type == "BudgetExceeded"

with workflow.unsafe.imports_passed_through():
    from backend.activities import SearchRecentInput, SearchRecentOutput
    from backend.models import RelatedLink
    from backend.workflows.review import ReviewWorkflow, ReviewInput, ReviewConfig
    from temporalio.workflow import ParentClosePolicy
    from backend.config.confidence import CONFIDENCE_THRESHOLD
    from backend.search_errors import describe_search_error, is_transient_search_error


@dataclass(frozen=True)
class TopicWatchConfig:
    """Workflow config passed through input for determinism."""
    poll_interval_hours: int = 3
    activity_timeout_medium_sec: int = 30
    # No longer read by the watch: the search has its own retry policy
    # (search_* below). Kept so inputs recorded with it decode.
    activity_max_attempts: int = 3
    allow_sub_floor_poll: bool = False  # S-3: Allow poll_interval_hours < 1 (test-only)
    # The search's retry policy. It rides out a laptop waking up or a Wi-Fi
    # reconnect: retries wait 5, 10, 20, 40 and 60 s (2 min 15 s in all)
    # before the watch gives up on this poll. Inputs recorded before these
    # fields existed decode to these defaults, so a running watch gets the
    # policy at its next search; replay does not compare retry policies
    # (test_search_retry_policy.py). Each attempt is still bounded by
    # activity_timeout_medium_sec, and search_recent stops retrying a
    # permanent error, a rate limit, or after SEARCH_MAX_BILLED_ATTEMPTS
    # attempts that may have cost X reads.
    search_max_attempts: int = 6
    search_initial_retry_interval_sec: float = 5.0
    search_retry_backoff_coefficient: float = 2.0
    search_max_retry_interval_sec: float = 60.0

    def search_retry_policy(self) -> RetryPolicy:
        return RetryPolicy(
            initial_interval=timedelta(seconds=self.search_initial_retry_interval_sec),
            backoff_coefficient=self.search_retry_backoff_coefficient,
            maximum_interval=timedelta(seconds=self.search_max_retry_interval_sec),
            maximum_attempts=self.search_max_attempts,
        )


@dataclass
class TopicWatchInput:
    """Input for TopicWatch workflow."""
    
    account: str
    topic: str
    query: str
    product_brief: str
    max_results: int = 10
    confidence_threshold: float = CONFIDENCE_THRESHOLD  # dated in backend/config/confidence.py
    continue_as_new_after: int = 100
    since_id: Optional[str] = None
    iteration: int = 0
    seen_post_ids: Optional[list[str]] = None
    config: TopicWatchConfig = None
    review_config: ReviewConfig = None
    # issue #12: the Start Watch form's "Product name" and "Also called"
    # fields, passed to each Review for the written-draft name trigger. The
    # defaults are what a watch started before the fields existed decodes to;
    # its Reviews stay in assembled mode until it is restarted with a name.
    product_name: str = ""
    product_aliases: Optional[list[str]] = None
    # issue #12 (George's decision, 2026-11-25): the form's optional "Key
    # features" list, passed to each Review like the aliases. It is the only
    # source of feature terms. None for a watch started without the field.
    key_features: Optional[list[str]] = None
    # issue #41: the form's "Product URL", passed to each Review; code appends
    # it to drafts that name the product. None for a watch started before
    # the field existed: its Reviews' drafts get no link.
    product_url: Optional[str] = None
    # issue #65: the form's related links, passed to each Review; its reply
    # plan picks the one that fits the post. None for a watch without them.
    related_links: Optional[list[RelatedLink]] = None
    # Failed searches in a row (transient errors only; a successful search
    # resets it), the last one's error and its time (ISO 8601, UTC). Carried
    # through Continue-As-New so the review app's warning survives it.
    # Defaults for inputs recorded before the fields existed.
    consecutive_search_failures: int = 0
    last_search_error: Optional[str] = None
    last_search_error_at: Optional[str] = None
    # When the last search was refused by the daily X budget (ISO 8601,
    # UTC); cleared by a successful search. Not a failed search, but the
    # watch finds nothing until the budget resets, so the app shows it.
    budget_paused_at: Optional[str] = None
    # The budget's refusal message: a daily cap or the kill switch (which
    # stays on until cleared), so the app does not promise a reset
    budget_pause_reason: Optional[str] = None
    
    def __post_init__(self):
        """Default configs if not provided."""
        if self.config is None:
            object.__setattr__(self, 'config', TopicWatchConfig())
        if self.review_config is None:
            object.__setattr__(self, 'review_config', ReviewConfig())


@workflow.defn(name="TopicWatch")
class TopicWatchWorkflow:
    """
    TopicWatch workflow - polls X for a topic.
    
    Workflow ID: watch:{account}:{topic}
    
    Steps (each iteration):
    1. Search recent posts with since_id
    2. Filter already-seen post IDs
    3. Spawn Review child for each new post
    4. Sleep for poll_interval_hours
    Continue-As-New after N iterations. The search runs first, so a new watch
    returns results right away; because every iteration ends with its sleep,
    the run started by Continue-As-New can also search immediately without
    shortening the poll interval.
    """
    
    def __init__(self):
        self.stop_requested = False
        self.consecutive_search_failures = 0
        self.last_search_error: Optional[str] = None
        self.last_search_error_at: Optional[str] = None
        self.budget_paused_at: Optional[str] = None
        self.budget_pause_reason: Optional[str] = None
        self.iteration: Optional[int] = None
        self.poll_interval_hours: Optional[int] = None
    
    @workflow.run
    async def run(self, input: TopicWatchInput) -> str:
        """Run the topic watch loop.
        
        S-3: Enforces minimum 1-hour poll interval unless allow_sub_floor_poll=True.
        Direct workflow starts with sub-floor polls will be clamped with a warning.
        """
        workflow.logger.info(
            f"TopicWatch starting: account={input.account}, topic={input.topic}, "
            f"iteration={input.iteration}"
        )
        
        # S-3: Validate poll floor at workflow start
        poll_interval_hours = input.config.poll_interval_hours
        if poll_interval_hours < 1 and not input.config.allow_sub_floor_poll:
            workflow.logger.warning(
                f"Poll interval {poll_interval_hours}h is below 1h minimum "
                f"and allow_sub_floor_poll=False, clamping to 1h"
            )
            poll_interval_hours = 1
        
        seen_post_ids = input.seen_post_ids or []
        since_id = input.since_id
        self.poll_interval_hours = poll_interval_hours
        self.consecutive_search_failures = input.consecutive_search_failures
        self.last_search_error = input.last_search_error
        self.last_search_error_at = input.last_search_error_at
        self.budget_paused_at = input.budget_paused_at
        self.budget_pause_reason = input.budget_pause_reason
        
        for iteration in range(input.iteration, input.continue_as_new_after):
            self.iteration = iteration
            if self.stop_requested:
                workflow.logger.info("Stop requested, ending watch")
                return "stopped"

            workflow.logger.info(
                f"Iteration {iteration}: searching for '{input.query}' since_id={since_id}"
            )
            
            try:
                search_result = await workflow.execute_activity(
                    "search_recent",
                    SearchRecentInput(
                        query=input.query,
                        since_id=since_id,
                        max_results=input.max_results,
                        idempotency_key=f"{input.account}:{input.topic}:{iteration}",
                        poll_interval_hours=poll_interval_hours,  # Item 3: pass for adapter validation
                        # issue #23: the activity stores the posts and returns their ids
                        store_posts=True,
                    ),
                    # No schedule-to-close timeout: maximum attempts bound
                    # the retries, and a deadline would expire while the
                    # laptop sleeps between attempts and lose the poll
                    # that the retries are there to save.
                    start_to_close_timeout=timedelta(seconds=input.config.activity_timeout_medium_sec),
                    retry_policy=input.config.search_retry_policy(),
                    result_type=SearchRecentOutput,
                )
                # A search that returned ends a run of failed searches
                self.consecutive_search_failures = 0
                self.last_search_error = None
                self.last_search_error_at = None
                self.budget_paused_at = None
                self.budget_pause_reason = None
                
                # issue #23: a result recorded before the change carries the
                # posts themselves (and they were never stored): those
                # Reviews get the post in their input, as before. A new
                # result carries only ids. Chosen by the recorded result, so
                # replay starts the same children.
                found = [(p.id, p) for p in search_result.posts] or [
                    (post_id, None) for post_id in search_result.post_ids
                ]
                workflow.logger.info(
                    f"Search returned {len(found)} posts, "
                    f"cost=${search_result.cost_usd:.4f}"
                )
                
                new_posts = [
                    (post_id, post) for post_id, post in found
                    if post_id not in seen_post_ids
                ]
                
                workflow.logger.info(f"Found {len(new_posts)} new posts")
                
                for post_id, post in new_posts:
                    review_id = f"review:{input.account}:{post_id}"
                    
                    workflow.logger.info(f"Starting Review for post {post_id}")
                    
                    try:
                        # Start child without awaiting (non-blocking)
                        # Use ABANDON so reviews continue if watch stops
                        await workflow.start_child_workflow(
                            ReviewWorkflow.run,
                            ReviewInput(
                                post=post,
                                post_id=post_id,
                                topic=input.topic,
                                product_brief=input.product_brief,
                                account=input.account,
                                confidence_threshold=input.confidence_threshold,
                                config=input.review_config,
                                product_name=input.product_name,
                                product_aliases=input.product_aliases,
                                key_features=input.key_features,
                                product_url=input.product_url,
                                related_links=input.related_links,
                            ),
                            id=review_id,
                            parent_close_policy=ParentClosePolicy.ABANDON,
                        )
                        workflow.logger.info(f"Started Review {review_id}")
                    except WorkflowAlreadyStartedError:
                        # Review ids are per account and post, so another
                        # watch on this account may have started this
                        # post's Review already. That Review stands.
                        workflow.logger.info(f"Review {review_id} already exists, skipping")
                    
                    if post_id not in seen_post_ids:
                        seen_post_ids.append(post_id)
                
                if search_result.newest_id:
                    since_id = search_result.newest_id
                
                # Keep last 1000 IDs (deterministic truncation)
                if len(seen_post_ids) > 1000:
                    seen_post_ids = seen_post_ids[-1000:]
            
            except Exception as e:
                if _is_budget_exceeded(e) and workflow.patched(PAUSE_ON_BUDGET_EXCEEDED_PATCH_ID):
                    workflow.logger.warning(
                        f"Daily budget exceeded during search; pausing until next poll: {e.cause}"
                    )
                    self.budget_paused_at = workflow.now().isoformat()
                    self.budget_pause_reason = describe_search_error(e)
                elif is_transient_search_error(e) and workflow.patched(
                    CONTINUE_ON_TRANSIENT_SEARCH_ERROR_PATCH_ID
                ):
                    self.consecutive_search_failures += 1
                    self.last_search_error = describe_search_error(e)
                    self.last_search_error_at = workflow.now().isoformat()
                    workflow.logger.warning(
                        f"Search failed with a transient error "
                        f"({self.consecutive_search_failures} in a row); "
                        f"searching again at the next poll: {self.last_search_error}"
                    )
                else:
                    workflow.logger.error(f"Search failed: {e}")
                    # Re-raise to fail the workflow - don't continue silently
                    raise

            workflow.logger.info(f"Iteration {iteration}: sleeping {poll_interval_hours}h")

            try:
                await workflow.wait_condition(
                    lambda: self.stop_requested,
                    timeout=timedelta(hours=poll_interval_hours),
                )
            except asyncio.TimeoutError:
                pass

            if self.stop_requested:
                workflow.logger.info("Stop requested during sleep, ending watch")
                return "stopped"

        workflow.logger.info(
            f"Reached Continue-As-New threshold ({input.continue_as_new_after} iterations)"
        )
        
        workflow.continue_as_new(
            TopicWatchInput(
                account=input.account,
                topic=input.topic,
                query=input.query,
                product_brief=input.product_brief,
                max_results=input.max_results,
                confidence_threshold=input.confidence_threshold,
                continue_as_new_after=input.continue_as_new_after,
                since_id=since_id,
                iteration=0,
                seen_post_ids=seen_post_ids,
                config=input.config,
                review_config=input.review_config,
                product_name=input.product_name,
                product_aliases=input.product_aliases,
                key_features=input.key_features,
                product_url=input.product_url,
                related_links=input.related_links,
                consecutive_search_failures=self.consecutive_search_failures,
                last_search_error=self.last_search_error,
                last_search_error_at=self.last_search_error_at,
                budget_paused_at=self.budget_paused_at,
                budget_pause_reason=self.budget_pause_reason,
            )
        )
    
    @workflow.query
    def get_status(self) -> dict:
        """The watch's search health for the review app (GET /api/watches).
        A query adds nothing to the history, so it needs no patch."""
        return {
            "iteration": self.iteration,
            "poll_interval_hours": self.poll_interval_hours,
            "consecutive_search_failures": self.consecutive_search_failures,
            "last_search_error": self.last_search_error,
            "last_search_error_at": self.last_search_error_at,
            "budget_paused_at": self.budget_paused_at,
            "budget_pause_reason": self.budget_pause_reason,
            "stop_requested": self.stop_requested,
        }

    @workflow.signal
    def stop(self):
        """Stop the watch loop."""
        workflow.logger.info("Received stop signal")
        self.stop_requested = True
