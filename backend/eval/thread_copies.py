"""Before/after database copies for the whole-post and author-thread eval.

The redraft and research harnesses work on stored cards, whose posts hold
the text X returned before note_tweet was asked for (cut at about 280
characters) and no author thread. To measure what whole posts and the
thread change, `prepare_thread_copies` (scripts/redraft_harness.py
prepare-thread-copies) makes two copies of the app's database and never
writes to it:

- It copies the database with SQLite's backup API over a read-only
  connection, into a git-ignored directory.
- It picks a sample of cards that reached drafting, long or threaded posts
  first (see `select_cards`), and keeps only those cards in the copies.
- For each sampled post it looks the post up on X and reads the author's
  thread with the app's own code (`read_author_thread`, the caps and length
  limit from settings), every X call priced on the harness's SpendCap. A
  post X reports gone, or whose lookup fails, is left out of both copies;
  its removal is not recorded anywhere (the app's database is not written).
- `before.db` keeps each card's stored post text; `after.db` gets the post
  X returned now (its whole text) and the thread on the evidence.
- In both, the stored reply plan is cleared, so each harness plans again
  from the post (and, after, the thread) it is given, as a live Review
  would. Use a separate --out-root per copy: the plan cache is per out-root.

The X reads are counted on the SpendCap only, not in the app's budget
ledger (that is in the app's database, which this never writes).
"""

import json
import math
import re
import sqlite3
from collections import Counter
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from backend.eval.written_harness import (
    CallRecord,
    SpendCap,
    SpendCapReached,
    WatchSettings,
    _account_of,
    _connect_read_only,
    _removed_post_ids,
    settings_key,
)
from backend.models import Post
from backend.models.evidence import AuthorThread

X_THREAD_LOOKUP_CALL = "x_thread_lookup"
X_THREAD_SEARCH_CALL = "x_thread_search"

# A stored text X cut: its first part and a t.co link to the post
_CUT_TEXT = re.compile(r"https://t\.co/\w+\s*$")


def looks_cut(text: str) -> bool:
    """Whether a stored post text looks like X's cut of a long post."""
    return len(text) >= 240 and bool(_CUT_TEXT.search(text))


def maybe_threaded(post: Mapping[str, Any]) -> bool:
    """Whether the stored post may be part of its author's thread: it replies
    to its own author, or it has replies (the follow-up walk's condition)."""
    author_id = (post.get("author") or {}).get("id")
    replies_to_author = bool(author_id) and post.get("in_reply_to_user_id") == author_id
    reply_count = post.get("reply_count")
    return replies_to_author or (isinstance(reply_count, int) and reply_count > 0)


def copy_database(source: Path, dest: Path) -> None:
    """Copy `source` to `dest` through a read-only connection (SQLite's
    online backup: consistent while the app writes, and the source is never
    opened for writing)."""
    if dest.exists() and source.exists() and dest.resolve() == source.resolve():
        raise ValueError("the copy cannot be the source database")
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        dest.unlink()
    src = _connect_read_only(source)
    try:
        out = sqlite3.connect(dest)
        try:
            src.backup(out)
        finally:
            out.close()
    finally:
        src.close()


def select_cards(
    db: Path,
    review_topics: Mapping[str, str],
    settings_by_key: Mapping[str, WatchSettings],
    limit: int,
) -> Tuple[List[str], Counter]:
    """The workflow ids of the sample, and why other cards were left out.

    Eligible: the card reached drafting with a valid or no plan, its post
    is not removed, and its watch has a product name (a written Review).
    Order: cut and threaded posts first, then cut, then threaded, then the
    rest; oldest first within each group. At most `limit` cards."""
    conn = _connect_read_only(db)
    try:
        rows = conn.execute(
            "SELECT workflow_id, post_data, evidence_data FROM review_cards ORDER BY created_at, workflow_id"
        ).fetchall()
        removed = _removed_post_ids(conn)
    finally:
        conn.close()
    groups: Dict[int, List[str]] = {0: [], 1: [], 2: [], 3: []}
    skipped: Counter = Counter()
    for workflow_id, post_data, evidence_data in rows:
        try:
            post = json.loads(post_data)
            evidence = json.loads(evidence_data) if evidence_data else {}
        except (TypeError, ValueError):
            skipped["unreadable"] += 1
            continue
        if post.get("text_removed") or str(post.get("id")) in removed:
            skipped["post_text_removed"] += 1
            continue
        if not evidence.get("draft") and not evidence.get("reply_plan"):
            skipped["not_drafted"] += 1
            continue
        if evidence.get("reply_plan") and evidence.get("reply_plan_errors"):
            skipped["plan_skipped"] += 1
            continue
        topic = review_topics.get(workflow_id)
        watch = settings_by_key.get(settings_key(_account_of(workflow_id), topic)) if topic else None
        if watch is None or not (watch.product_name or "").strip():
            skipped["not_written"] += 1
            continue
        cut, threaded = looks_cut(post.get("text") or ""), maybe_threaded(post)
        groups[0 if cut and threaded else 1 if cut else 2 if threaded else 3].append(workflow_id)
    ordered = groups[0] + groups[1] + groups[2] + groups[3]
    skipped["over_limit"] += max(len(ordered) - limit, 0)
    return ordered[:limit], skipped


