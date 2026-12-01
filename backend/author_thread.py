"""The author's own thread around a post.

A post found by search can be one part of a thread its author wrote: it
replies to the author's earlier post, or the author continued it in later
posts. A reply written from that one post alone can miss what the author is
saying. The fetch_author_thread activity (backend/activities/x_activities.py)
reads the thread once, after research and before the plan, and stores it on
the Review's evidence (Evidence.author_thread); the plan and the written
drafts get it as context, and the card shows it.

What is read, and when (every read is a paid X read, ADR-0005):

- Earlier posts: only when the post replies to its own author
  (in_reply_to_user_id is the author's id, and referenced_tweets names the
  parent). The chain of self-replies is walked up with one post lookup per
  post (GET /2/tweets/:id, 1 read each), at most `max_earlier` posts. The walk
  stops at the first post that does not reply to the author (the thread's
  first post), at a post that is gone, or at the cap.
- Later posts: only when the post has replies (public_metrics.reply_count >
  0 when it was found). The chain is walked down from the post, one recent
  search per step, `in_reply_to_tweet_id:<current> from:<author id>`: the
  author's own direct replies to the current post, of which the oldest is
  the next post of the thread. At most `max_later` posts. The walk stops
  when the author has no reply to the current post (X bills only posts it
  returns, so that last search costs nothing), when the post found has no
  replies itself (no search is needed), or at the cap. Walking down, not one
  search of the conversation, keeps the posts right after the matched post:
  recent search returns the newest posts first, so one page of a long
  thread holds its end. No since_id: X refuses a since_id older than its
  7-day window.
- Neither: no X call; status THREAD_NOT_IN_THREAD.

Each side is read on its own: an X error or a budget refusal on one side
stops that side where it is (it keeps the posts already read, is marked
incomplete and records the error type) and the other side is still read.
The activity does not retry for it, so no read is paid twice. A side with
nothing kept because of an error, and no other side read, makes the thread
THREAD_NOT_READ.

A post whose removal is recorded (another Review of it found it gone) is
treated as gone without an X read, and its text is never stored.

The thread is kept within `max_chars` characters of post text, the posts
nearest the matched post first; a side cut short is marked incomplete.
"""

from datetime import datetime, timedelta
from typing import Awaitable, Callable, List, Optional

from backend.models import AuthorThread, Post, ThreadPost
from backend.models.evidence import THREAD_NOT_IN_THREAD, THREAD_NOT_READ, THREAD_READ
from backend.ports import SearchResult

# Dated: a change to what is read or kept gets a new date, so stored
# threads say which rule read them
AUTHOR_THREAD_RULE_VERSION = "2026-11-30"

# The two delimiters around the thread in model prompts
# (backend/adapters/plain_reply_agent.py)
THREAD_START = "<<<THREAD"
THREAD_END = "THREAD>>>"

# X's recent search covers the last 7 days: follow-ups older than that are
# not found
RECENT_SEARCH_WINDOW = timedelta(days=7)

Lookup = Callable[[str], Awaitable[Optional[Post]]]
Search = Callable[[str, Optional[str], int], Awaitable[SearchResult]]


def replies_to_own_author(post: Post) -> bool:
    """Whether the post replies to a post by its own author."""
    author_id = post.author.id if post.author else ""
    return bool(author_id and post.replied_to_id and post.in_reply_to_user_id == author_id)


def may_have_followups(post: Post) -> bool:
    """Whether the author may have continued the thread after this post:
    only a post with replies can have any."""
    return isinstance(post.reply_count, int) and post.reply_count > 0


# One step of the walk down: the author's own direct replies to a post. X's
# from: takes the numeric user id (as the handle, documented for from: and
# to:), which, unlike the handle, cannot change between the search and the
# read. The reply is the author's own, so to: is implied by from: and the
# reply's parent and is not added.
def followup_query(parent_id: str, author_id: str) -> str:
    return f"in_reply_to_tweet_id:{parent_id} from:{author_id}"


