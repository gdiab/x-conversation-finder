"""The before/after copies for the whole-post and author-thread eval
(backend/eval/thread_copies.py), with synthetic posts and the fake X client:
the source database is not changed, only sampled cards are kept, after.db
gets the whole text and the thread, both lose the stored plan, the X reads
stay within the cap, and a gone post is left out of both copies."""

import hashlib
import json
import sqlite3
from datetime import datetime, timezone

import pytest

from backend.eval.thread_copies import looks_cut, prepare_thread_copies, select_cards
from backend.eval.written_harness import SpendCap, SpendCapReached, WatchSettings
from backend.tests.test_author_thread import (
    LATER_TEXT,
    ROOT_TEXT,
    WRITER,
    ThreadXClient,
    _post,
    thread_posts,
)

CUT = "Part three of a long post that X cut right here because it ran past the limit " * 3 + "… https://t.co/Ab12"
WATCH = WatchSettings(product_brief="Acme fences old primaries.", product_name="Acme")
OTHER_WATCH = WatchSettings(product_brief="", product_name="")


def _card(workflow_id, post, evidence=None, created="2026-11-29T10:00:00"):
    return (workflow_id, json.dumps(post), json.dumps(evidence or {}), created)


def _post_dict(post, text=None):
    return {
        "id": post.id, "text": text if text is not None else post.text, "conversation_id": post.conversation_id,
        "author": {"id": post.author.id, "username": post.author.username}, "created_at": post.created_at,
        "in_reply_to_user_id": post.in_reply_to_user_id, "reply_count": post.reply_count,
    }


DRAFTED = {"draft": {"text": "A draft."}, "reply_plan": {"reply_type": "answer_question"}, "reply_plan_errors": []}


LONE = _post("3101", "A post on its own.", conversation="3101")


def _client(gone=()):
    return ThreadXClient(posts=thread_posts() + [LONE], gone=gone)


def _make_db(path, cards):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE review_cards (workflow_id TEXT, post_data TEXT, evidence_data TEXT, created_at TEXT)")
    conn.execute("CREATE TABLE stored_posts (post_id TEXT, post_data TEXT)")
    conn.executemany("INSERT INTO stored_posts VALUES (?, '{}')", [("3003",), ("3006",), ("3004",)])
    conn.executemany("INSERT INTO review_cards VALUES (?, ?, ?, ?)", cards)
    conn.commit()
    conn.close()


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _cards(conn):
    return {
        wid: (json.loads(pd), json.loads(ed))
        for wid, pd, ed in conn.execute("SELECT workflow_id, post_data, evidence_data FROM review_cards")
    }


@pytest.fixture
def source(tmp_path):
    posts = {p.id: p for p in thread_posts()}
    matched = posts["3003"]
    lone = LONE
    cards = [
        # The matched post of the writer's thread, stored cut
        # (with a stale thread on its evidence: before.db must drop it)
        _card("review:acme:3003", _post_dict(matched, text=CUT),
              {**DRAFTED, "author_thread": {"status": "read", "earlier": [{"id": "x", "text": "stale"}]}},
              "2026-11-29T10:00:01"),
        # A lone post: eligible, but sorted after the long and threaded one
        _card("review:acme:3101", _post_dict(lone), DRAFTED, "2026-11-29T10:00:00"),
        # Not drafted, and a watch without a product name: never sampled
        _card("review:acme:3006", _post_dict(posts["3006"]), {}),
        _card("review:other:3004", _post_dict(posts["3004"]), DRAFTED),
    ]
    path = tmp_path / "app.db"
    _make_db(path, cards)
    return path


TOPICS = {"review:acme:3003": "t", "review:acme:3101": "t", "review:acme:3006": "t", "review:other:3004": "t"}
SETTINGS = {"acme:t": WATCH, "other:t": OTHER_WATCH}


def test_looks_cut():
    assert looks_cut(CUT) and not looks_cut("Short. https://t.co/Ab12") and not looks_cut("x" * 300)