class MeteredThreadReader:
    """X calls for the eval, each priced on the harness's SpendCap before it
    is sent (worst case) and recorded at what X returned (X bills per post
    returned; a request X billed nothing for is free, issue #8)."""

    def __init__(self, x_client: Any, cap: SpendCap, cost_per_read: float, is_removed: Callable[[str], bool]):
        self._x = x_client
        self._cap = cap
        self._cost = cost_per_read
        self._is_removed = is_removed
        self.reads = 0

    async def _call(self, label: str, worst_reads: int, call, billed_reads):
        from backend.activities.x_activities import x_billed_nothing

        self._cap.require_room(worst_reads * self._cost, label)
        try:
            result = await call()
        except Exception as e:
            reads = 0 if x_billed_nothing(e) else worst_reads
            self.reads += reads
            self._cap.calls.append(CallRecord(label, "", 0, 0, reads * self._cost))
            raise
        reads = billed_reads(result)
        self.reads += reads
        self._cap.calls.append(CallRecord(label, "", 0, 0, reads * self._cost))
        return result

    async def lookup(self, post_id: str) -> Optional[Post]:
        if self._is_removed(post_id):
            return None
        return await self._call(
            X_THREAD_LOOKUP_CALL, 1, lambda: self._x.lookup_post(post_id), lambda p: 1 if p is not None else 0,
        )

    async def search(self, query: str, since_id: Optional[str], max_results: int):
        worst = self._x.billable_max_results(max_results)
        return await self._call(
            X_THREAD_SEARCH_CALL, worst,
            lambda: self._x.search_recent(query=query, since_id=since_id, max_results=max_results),
            lambda r: r.billable_reads,
        )


def _thread_stats(thread: AuthorThread) -> Dict[str, Any]:
    return {
        "status": thread.status,
        "earlier": len(thread.earlier),
        "later": len(thread.later),
        "earlier_complete": thread.earlier_complete,
        "later_complete": thread.later_complete,
        "read_errors": list(thread.read_errors),
    }