# X's smallest page; a step usually returns one post, and X bills only the
# posts it returns
FOLLOWUP_PAGE = 10

# The HTTP X client's per-request timeout (backend/adapters/http_x_client.py)
X_REQUEST_TIMEOUT_SEC = 30


def thread_step_timeout_sec(max_earlier: int, max_later: int) -> int:
    """fetch_author_thread's start-to-close timeout: its X calls run one
    after another (max_earlier lookups, max_later searches plus the one that
    finds the end), each bounded by the client's request timeout, plus a
    margin for the budget and storage writes."""
    calls = max_earlier + max_later + 1
    return calls * X_REQUEST_TIMEOUT_SEC + 30


DEFAULT_AUTHOR_THREAD_TIMEOUT_SEC = thread_step_timeout_sec(5, 5)

# A thread post whose text would leave less than this much of the budget is
# not cut to fit: it and the posts past it on its side are left out
MIN_CUT_POST_CHARS = 280


def _id_order(post_id: str) -> tuple:
    """X ids grow with time; sort numerically when they are numbers."""
    return (0, int(post_id), "") if post_id.isdigit() else (1, 0, post_id)


def _older_than_window(post: Post, now: Optional[datetime]) -> bool:
    """Whether some of the time after the post is outside recent search.
    Unknown (no clock, an unreadable date) counts as inside: a post found
    by recent search is at most 7 days old."""
    if now is None:
        return False
    try:
        created = datetime.fromisoformat(post.created_at.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return False
    if created.tzinfo is None:
        return False
    return now - created > RECENT_SEARCH_WINDOW


def _thread_post(post: Post) -> ThreadPost:
    return ThreadPost(id=post.id, text=post.text, created_at=post.created_at, url=post.url)


class ThreadReadError(Exception):
    """An X request of the thread read failed, or the X budget refused it.
    The activity raises it from its metered calls, so that only these stop
    a side (fatal=not ThreadReadError): a database error there fails the
    attempt instead, and Temporal retries it. `type` names the cause (a
    code-written type name, never X's message)."""

    def __init__(self, cause: BaseException):
        super().__init__(type(cause).__name__)
        self.type = getattr(cause, "type", None) or type(cause).__name__


def _error_type(error: BaseException) -> str:
    """A code-written name for a side's error (never X's message)."""
    return getattr(error, "type", None) or type(error).__name__


def fit_to_budget(thread: AuthorThread, max_chars: int) -> AuthorThread:
    """Keep at most `max_chars` characters of thread post text, the posts
    nearest the matched post first (alternating sides, the earlier side
    first). The post that crosses the budget is cut, with an ellipsis, when
    at least MIN_CUT_POST_CHARS of the budget remain; it and the posts past
    it on its side are otherwise left out. A side cut short is marked
    incomplete, and so the card and the prompts name it."""
    earlier = list(reversed(thread.earlier))  # nearest first
    later = list(thread.later)
    kept = {"earlier": [], "later": []}
    open_sides = {"earlier": earlier, "later": later}
    left = max(max_chars, 0)
    step = 0
    while open_sides:
        for side in ("earlier", "later"):
            queue = open_sides.get(side)
            if queue is None:
                continue
            if step >= len(queue):
                del open_sides[side]
                continue
            post = queue[step]
            if len(post.text) <= left:
                kept[side].append(post)
                left -= len(post.text)
                continue
            if left >= MIN_CUT_POST_CHARS:
                cut = post.text[: left - 1].rstrip() + "…"
                kept[side].append(ThreadPost(id=post.id, text=cut, created_at=post.created_at, url=post.url))
                left = 0
            if side == "earlier":
                thread.earlier_complete = False
            else:
                thread.later_complete = False
            del open_sides[side]
        step += 1
    thread.earlier = list(reversed(kept["earlier"]))
    thread.later = kept["later"]
    return thread


async def read_author_thread(
    post: Post,
    lookup: Lookup,
    search: Search,
    max_earlier: int,
    max_later: int,
    max_chars: int,
    now: Optional[datetime] = None,
    fatal: Callable[[BaseException], bool] = lambda e: False,
) -> AuthorThread:
    """Read the author's thread around `post` (see the module docstring).

    `lookup` returns the post, or None when it is gone (or its removal is
    recorded); `search` runs one recent search. Both are the activity's
    metered calls: they reserve and settle each read in the X budget, raise
    when the budget refuses, and count the reads (the caller sets x_reads).
    An error for which `fatal` is true (the target post's own removal) is
    raised; any other error stops only its side.
    """
    want_earlier = replies_to_own_author(post)
    want_later = may_have_followups(post)
    if not (want_earlier or want_later):
        return AuthorThread(status=THREAD_NOT_IN_THREAD, rule_version=AUTHOR_THREAD_RULE_VERSION)

    author_id = post.author.id
    thread = AuthorThread(status=THREAD_READ, rule_version=AUTHOR_THREAD_RULE_VERSION)
    failed_sides = []

    if want_earlier:
        # With max_earlier 0 the post is still in a thread: the walk reads
        # nothing and marks the earlier side incomplete
        earlier: List[ThreadPost] = []
        seen = {post.id}
        current = post
        try:
            while replies_to_own_author(current):
                if len(earlier) >= max_earlier:
                    thread.earlier_complete = False  # the chain goes on past the cap
                    break
                parent_id = current.replied_to_id
                if parent_id in seen:
                    break  # a malformed cycle; never loop
                parent = await lookup(parent_id)
                if parent is None or parent.author is None or parent.author.id != author_id:
                    # Gone, or (against X's in_reply_to_user_id) not the author's
                    thread.earlier_complete = False
                    break
                seen.add(parent.id)
                earlier.append(_thread_post(parent))
                current = parent
        except Exception as e:
            if fatal(e):
                raise
            thread.earlier_complete = False
            thread.read_errors.append(f"earlier: {_error_type(e)}")
            failed_sides.append(not earlier)
        thread.earlier = list(reversed(earlier))

    if want_later:
        later: List[ThreadPost] = []
        seen = {post.id}
        current = post
        try:
            while True:
                if len(later) >= max_later:
                    thread.later_complete = False  # the chain may go on past the cap
                    break
                result = await search(followup_query(current.id, author_id), None, FOLLOWUP_PAGE)
                replies = [
                    p for p in result.posts
                    if p.author is not None and p.author.id == author_id
                    and p.replied_to_id == current.id and p.id not in seen
                ]
                if result.billable_reads > len(result.posts):
                    # X billed a post the adapter could not convert (its
                    # author missing from includes): it may be the next one
                    thread.later_complete = False
                if not replies:
                    break  # the thread ends here (or goes on unreadable)
                if result.billable_reads >= FOLLOWUP_PAGE:
                    # A full page: X returns the newest first, so the
                    # author's oldest reply may be on a page not read
                    thread.later_complete = False
                current = min(replies, key=lambda p: _id_order(p.id))
                seen.add(current.id)
                later.append(_thread_post(current))
                if isinstance(current.reply_count, int) and current.reply_count == 0:
                    break  # nobody, the author included, has replied to it
        except Exception as e:
            if fatal(e):
                raise
            thread.later_complete = False
            thread.read_errors.append(f"later: {_error_type(e)}")
            failed_sides.append(not later)
        thread.later = later
        # A post older than the search window may have follow-ups the
        # search cannot return: say so on the card
        if _older_than_window(post, now):
            thread.later_complete = False

    wanted = int(want_earlier) + int(want_later)
    if failed_sides and len(failed_sides) == wanted and all(failed_sides):
        # Every side wanted failed with nothing kept: not read
        return AuthorThread(
            status=THREAD_NOT_READ,
            not_read_reason=thread.read_errors[0].split(": ", 1)[1],
            read_errors=thread.read_errors,
            rule_version=AUTHOR_THREAD_RULE_VERSION,
        )
    return fit_to_budget(thread, max_chars)
