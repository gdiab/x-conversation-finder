"""The author's own thread around a post.

A post found by search can be one part of a thread its author wrote: it
replies to the author's earlier post, or the author continued it in later
posts. A reply written from that one post alone can miss what the author is
saying. The fetch_author_thread activity (backend/activities/x_activities.py)
reads the thread once, after research and before the plan, and stores it on
the Review's evidence (Evidence.author_thread); the plan and the drafts get
it as context, and the card shows it.

What is read, and when (every read is a paid X read, ADR-0005):

- Earlier posts: only when the post replies to its own author
  (in_reply_to_user_id is the author's id, and referenced_tweets names the
  parent). The chain of self-replies is walked up with one post lookup per
  post (GET /2/tweets/:id, 1 read each), at most `max_earlier` posts. The walk
  stops at the first post that does not reply to the author (the thread's
  first post), at a post that is gone, or at the cap.
- Later posts: only when the post has replies (public_metrics.reply_count >
  0 when it was found). One recent search, `conversation_id:<conversation>
  from:<author id> since_id:<post>`, one page of `followup_page` (10-100; X
  bills only the posts it returns, so a post without follow-ups by its
  author costs nothing). Of the posts returned, only those that continue the
  thread from the post are kept: each must reply to the post or to an
  already kept follow-up. Recent search covers the last 7 days.
- Neither: no X call; status THREAD_NOT_IN_THREAD.

A post whose removal is recorded (another Review of it found it gone) is
treated as gone without an X read, and its text is never stored.
"""

from datetime import datetime, timedelta
from typing import Awaitable, Callable, List, Optional

from backend.models import AuthorThread, Post, ThreadPost
from backend.models.evidence import THREAD_NOT_IN_THREAD, THREAD_READ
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


def followup_query(post: Post) -> str:
    """The recent-search query for the author's posts in the conversation.
    X's from: takes the numeric user id, which, unlike the handle, cannot
    change between the search and the read."""
    return f"conversation_id:{post.conversation_id} from:{post.author.id}"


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


async def read_author_thread(
    post: Post,
    lookup: Lookup,
    search: Search,
    max_earlier: int,
    followup_page: int,
    now: Optional[datetime] = None,
) -> AuthorThread:
    """Read the author's thread around `post` (see the module docstring).

    `lookup` returns the post, or None when it is gone (or its removal is
    recorded); `search` runs one recent search. Both are the activity's
    metered calls: they reserve and settle each read in the X budget, raise
    when the budget refuses, and count the reads (the caller sets x_reads).
    """
    # With max_earlier 0 the post is still in a thread: the walk below reads
    # nothing and marks the earlier side incomplete
    want_earlier = replies_to_own_author(post)
    want_later = may_have_followups(post)
    if not (want_earlier or want_later):
        return AuthorThread(status=THREAD_NOT_IN_THREAD, rule_version=AUTHOR_THREAD_RULE_VERSION)

    author_id = post.author.id
    thread = AuthorThread(status=THREAD_READ, rule_version=AUTHOR_THREAD_RULE_VERSION)

    if want_earlier:
        earlier: List[ThreadPost] = []
        seen = {post.id}
        current = post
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
        thread.earlier = list(reversed(earlier))

    if want_later:
        result = await search(followup_query(post), post.id, followup_page)
        chain = {post.id}
        later: List[ThreadPost] = []
        for candidate in sorted(result.posts, key=lambda p: _id_order(p.id)):
            if candidate.id == post.id or candidate.author is None or candidate.author.id != author_id:
                continue
            if candidate.replied_to_id in chain:
                chain.add(candidate.id)
                later.append(_thread_post(candidate))
        thread.later = later
        # A full page may have more posts after it, and a post older than
        # the search window may have follow-ups the search cannot return:
        # say so on the card
        thread.later_complete = result.billable_reads < followup_page and not _older_than_window(post, now)

    return thread