async def prepare_thread_copies(
    source: Path,
    out_dir: Path,
    review_topics: Mapping[str, str],
    settings_by_key: Mapping[str, WatchSettings],
    x_client: Any,
    cap: SpendCap,
    *,
    limit: int,
    cost_per_read: float,
    max_earlier: int,
    max_later: int,
    max_chars: int,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Write out_dir/before.db and out_dir/after.db (see the module
    docstring) and return a summary with counts only (no text)."""
    if not (isinstance(cost_per_read, (int, float)) and math.isfinite(cost_per_read) and cost_per_read > 0):
        raise ValueError("the X read price must be a finite number above 0")
    work = out_dir / "source-copy.db"
    for stale in ("before.db", "after.db"):
        # A run that stops (the cap) must not leave an earlier pair behind
        # to be mistaken for its result
        (out_dir / stale).unlink(missing_ok=True)
    copy_database(source, work)
    try:
        return await _prepare(
            work, out_dir, review_topics, settings_by_key, x_client, cap, limit=limit,
            cost_per_read=cost_per_read, max_earlier=max_earlier, max_later=max_later,
            max_chars=max_chars, now=now,
        )
    finally:
        work.unlink(missing_ok=True)


async def _prepare(work, out_dir, review_topics, settings_by_key, x_client, cap, *, limit, cost_per_read,
                   max_earlier, max_later, max_chars, now):
    from backend.author_thread import read_author_thread

    chosen, skipped = select_cards(work, review_topics, settings_by_key, limit)

    conn = _connect_read_only(work)
    try:
        removed = _removed_post_ids(conn)
        rows = {
            wid: (json.loads(pd), json.loads(ed) if ed else {})
            for wid, pd, ed in conn.execute("SELECT workflow_id, post_data, evidence_data FROM review_cards")
            if wid in set(chosen)
        }
    finally:
        conn.close()

    reader = MeteredThreadReader(x_client, cap, cost_per_read, lambda post_id: post_id in removed)
    outcomes: Counter = Counter()
    per_card: Dict[str, Dict[str, Any]] = {}
    after_rows: Dict[str, Tuple[Dict[str, Any], Dict[str, Any]]] = {}
    fresh_by_post: Dict[str, Optional[Post]] = {}
    threads_by_post: Dict[str, AuthorThread] = {}
    for workflow_id in chosen:
        post_dict, evidence_dict = rows[workflow_id]
        post_id = str(post_dict.get("id"))
        stats: Dict[str, Any] = {
            "stored_looks_cut": looks_cut(post_dict.get("text") or ""),
            "stored_maybe_threaded": maybe_threaded(post_dict),
        }
        if post_id not in fresh_by_post:
            try:
                fresh = await reader.lookup(post_id)
            except SpendCapReached:
                raise  # the run stops; nothing is written
            except Exception as e:
                outcomes["lookup_failed"] += 1
                stats["outcome"] = f"lookup_failed: {getattr(e, 'type', None) or type(e).__name__}"
                per_card[workflow_id] = stats
                continue
            fresh_by_post[post_id] = fresh
            if fresh is not None:
                threads_by_post[post_id] = await read_author_thread(
                    fresh, reader.lookup, reader.search,
                    max_earlier=max_earlier, max_later=max_later, max_chars=max_chars,
                    now=now or datetime.now(timezone.utc),
                    # The cap stops the run instead of cutting a side short
                    fatal=lambda e: isinstance(e, SpendCapReached),
                )
        fresh = fresh_by_post[post_id]
        if fresh is None:
            outcomes["gone_at_refetch"] += 1
            stats["outcome"] = "gone_at_refetch"
            per_card[workflow_id] = stats
            continue
        thread = threads_by_post[post_id]
        outcomes["prepared"] += 1
        stats.update(
            outcome="prepared",
            text_chars_before=len(post_dict.get("text") or ""),
            text_chars_after=len(fresh.text),
            text_changed=fresh.text != post_dict.get("text"),
            thread=_thread_stats(thread),
        )
        per_card[workflow_id] = stats
        new_post = dict(post_dict)
        new_post["text"] = fresh.text
        new_evidence = dict(evidence_dict)
        new_evidence["author_thread"] = asdict(thread)
        after_rows[workflow_id] = (new_post, new_evidence)

    prepared = list(after_rows)
    def before_row(workflow_id):
        post, evidence = rows[workflow_id]
        # Before: the stored text and no thread, as on main
        return post, {k: v for k, v in evidence.items() if k != "author_thread"}

    _write_copy(work, out_dir / "before.db", prepared, before_row)
    _write_copy(work, out_dir / "after.db", prepared, lambda wid: after_rows[wid])

    threads = [s["thread"] for s in per_card.values() if s.get("outcome") == "prepared"]
    return {
        "sampled": len(chosen),
        "left_out_of_sample": dict(skipped),
        "outcomes": dict(outcomes),
        "text_changed": sum(1 for s in per_card.values() if s.get("text_changed")),
        "thread_status": dict(Counter(t["status"] for t in threads)),
        "with_thread_posts": sum(1 for t in threads if t["earlier"] or t["later"]),
        "thread_posts": {"earlier": sum(t["earlier"] for t in threads), "later": sum(t["later"] for t in threads)},
        "sides_incomplete": sum(1 for t in threads if not (t["earlier_complete"] and t["later_complete"])),
        "x_reads": reader.reads,
        "x_cost_usd": round(sum(c.cost_usd for c in cap.calls), 4),
        "per_card": per_card,
    }


def _write_copy(
    work: Path,
    dest: Path,
    keep: Sequence[str],
    row_for: Callable[[str], Tuple[Dict[str, Any], Dict[str, Any]]],
) -> None:
    """A copy of `work` holding only the cards in `keep`, each with the post
    and evidence `row_for` gives it and its stored reply plan cleared."""
    copy_database(work, dest)
    conn = sqlite3.connect(dest)
    try:
        conn.execute("PRAGMA secure_delete=ON")
        ids = list(keep)
        placeholders = ",".join("?" for _ in ids) or "''"
        conn.execute(f"DELETE FROM review_cards WHERE workflow_id NOT IN ({placeholders})", ids)
        # The harnesses read the cards only: keep no other post's stored
        # text or working documents (a post X reported gone included)
        tables = {name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "review_docs" in tables:
            conn.execute("DELETE FROM review_docs")
        if "stored_posts" in tables:
            kept_posts = [str(row_for(w)[0].get("id")) for w in ids]
            marks = ",".join("?" for _ in kept_posts) or "''"
            conn.execute(f"DELETE FROM stored_posts WHERE post_id NOT IN ({marks})", kept_posts)
        for workflow_id in ids:
            post, evidence = row_for(workflow_id)
            evidence = dict(evidence)
            evidence["reply_plan"] = None
            evidence["reply_plan_errors"] = []
            evidence["reply_plan_attempts"] = 0
            conn.execute(
                "UPDATE review_cards SET post_data = ?, evidence_data = ? WHERE workflow_id = ?",
                (json.dumps(post), json.dumps(evidence), workflow_id),
            )
        conn.commit()
        conn.execute("VACUUM")
    finally:
        conn.close()
