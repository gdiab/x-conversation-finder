"""X API activities with injected client."""

import asyncio
from datetime import datetime, timezone
from dataclasses import dataclass, field
from typing import Optional, List, Union

import httpx
from temporalio import activity

from backend.models import Evidence, Post
from backend.models.evidence import THREAD_OFF, AuthorThread
from backend.models.summaries import AuthorThreadSummary, PostLookup
from backend.ports import SearchResult, XClientPort
from backend import review_docs
from backend.budget import (
    count_possibly_billed_x_attempts,
    reserve_x_budget,
    reconcile_x_reads,
    release_x_reservation,
    request_never_sent,
    BudgetExceeded,
)
from backend.config import get_settings
from backend.activities.store_activities import post_removal_recorded
from backend.search_errors import (
    SEARCH_MAX_BILLED_ATTEMPTS,
    SEARCH_RETRIES_STOPPED_TYPE,
    TRANSIENT_TRANSPORT_ERROR_TYPES,
    X_HTTP_STATUS_ERROR_TYPE,
    is_transient_x_status,
)
from backend.skipped_accounts import (
    X_QUERY_MAX_CHARS,
    drop_skipped_authors,
    get_skipped_accounts,
    query_with_skips,
)
from temporalio.exceptions import ApplicationError


# ApplicationError types for X responses that carried no post object
# (issues #8, #17): X bills per post returned, so these attempts are released.
X_UNBILLED_ERROR_TYPES = (
    "RateLimitError",  # 429 from search or lookup
    "LookupReturnedNoPost",  # a lookup 200 with neither the post nor a post-gone error
)


def x_billed_nothing(exc: BaseException) -> bool:
    """True when X returned nothing billable for the request (issue #8): X
    refused it with a 4xx status, answered without any post object (issue
    #17), or the connection was never established.

    X bills per post returned, and a refused request returns none, so the
    attempt's reservation is released. The HTTP adapter's base URL is fixed to
    the X API, so a 4xx comes from X itself, not from a gateway. The HTTP adapter raises
    httpx.HTTPStatusError, or an ApplicationError: RateLimitError for 429,
    LookupReturnedNoPost for a lookup 200 without data, MalformedLookupResponse
    for post data it cannot convert (X returned and billed the post, so it
    stays counted).
    408, 5xx, read timeouts and other errors return False: the request may
    have been served, so the reservation stays counted.
    """
    if request_never_sent(exc):
        return True
    if isinstance(exc, ApplicationError):
        return exc.type in X_UNBILLED_ERROR_TYPES
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        return 400 <= status < 500 and status != 408
    return False


def retry_search_attempt(exc: BaseException) -> bool:
    """True when a failed X search request is worth another attempt within
    the same poll: a transient class of backend/search_errors.py (a network
    or connection error, X 5xx or 408). A rate limit (429) is transient for
    the watch but not retried here: X's rate windows are 15 minutes, longer
    than the search's retries, and the next poll is hours away. Everything
    else (X 400, 401, 403, 404, a misconfigured request, anything not
    classified) cannot be fixed by retrying, so the attempt fails at once."""
    if isinstance(exc, httpx.TransportError):
        return type(exc).__name__ in TRANSIENT_TRANSPORT_ERROR_TYPES
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        return status != 429 and is_transient_x_status(status)
    return False


def _not_retried(error: BaseException, cause: BaseException, note: str = "") -> BaseException:
    """`error` as a non-retryable ApplicationError with the type the SDK
    would have reported for it (its class name, or its own type), so the
    watch classifies it exactly as it would the retryable error. `cause`
    (the exception caught) becomes its cause."""
    if isinstance(error, ApplicationError) and error.non_retryable and not note:
        return error
    if isinstance(error, ApplicationError):
        stopped = ApplicationError(
            error.message + note, *error.details, type=error.type, non_retryable=True
        )
    else:
        stopped = ApplicationError(str(error) + note, type=type(error).__name__, non_retryable=True)
    stopped.__cause__ = cause
    return stopped