def test_the_sample_favours_long_and_threaded_posts(source):
    chosen, skipped = select_cards(source, TOPICS, SETTINGS, limit=1)
    assert chosen == ["review:acme:3003"]
    assert skipped == {"not_drafted": 1, "not_written": 1, "over_limit": 1}


@pytest.mark.asyncio
async def test_after_gets_the_whole_post_and_thread_and_the_source_is_unchanged(source, tmp_path):
    before_digest = _digest(source)
    client = _client()
    cap = SpendCap(1.0, 0.0, 0.0)
    summary = await prepare_thread_copies(
        source, tmp_path / "out", TOPICS, SETTINGS, client, cap,
        limit=5, cost_per_read=0.005, max_earlier=5, max_later=5, max_chars=4000,
        now=datetime.now(timezone.utc),
    )
    assert _digest(source) == before_digest
    assert summary["outcomes"] == {"prepared": 2}
    assert summary["text_changed"] == 1
    # 3003: 1 lookup of itself, 2 earlier, 2 searches that each returned 1;
    # 3101: 1 lookup, no thread
    assert summary["x_reads"] == 1 + 2 + 2 + 1
    assert summary["x_cost_usd"] == pytest.approx(6 * 0.005)

    before = _cards(sqlite3.connect(tmp_path / "out" / "before.db"))
    after = _cards(sqlite3.connect(tmp_path / "out" / "after.db"))
    assert set(before) == set(after) == {"review:acme:3003", "review:acme:3101"}
    assert before["review:acme:3003"][0]["text"] == CUT
    assert "author_thread" not in before["review:acme:3003"][1]
    post, evidence = after["review:acme:3003"]
    assert post["text"] != CUT and "t.co" not in post["text"]
    thread = evidence["author_thread"]
    assert [p["text"] for p in thread["earlier"]][0] == ROOT_TEXT
    assert thread["later"][0]["text"] == LATER_TEXT
    for _, ev in list(before.values()) + list(after.values()):
        assert ev["reply_plan"] is None and ev["reply_plan_errors"] == [] and ev["draft"]
    assert not (tmp_path / "out" / "source-copy.db").exists()
    # No other post's stored text or working documents stay in the copies
    for name in ("before.db", "after.db"):
        conn = sqlite3.connect(tmp_path / "out" / name)
        assert conn.execute("SELECT COUNT(*) FROM stored_posts WHERE post_id NOT IN ('3003', '3101')").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_a_gone_post_is_left_out_of_both_copies(source, tmp_path):
    client = _client(gone={"3003"})
    summary = await prepare_thread_copies(
        source, tmp_path / "out", TOPICS, SETTINGS, client, SpendCap(1.0, 0.0, 0.0),
        limit=5, cost_per_read=0.005, max_earlier=5, max_later=5, max_chars=4000,
    )
    assert summary["outcomes"] == {"gone_at_refetch": 1, "prepared": 1}
    for name in ("before.db", "after.db"):
        assert set(_cards(sqlite3.connect(tmp_path / "out" / name))) == {"review:acme:3101"}


@pytest.mark.asyncio
async def test_an_invalid_read_price_is_refused(source, tmp_path):
    for price in (0, -1, float("nan")):
        with pytest.raises(ValueError):
            await prepare_thread_copies(
                source, tmp_path / "out", TOPICS, SETTINGS, _client(), SpendCap(1.0, 0.0, 0.0),
                limit=5, cost_per_read=price, max_earlier=5, max_later=5, max_chars=4000,
            )


@pytest.mark.asyncio
async def test_the_cap_refuses_a_read_that_could_pass_it(source, tmp_path):
    client = _client()
    with pytest.raises(SpendCapReached):
        await prepare_thread_copies(
            source, tmp_path / "out", TOPICS, SETTINGS, client, SpendCap(0.004, 0.0, 0.0),
            limit=5, cost_per_read=0.005, max_earlier=5, max_later=5, max_chars=4000,
        )
    assert client.lookups == [] and client.searches == []
    # No pair is left behind for a stopped run, and no work copy
    assert not any((tmp_path / "out" / n).exists() for n in ("before.db", "after.db", "source-copy.db"))