@dataclass
class SearchRecentInput:
    """Input for search_recent activity."""
    
    query: str
    since_id: Optional[str] = None
    max_results: int = 10
    idempotency_key: str = ""
    poll_interval_hours: Optional[int] = None  # For adapter validation (item 3)
    # Issue #23: store the posts found (backend/review_docs.py) and return
    # only their ids, so no post content enters the TopicWatch history.
    # False in inputs recorded before the field existed.
    store_posts: bool = False


@dataclass
class SearchRecentOutput:
    """Output from search_recent activity."""
    
    posts: List[Post]
    newest_id: Optional[str]
    cost_usd: float
    # Issue #23: with store_posts, the ids of the posts found (stored, in
    # order) and `posts` is empty. Empty in results recorded before.
    post_ids: List[str] = field(default_factory=list)


@dataclass
class LookupPostInput:
    """Input for lookup_post activity."""
    
    post_id: str
    idempotency_key: str
    # Issue #23: return a PostLookup (id and conversation only), not the post
    summary_only: bool = False
    # confirm_posted: the watch's X handle. The PostLookup then reports
    # whether the post's author is that account (by_author_account), so the
    # author's handle never enters the workflow's history.
    author_account: str = ""


@dataclass
class CheckFollowupInput:
    """Input for check_followup activity."""
    
    reply_post_id: str
    idempotency_key: str
    # Issue #23: write the replies to this workflow's card and return their
    # count, so their text and authors never enter the Review's history
    store_on_card: bool = False


def _store_author_thread(workflow_id: str, post_id: str, thread: AuthorThread, what: str) -> None:
    """Store the thread on the Review's evidence. save_doc_in drops, in this
    write transaction, a thread post whose removal was recorded while the
    thread was read (delete_post_text takes the same lock, and drops it
    from threads already stored), and marks its side incomplete."""
    from sqlalchemy import text as sql_text
    from backend.database import get_db

    with review_docs.text_safe_db_errors():
        db = get_db()
        try:
            db.execute(sql_text("BEGIN IMMEDIATE"))
            evidence = review_docs.load_doc_in(db, workflow_id, post_id, review_docs.EVIDENCE_SLOT, Evidence)
            evidence.author_thread = thread
            review_docs.save_doc_in(db, workflow_id, post_id, review_docs.EVIDENCE_SLOT, evidence)
            db.commit()
        finally:
            db.close()


def _normalize_handle(handle: str) -> str:
    return (handle or "").strip().lstrip("@").lower()


def _is_by_account(post: Post, account: str) -> Optional[bool]:
    """Whether post's author is the X account `account` (None: not known)."""
    account = _normalize_handle(account)
    author = _normalize_handle(post.author.username if post.author else "")
    if not account or not author:
        return None
    return author == account


@dataclass
class FetchAuthorThreadInput:
    """Input for fetch_author_thread (a Review started with only a post id)."""

    post_id: str
    idempotency_key: str


@dataclass
class NotifyInput:
    """Input for notify activity (B8)."""
    
    message: str
    idempotency_key: str


class XActivities:
    """X API activities with injected client."""
    
    def __init__(self, x_client: XClientPort):
        self._x_client = x_client
    
    @activity.defn(name="search_recent")
    async def search_recent(self, input: SearchRecentInput) -> SearchRecentOutput:
        """
        Search recent posts on X.
        
        Idempotent: same query + since_id returns cached results within 24h UTC.
        Cost tracking: updates the daily spend ledger. Each attempt reserves and
        reconciles on its own (issue #8); an attempt X answered with an error
        status is released. Reads are reconciled to the client's billable
        count, which includes posts the adapter dropped (issue #17).
        Budget enforcement: checks daily cap before calling.
        Poll interval validation: HTTP adapter rejects sub-1h and negative intervals (item 3).
        Retries: the watch's retry policy waits minutes between attempts, to
        ride out a network that is coming back. Only transient X request
        errors are retried (retry_search_attempt), and at most
        SEARCH_MAX_BILLED_ATTEMPTS attempts that may have cost X reads.
        """
        activity.logger.info(
            f"Searching X for '{input.query}' since_id={input.since_id} "
            f"(key: {input.idempotency_key})"
        )
        
        # Item 3: Validate poll interval with HTTP adapter
        # Negative intervals are rejected regardless of adapter
        if input.poll_interval_hours is not None:
            if input.poll_interval_hours < 0:
                raise ApplicationError(
                    f"Poll interval cannot be negative: {input.poll_interval_hours}h",
                    non_retryable=True,
                    type="InvalidPollInterval"
                )
            
            # HTTP adapter rejects sub-1h (only fake adapter allows it for testing)
            from backend.adapters.http_x_client import HttpXClient
            if isinstance(self._x_client, HttpXClient) and input.poll_interval_hours < 1:
                raise ApplicationError(
                    f"HTTP X adapter requires poll interval >= 1h, got {input.poll_interval_hours}h",
                    non_retryable=True,
                    type="InvalidPollInterval"
                )
        
        info = activity.info()
        settings = get_settings()

        # Issue #48: the founder's skipped accounts, read at each search, so
        # an edit applies at the watch's next search. X leaves out their
        # posts for each `-from:` operator that fits in the query; the
        # filter below drops the rest.
        skipped = await asyncio.to_thread(get_skipped_accounts)
        query, left_out = query_with_skips(input.query, skipped)
        if left_out:
            activity.logger.warning(
                f"Skipped accounts left out of the X query ({X_QUERY_MAX_CHARS}-character "
                f"limit); their posts are dropped after the search: {', '.join(left_out)}"
            )

        # Reserve budget atomically (NB3: reserve-then-commit)
        # This raises BudgetExceeded if cap would be exceeded
        # Issue #8: reserve what the request can be billed for, which the HTTP
        # adapter clamps to X's 10-100 range, not the raw max_results.
        reserved_reads = self._x_client.billable_max_results(input.max_results)
        if info.attempt > 1:
            # Earlier attempts that timed out or whose worker stopped could
            # not apply the limit themselves (see _billed_attempts_used_up)
            # Same rule as _billed_attempts_used_up: if the ledger cannot be
            # read, stop rather than risk paying again
            try:
                billed = await asyncio.to_thread(
                    count_possibly_billed_x_attempts,
                    info.workflow_id, info.workflow_run_id, info.activity_id,
                )
            except Exception as count_error:
                activity.logger.error(f"Could not count this search's billed attempts: {count_error!r}")
                raise ApplicationError(
                    "Not searching again in this poll: could not count earlier attempts "
                    f"that may have cost X reads ({count_error!r})",
                    type=SEARCH_RETRIES_STOPPED_TYPE,
                    non_retryable=True,
                ) from count_error
            if billed >= SEARCH_MAX_BILLED_ATTEMPTS:
                raise ApplicationError(
                    f"Not searching again in this poll: {billed} earlier attempts "
                    f"may have cost X reads (the limit is {SEARCH_MAX_BILLED_ATTEMPTS})",
                    type=SEARCH_RETRIES_STOPPED_TYPE,
                    non_retryable=True,
                )
        try:
            reserved_cost, reservation_date = await asyncio.to_thread(
                reserve_x_budget,
                reads_needed=reserved_reads,
                cost_per_read=settings.x_post_read_cost,
                workflow_id=info.workflow_id,
                workflow_run_id=info.workflow_run_id,
                activity_id=info.activity_id,
                attempt=info.attempt,
            )
        except BudgetExceeded as e:
            activity.logger.error(f"Budget exceeded: {e}")
            raise
        
        try:
            result = await self._x_client.search_recent(
                query=query,
                since_id=input.since_id,
                max_results=input.max_results,
            )
        except Exception as e:
            released = x_billed_nothing(e)
            if released:
                # A failed release must not replace the X error: the error's
                # class decides whether the search is retried and whether the
                # watch fails. The reservation then stays held, so this
                # attempt counts as one that may have cost reads.
                try:
                    await asyncio.to_thread(
                        release_x_reservation,
                        reserved_reads=reserved_reads,
                        reservation_date=reservation_date,
                        workflow_id=info.workflow_id,
                        workflow_run_id=info.workflow_run_id,
                        activity_id=info.activity_id,
                        cost_per_read=settings.x_post_read_cost,
                        attempt=info.attempt,
                    )
                except Exception as release_error:
                    activity.logger.error(f"Could not release the X reservation: {release_error!r}")
                    released = False
            error: BaseException = e
            if isinstance(e, httpx.HTTPStatusError):
                # The SDK would report this only by class name; the watch
                # needs the status to tell an X outage (5xx, keep polling)
                # from a refused request (401, fail the watch)
                error = ApplicationError(
                    str(e),
                    e.response.status_code,
                    type=X_HTTP_STATUS_ERROR_TYPE,
                    non_retryable=False,
                )
            if not retry_search_attempt(e):
                raise _not_retried(error, e)
            # A request that never reached X holds no reads, so it never
            # uses up the limit
            if not released and await self._billed_attempts_used_up(info):
                raise _not_retried(error, e, self._billed_note())
            if error is e:
                raise
            raise error from e

        try:
            return await self._finish_search(input, info, settings, result, skipped, reserved_reads, reservation_date)
        except Exception as e:
            # X answered and billed this attempt (it may have failed while
            # storing the posts): another attempt searches and pays again
            if await self._billed_attempts_used_up(info):
                raise _not_retried(e, e, self._billed_note())
            raise

    @staticmethod
    def _billed_note() -> str:
        return (
            f" (not retried: {SEARCH_MAX_BILLED_ATTEMPTS} attempts of this search "
            f"may have cost X reads)"
        )

    @staticmethod
    async def _billed_attempts_used_up(info) -> bool:
        """True when this search's attempts that may have cost X reads,
        this one included, reached SEARCH_MAX_BILLED_ATTEMPTS. If the ledger
        cannot be read, True: stop rather than risk paying again."""
        try:
            billed = await asyncio.to_thread(
                count_possibly_billed_x_attempts,
                info.workflow_id, info.workflow_run_id, info.activity_id,
            )
        except Exception as count_error:
            activity.logger.error(f"Could not count this search's billed attempts: {count_error!r}")
            return True
        return billed >= SEARCH_MAX_BILLED_ATTEMPTS

    async def _finish_search(
        self, input, info, settings, result, skipped, reserved_reads, reservation_date
    ) -> "SearchRecentOutput":
        """The part of search_recent after X answered: settle the
        reservation to what X returned and store the posts."""
        # Issue #48: X billed these posts too (they stay in billable_reads);
        # newest_id still advances past them, so the next search does not
        # return them again
        posts = drop_skipped_authors(result.posts, skipped)
        if len(posts) != len(result.posts):
            activity.logger.info(
                f"Dropped {len(result.posts) - len(posts)} posts written by skipped accounts"
            )
        # R5-B1: Reconcile budget to actual usage (two-way, idempotent).
        # Issue #17: X billed every post it returned, also the ones the
        # adapter dropped, so reconcile to the billable count, not len(posts).
        actual_reads = result.billable_reads
        actual_cost = await asyncio.to_thread(
            reconcile_x_reads,
            reserved_reads=reserved_reads,
            actual_reads=actual_reads,
            reservation_date=reservation_date,
            workflow_id=info.workflow_id,
            workflow_run_id=info.workflow_run_id,
            activity_id=info.activity_id,
            cost_per_read=settings.x_post_read_cost,
            attempt=info.attempt,
        )
        
        if actual_reads != reserved_reads:
            activity.logger.info(
                f"Reserved {reserved_reads} reads, X returned {actual_reads} posts "
                f"({len(posts)} usable), reconciled to ${actual_cost:.4f}"
            )
        
        activity.logger.info(f"Found {len(posts)} posts, cost ${actual_cost:.4f}")
        
        if input.store_posts:
            from backend.review_docs import store_posts

            post_ids = await asyncio.to_thread(store_posts, posts)
            return SearchRecentOutput(
                posts=[],
                newest_id=result.newest_id,
                cost_usd=actual_cost,
                post_ids=post_ids,
            )
        return SearchRecentOutput(
            posts=posts,
            newest_id=result.newest_id,
            cost_usd=actual_cost,
        )
    
    @activity.defn(name="lookup_post")
    async def lookup_post(self, input: LookupPostInput) -> Optional[Union[Post, PostLookup]]:
        """
        Lookup a single post by ID.
        
        Idempotent: same post_id is cached.
        Returns None if the post is gone (X's error names it as not found or
        not visible; issue #9).
        Budget: 1 post read per attempt that returns the post or post data the
        adapter cannot convert (it raises; X billed it). None is reconciled to
        0 reads: X returned no post object (issue #17). An attempt X refused
        with a 4xx status, or answered without any post, is released (issue #8).
        A post whose removal is already recorded (by another account's Review
        of it, or the eval re-fetch) is gone: None, without an X read or a
        budget reservation (issue #22).
        """
        activity.logger.info(f"Looking up post {input.post_id} (key: {input.idempotency_key})")
        
        if await asyncio.to_thread(post_removal_recorded, input.post_id):
            activity.logger.info(f"Post {input.post_id}: removal already recorded; not asking X")
            return None
        
        info = activity.info()
        settings = get_settings()
        
        # Reserve budget atomically (NB3: raise if over budget, never return None)
        try:
            cost_usd, reservation_date = await asyncio.to_thread(
                reserve_x_budget,
                reads_needed=1,
                cost_per_read=settings.x_post_read_cost,
                workflow_id=info.workflow_id,
                workflow_run_id=info.workflow_run_id,
                activity_id=info.activity_id,
                attempt=info.attempt,
            )
        except BudgetExceeded as e:
            activity.logger.error(f"Budget exceeded: {e}")
            raise
        
        try:
            post = await self._x_client.lookup_post(input.post_id)
        except Exception as e:
            if x_billed_nothing(e):
                await asyncio.to_thread(
                    release_x_reservation,
                    reserved_reads=1,
                    reservation_date=reservation_date,
                    workflow_id=info.workflow_id,
                    workflow_run_id=info.workflow_run_id,
                    activity_id=info.activity_id,
                    cost_per_read=settings.x_post_read_cost,
                    attempt=info.attempt,
                )
            raise
        
        # Issue #8: close the reservation. Issue #17: the port returns None only
        # when X answered that the post is gone, without a post object, which
        # X does not bill; post data the adapter could not convert raises
        # instead (above) and stays counted.
        actual_reads = 1 if post is not None else 0
        cost_usd = await asyncio.to_thread(
            reconcile_x_reads,
            reserved_reads=1,
            actual_reads=actual_reads,
            reservation_date=reservation_date,
            workflow_id=info.workflow_id,
            workflow_run_id=info.workflow_run_id,
            activity_id=info.activity_id,
            cost_per_read=settings.x_post_read_cost,
            attempt=info.attempt,
        )
        if post:
            activity.logger.info(f"Found post {input.post_id}, cost ${cost_usd:.4f}")
        else:
            activity.logger.info(f"Post {input.post_id} not found (deleted or 404), cost ${cost_usd:.4f}")
        
        if input.summary_only:
            if post is None:
                return None
            return PostLookup(
                post_id=post.id,
                conversation_id=post.conversation_id,
                replied_to_id=post.replied_to_id or "",
                by_author_account=_is_by_account(post, input.author_account),
            )
        return post
    
    @activity.defn(name="check_followup")
    async def check_followup(self, input: CheckFollowupInput) -> Union[List[Post], int]:
        """
        Check for replies to a posted reply.
        
        Per S-2: Reserves budget for X API reads.
        Searches in_reply_to_tweet_id:<reply_post_id>, the direct replies to
        the founder's reply, and keeps only posts whose replied_to parent is
        that reply. (main searched conversation_id:<reply_post_id>, which on
        X finds nothing: a thread's posts carry the root's conversation_id,
        and the founder's reply is never a root.) One page of 10, as on
        main: more direct replies than that are not listed.
        Returns list of reply posts (or their count, with store_on_card).
        """
        activity.logger.info(
            f"Checking followup for reply {input.reply_post_id} (key: {input.idempotency_key})"
        )
        
        info = activity.info()
        settings = get_settings()
        max_results = self._x_client.billable_max_results(10)
        query = f"in_reply_to_tweet_id:{input.reply_post_id}"
        
        # Reserve budget atomically (S-2: check_followup must reserve)
        try:
            reserved_cost, reservation_date = await asyncio.to_thread(
                reserve_x_budget,
                reads_needed=max_results,
                cost_per_read=settings.x_post_read_cost,
                workflow_id=info.workflow_id,
                workflow_run_id=info.workflow_run_id,
                activity_id=info.activity_id,
                attempt=info.attempt,
            )
        except BudgetExceeded as e:
            activity.logger.error(f"Budget exceeded: {e}")
            raise
        
        try:
            result = await self._x_client.search_recent(query=query, max_results=max_results)
        except Exception as e:
            if x_billed_nothing(e):
                await asyncio.to_thread(
                    release_x_reservation,
                    reserved_reads=max_results,
                    reservation_date=reservation_date,
                    workflow_id=info.workflow_id,
                    workflow_run_id=info.workflow_run_id,
                    activity_id=info.activity_id,
                    cost_per_read=settings.x_post_read_cost,
                    attempt=info.attempt,
                )
            raise
        
        # The operator already matches direct replies; the parent check keeps
        # anything else off the card (other people's posts in the thread)
        posts = [p for p in result.posts if p.replied_to_id == input.reply_post_id]
        # R5-B1: Reconcile budget to actual usage (two-way, idempotent);
        # issue #17: to every post X returned, dropped ones included
        actual_reads = result.billable_reads
        actual_cost = await asyncio.to_thread(
            reconcile_x_reads,
            reserved_reads=max_results,
            actual_reads=actual_reads,
            reservation_date=reservation_date,
            workflow_id=info.workflow_id,
            workflow_run_id=info.workflow_run_id,
            activity_id=info.activity_id,
            cost_per_read=settings.x_post_read_cost,
            attempt=info.attempt,
        )
        
        if actual_reads != max_results:
            activity.logger.info(f"check_followup: reconciled to ${actual_cost:.4f} ({actual_reads} reads)")
        
        activity.logger.info(
            f"Found {len(posts)} replies in conversation (cost ${actual_cost:.4f})"
        )
        
        if input.store_on_card:
            from backend.activities.store_activities import (
                UpdateCardInput,
                _update_card_sync,
                followup_reply_fields,
            )

            await asyncio.to_thread(
                _update_card_sync,
                UpdateCardInput(
                    workflow_id=info.workflow_id,
                    idempotency_key=input.idempotency_key,
                    followup_replies=[followup_reply_fields(p) for p in posts],
                    # a late attempt cannot replace its retry's replies
                    writer_slot="followup",
                ),
            )
            return len(posts)
        return posts
    
    @activity.defn(name="fetch_author_thread")
    @review_docs.text_free_activity(lambda input: True)
    async def fetch_author_thread(self, input: FetchAuthorThreadInput) -> AuthorThreadSummary:
        """Read the author's own thread around the post and store it on the
        Review's evidence (backend/author_thread.py says what is read).

        Budget: each X call of an attempt reserves its own reads (keyed by
        call index) and settles them like lookup_post and search_recent: a
        lookup counts 1 read when it returns the post, a search the posts X
        returned; a request X refused, or that found the post gone, is
        released. A post whose removal is recorded is gone without a read.

        The Review drafts with or without the thread. An X error or a budget
        refusal stops only the side it happens on (backend/author_thread.py):
        that side keeps what it read and is marked incomplete, the other side
        is still read, and the activity succeeds without a retry, so no read
        is paid twice. A thread with nothing read is stored as
        THREAD_NOT_READ with the error's type. Only PostRemoved (the target
        post's own removal) fails it; a database error fails the attempt and
        Temporal retries it (reading again, as every activity does).
        """
        from backend.author_thread import ThreadReadError, read_author_thread

        info = activity.info()
        settings = get_settings()
        workflow_id = info.workflow_id
        what = "not reading its thread"
        post = await asyncio.to_thread(review_docs.load_post, input.post_id, what)
        if not settings.author_thread_enabled:
            thread = AuthorThread(status=THREAD_OFF)
        else:
            call_indexes = iter(range(1, 1000))
            billed = [0]

            async def lookup(post_id: str) -> Optional[Post]:
                if await asyncio.to_thread(post_removal_recorded, post_id):
                    return None
                found = await self._metered_x_call(
                    info, settings, next(call_indexes), 1,
                    lambda: self._x_client.lookup_post(post_id),
                    lambda result: 1 if result is not None else 0,
                )
                billed[0] += 1 if found is not None else 0
                return found

            async def search(query: str, since_id: Optional[str], max_results: int) -> SearchResult:
                result = await self._metered_x_call(
                    info, settings, next(call_indexes), self._x_client.billable_max_results(max_results),
                    lambda: self._x_client.search_recent(query=query, since_id=since_id, max_results=max_results),
                    lambda result: result.billable_reads,
                )
                billed[0] += result.billable_reads
                # A returned post whose removal is recorded is dropped when the
                # thread is stored (_store_author_thread), which marks its side
                return result

            thread = await read_author_thread(
                post,
                lookup,
                search,
                max_earlier=settings.author_thread_max_earlier,
                max_later=settings.author_thread_max_later,
                max_chars=settings.author_thread_max_chars,
                now=datetime.now(timezone.utc),
                # Only a failed or refused X request stops a side; anything
                # else (PostRemoved, a database error) fails the attempt
                fatal=lambda e: not isinstance(e, ThreadReadError),
            )
            thread.x_reads = billed[0]
            if thread.read_errors:
                activity.logger.warning(f"Author thread of post {post.id} read in part: {thread.read_errors}")

        await asyncio.to_thread(_store_author_thread, workflow_id, post.id, thread, what)
        activity.logger.info(
            f"Author thread of post {post.id}: {thread.status}, {len(thread.earlier)} earlier, "
            f"{len(thread.later)} later, {thread.x_reads} X reads"
        )
        return AuthorThreadSummary(
            status=thread.status,
            earlier_count=len(thread.earlier),
            later_count=len(thread.later),
            x_reads=thread.x_reads,
        )

    async def _metered_x_call(self, info, settings, call_index, reserved_reads, call, billable):
        """One paid X request of fetch_author_thread: reserve, call, settle.

        The same rules as search_recent and lookup_post (issues #8, #17),
        keyed by call_index so each request of the attempt has its own
        reservation. A budget refusal or a failed X request is raised as
        ThreadReadError (it stops only its side of the thread); a database
        error while reserving, releasing or settling is raised as it is, and
        fails the attempt."""
        from backend.author_thread import ThreadReadError

        keys = dict(
            workflow_id=info.workflow_id,
            workflow_run_id=info.workflow_run_id,
            activity_id=info.activity_id,
            cost_per_read=settings.x_post_read_cost,
            attempt=info.attempt,
            call_index=call_index,
        )
        try:
            _, reservation_date = await asyncio.to_thread(
                reserve_x_budget, reads_needed=reserved_reads, **keys
            )
        except BudgetExceeded as e:
            raise ThreadReadError(e) from e
        try:
            result = await call()
        except Exception as e:
            if x_billed_nothing(e):
                await asyncio.to_thread(
                    release_x_reservation,
                    reserved_reads=reserved_reads,
                    reservation_date=reservation_date,
                    **keys,
                )
            raise ThreadReadError(e) from e
        await asyncio.to_thread(
            reconcile_x_reads,
            reserved_reads=reserved_reads,
            actual_reads=billable(result),
            reservation_date=reservation_date,
            **keys,
        )
        return result

    @activity.defn(name="notify")
    async def notify(self, input: NotifyInput) -> None:
        """
        Notify activity for alerting about events (B8).
        
        Currently logs the message. In production this could send to:
        - Slack/email
        - Push notification service
        - Monitoring system
        """
        activity.logger.info(f"NOTIFY: {input.message} (key: {input.idempotency_key})")
        
        # Future: Add actual notification mechanism here
        # e.g., slack webhook, email, etc.
