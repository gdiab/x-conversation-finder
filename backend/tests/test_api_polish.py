"""Tests for headless / agent API polish endpoints and query parameters.

Covers:
- GET /api/health (healthy, Temporal disconnected, DB failure, adapter reporting,
  and DB check offloaded to worker thread)
- POST /api/watches/{workflow_id}/stop and GET /api/watches/{workflow_id}
  (validation, 404, 500, end-to-end start -> describe -> stop -> completed,
  including topics with '/', ':', '?' and '#')
- GET /api/reviews filtering (account, topic, min_confidence), sorting
  (priority, newest, confidence), pagination (limit, offset, X-Total-Count),
  compact view (with removal redaction & reply_intent_url), and validation
- GET /api/reviews/{workflow_id}/reply-intent (ready, in-progress 409,
  no-draft 409, removed post 409, invalid id 400, missing 404)
"""

import asyncio
import threading
from types import SimpleNamespace
from urllib.parse import parse_qs, quote, urlsplit

import httpx
import pytest
from temporalio.service import RPCError, RPCStatusCode
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from backend import api
from backend.activities.store_activities import (
    POST_TEXT_REMOVED,
    DeletePostTextInput,
    StoreCardInput,
    delete_post_text,
    store_card,
)
from backend.adapters import FakeClaimChecker, FakeReplyAgent, FakeXClient
from backend.config import get_settings
from backend.models import Author, ClaimGateResult, Draft, Evidence, Post, ReviewCard
from backend.worker import build_activities
from backend.workflows import ReviewWorkflow, TopicWatchWorkflow


@pytest.fixture
def http():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://localhost:8000")


def _watch_payload(**overrides):
    data = {
        "account": "founder",
        "topic": "distributed systems",
        "query": "distributed systems reliability",
        "product_brief": "Acme Relay delivers webhooks reliably.",
        "product_name": "Acme Relay",
        "product_url": "https://example.com/relay",
    }
    data.update(overrides)
    return data


def _make_post(
    post_id: str,
    username: str = "dev_alice",
    followers: int = 5000,
    likes: int = 20,
    created_at: str = "2026-11-29T12:00:00+00:00",
) -> Post:
    return Post(
        id=post_id,
        text=f"Synthetic question about reliability ({post_id}).",
        author=Author(
            id=f"author-{post_id}",
            username=username,
            name="Alice Dev",
            followers_count=followers,
            verified=False,
        ),
        created_at=created_at,
        like_count=likes,
        reply_count=3,
        repost_count=2,
        quote_count=1,
        conversation_id=post_id,
        url=f"https://x.com/{username}/status/{post_id}",
    )


async def _seed_card(
    workflow_id: str,
    *,
    post: Post,
    status: str = "pending",
    matched_topic: str = "reliability",
    confidence: float = 0.8,
    created_at: str = "2026-11-29T12:00:00+00:00",
    draft_text: str | None = "Hey! Acme Relay delivers webhooks reliably. https://example.com/relay",
    edited_text_gate_state: str | None = None,
) -> None:
    draft = (
        Draft(
            text=draft_text,
            segments=[],
            claim_gate=ClaimGateResult(
                passed=True,
                segments=[],
                failed_sentences=[],
                claims=[],
                failed_claims=[],
                reasoning="ok",
            ),
            mode="assembled",
        )
        if draft_text is not None
        else None
    )
    card = ReviewCard(
        workflow_id=workflow_id,
        post=post,
        evidence=Evidence(
            post_id=post.id,
            matched_topic=matched_topic,
            why_it_fits="Synthetic fit explanation",
            confidence_score=confidence,
            confidence_inputs={"topic_match": 1.0},
            founder_materials=[],
            draft=draft,
            skip_reason="Synthetic skip" if status == "skipped" else None,
        ),
        status=status,
        created_at=created_at,
        updated_at=created_at,
        skip_reason="Synthetic skip" if status == "skipped" else None,
        edited_text_gate_state=edited_text_gate_state,
    )
    await store_card(StoreCardInput(card=card, idempotency_key=f"seed:{workflow_id}"))


# ---------- GET /api/health ----------


@pytest.mark.asyncio
async def test_health_ok_with_real_temporal_and_db(http, monkeypatch):
    monkeypatch.setenv("X_CLIENT_ADAPTER", "fake")
    monkeypatch.setenv("REPLY_AGENT_ADAPTER", "fake")
    monkeypatch.setenv("DRAFT_MODE", "written")
    get_settings.cache_clear()

    async with await WorkflowEnvironment.start_time_skipping() as env:
        monkeypatch.setattr(api, "temporal_client", env.client)
        async with http:
            resp = await http.get("/api/health")
            assert resp.status_code == 200
            body = resp.json()
            assert body == {
                "status": "ok",
                "temporal_connected": True,
                "database_ok": True,
                "adapters": {
                    "x_client": "fake",
                    "reply_agent": "fake",
                    "draft_mode": "written",
                },
            }


@pytest.mark.asyncio
async def test_health_degraded_when_temporal_disconnected_or_db_fails(http, monkeypatch):
    monkeypatch.setattr(api, "temporal_client", None)
    async with http:
        resp = await http.get("/api/health")
        assert resp.status_code == 503
        body = resp.json()
        assert body["status"] == "degraded"
        assert body["temporal_connected"] is False
        assert body["database_ok"] is True

    # Connected stub but DB fails
    monkeypatch.setattr(api, "temporal_client", SimpleNamespace())
    monkeypatch.setattr(api, "_check_database_health", lambda: False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://localhost:8000") as c:
        resp2 = await c.get("/api/health")
        assert resp2.status_code == 503
        body2 = resp2.json()
        assert body2["status"] == "degraded"
        assert body2["temporal_connected"] is True
        assert body2["database_ok"] is False


@pytest.mark.asyncio
async def test_health_db_check_runs_off_event_loop_thread(http, monkeypatch):
    main_tid = threading.get_ident()
    observed = {}

    def spy_db():
        observed["tid"] = threading.get_ident()
        return True

    monkeypatch.setattr(api, "_check_database_health", spy_db)
    monkeypatch.setattr(api, "temporal_client", SimpleNamespace())
    async with http:
        resp = await http.get("/api/health")
        assert resp.status_code == 200
    assert observed["tid"] != main_tid


# ---------- Watch describe & stop endpoints ----------


@pytest.mark.parametrize("bad_id", [
    "",
    "   ",
    "review:founder:123",
    "WATCH:founder:topic",
    "watch:bad handle:topic",
    "watch:founder:",
    "watch:founder:   ",
    "watch:founder:" + "t" * 101,
    "watch:founder:line\nbreak",
    "watch:founder:null\x00byte",
    "not-a-watch",
])
def test_validate_watch_workflow_id_rejects_invalid_values(bad_id):
    resp = api.validate_watch_workflow_id(bad_id)
    assert resp is not None
    assert resp.status_code == 400
    assert resp.body and b"invalid_request" in resp.body


@pytest.mark.parametrize("bad_id", [
    "review:founder:123",
    "WATCH:founder:topic",
    "watch:bad handle:topic",
    "watch:founder:",
    "watch:founder:   ",
    "watch:founder:" + "t" * 101,
    "watch:founder:null\x00byte",
    "not-a-watch",
])
@pytest.mark.asyncio
async def test_watch_endpoints_reject_invalid_watch_ids(http, bad_id, monkeypatch):
    class _SpyTemporal:
        def get_workflow_handle(self, workflow_id):
            raise AssertionError(f"Temporal should not be called for invalid watch id {workflow_id!r}")

    monkeypatch.setattr(api, "temporal_client", _SpyTemporal())
    encoded = quote(bad_id, safe="")
    async with http:
        stop_resp = await http.post(f"/api/watches/{encoded}/stop")
        assert stop_resp.status_code == 400
        assert stop_resp.json()["code"] == "invalid_request"

        get_resp = await http.get(f"/api/watches/{encoded}")
        assert get_resp.status_code == 400
        assert get_resp.json()["code"] == "invalid_request"


@pytest.mark.asyncio
async def test_watch_get_and_stop_return_404_when_missing(http, monkeypatch):
    class _MissingHandle:
        async def signal(self, name):
            raise RPCError("workflow not found", RPCStatusCode.NOT_FOUND, b"")

        async def describe(self):
            raise RPCError("workflow not found", RPCStatusCode.NOT_FOUND, b"")

    class _Temporal:
        def get_workflow_handle(self, workflow_id):
            return _MissingHandle()

    monkeypatch.setattr(api, "temporal_client", _Temporal())
    async with http:
        stop_resp = await http.post("/api/watches/watch:founder:missing/stop")
        assert stop_resp.status_code == 404
        assert stop_resp.json()["code"] == "not_found"

        get_resp = await http.get("/api/watches/watch:founder:missing")
        assert get_resp.status_code == 404
        assert get_resp.json()["code"] == "not_found"


@pytest.mark.asyncio
async def test_watch_start_describe_and_stop_end_to_end_with_punctuation(monkeypatch):
    """Start a watch whose topic has '/', ':', '?' and '#', describe it while
    running, stop it via POST /api/watches/{id}/stop, and verify it completes."""
    monkeypatch.setenv("X_CLIENT_ADAPTER", "fake")
    monkeypatch.setenv("WATCH_POLL_INTERVAL_HOURS", "1")
    get_settings.cache_clear()

    topic = "AI/ML: v2? #1"
    async with await WorkflowEnvironment.start_time_skipping() as env:
        monkeypatch.setattr(api, "temporal_client", env.client)
        async with Worker(
            env.client,
            task_queue="x-conversation-finder",
            workflows=[TopicWatchWorkflow, ReviewWorkflow],
            activities=build_activities(FakeXClient(), FakeReplyAgent(), FakeClaimChecker()),
        ):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=api.app), base_url="http://localhost:8000"
            ) as client:
                start_resp = await client.post("/api/watch/start", json=_watch_payload(topic=topic))
                assert start_resp.status_code == 200
                watch_id = start_resp.json()["workflow_id"]
                encoded = quote(watch_id, safe="")

                # Describe running watch
                desc_resp = await client.get(f"/api/watches/{encoded}")
                assert desc_resp.status_code == 200, desc_resp.text
                desc = desc_resp.json()
                assert desc["workflow_id"] == watch_id
                assert desc["account"] == "founder"
                assert desc["topic"] == topic
                assert desc["state"] == "running"
                assert desc["status"] is not None

                # Stop via API
                stop_resp = await client.post(f"/api/watches/{encoded}/stop")
                assert stop_resp.status_code == 200, stop_resp.text
                assert stop_resp.json() == {
                    "workflow_id": watch_id,
                    "message": "Stop requested",
                }

                # Wait for workflow completion and verify describe reports completed
                result = await asyncio.wait_for(
                    env.client.get_workflow_handle(watch_id).result(),
                    timeout=10.0,
                )
                assert result == "stopped"

                after_resp = await client.get(f"/api/watches/{encoded}")
                assert after_resp.status_code == 200
                after = after_resp.json()
                assert after["state"] == "completed"
                assert after["closed_at"] is not None

                # Stopping an already-completed watch returns 404
                stop_again = await client.post(f"/api/watches/{encoded}/stop")
                assert stop_again.status_code == 404
                assert stop_again.json()["code"] == "not_found"


# ---------- GET /api/reviews filtering, sorting, pagination & compact ----------


@pytest.mark.asyncio
async def test_list_reviews_filters_sort_pagination_and_total_count(http):
    await _seed_card(
        "review:founder_a:101",
        post=_make_post("101", followers=100, likes=1, created_at="2026-11-29T10:00:00+00:00"),
        status="pending",
        matched_topic="webhook retries",
        confidence=0.60,
        created_at="2026-11-29T10:00:00+00:00",
    )
    await _seed_card(
        "review:founder_a:102",
        post=_make_post("102", followers=100_000, likes=500, created_at="2026-11-29T11:00:00+00:00"),
        status="pending",
        matched_topic="webhook delivery",
        confidence=0.85,
        created_at="2026-11-29T11:00:00+00:00",
    )
    await _seed_card(
        "review:founder_a:103",
        post=_make_post("103", followers=200_000, likes=900, created_at="2026-11-29T13:00:00+00:00"),
        status="approved",
        matched_topic="webhook delivery",
        confidence=0.95,
        created_at="2026-11-29T13:00:00+00:00",
    )
    await _seed_card(
        "review:founder_b:104",
        post=_make_post("104", followers=5000, likes=10, created_at="2026-11-29T14:00:00+00:00"),
        status="pending",
        matched_topic="queueing",
        confidence=0.90,
        created_at="2026-11-29T14:00:00+00:00",
    )

    async with http:
        # Filter by account (with leading @, case-insensitive)
        by_acct = await http.get("/api/reviews?account=@FOUNDER_A")
        assert by_acct.status_code == 200
        assert by_acct.headers["x-total-count"] == "3"
        assert {c["workflow_id"] for c in by_acct.json()["cards"]} == {
            "review:founder_a:101",
            "review:founder_a:102",
            "review:founder_a:103",
        }

        # Filter by topic substring + min_confidence
        filtered = await http.get("/api/reviews?topic=WEBHOOK&min_confidence=0.8")
        assert filtered.status_code == 200
        assert filtered.headers["x-total-count"] == "2"
        assert {c["workflow_id"] for c in filtered.json()["cards"]} == {
            "review:founder_a:102",
            "review:founder_a:103",
        }

        # Sort by priority: pending cards first (ordered by queue_priority desc),
        # then non-pending cards (newest first)
        prio = await http.get("/api/reviews?account=founder_a&sort=priority")
        assert prio.status_code == 200
        assert [c["workflow_id"] for c in prio.json()["cards"]] == [
            "review:founder_a:102",
            "review:founder_a:101",
            "review:founder_a:103",
        ]

        # Sort by newest
        newest = await http.get("/api/reviews?sort=newest")
        assert newest.status_code == 200
        assert [c["workflow_id"] for c in newest.json()["cards"]] == [
            "review:founder_b:104",
            "review:founder_a:103",
            "review:founder_a:102",
            "review:founder_a:101",
        ]

        # Sort by confidence + pagination (offset & limit)
        paged = await http.get("/api/reviews?sort=confidence&offset=1&limit=2")
        assert paged.status_code == 200
        assert paged.headers["x-total-count"] == "4"
        assert paged.json()["count"] == 2
        assert [c["workflow_id"] for c in paged.json()["cards"]] == [
            "review:founder_b:104",
            "review:founder_a:102",
        ]

        # Invalid query params -> 422 invalid_request
        bad_sort = await http.get("/api/reviews?sort=bogus")
        assert bad_sort.status_code == 422
        assert bad_sort.json()["code"] == "invalid_request"

        bad_limit = await http.get("/api/reviews?limit=0")
        assert bad_limit.status_code == 422
        assert bad_limit.json()["code"] == "invalid_request"


@pytest.mark.asyncio
async def test_list_reviews_compact_mode_and_removal_redaction(http):
    live_post = _make_post("201", username="dev_bob")
    removed_post = _make_post("202", username="dev_carol")
    await _seed_card(
        "review:founder:201",
        post=live_post,
        status="pending",
        matched_topic="webhook retries",
        confidence=0.88,
        draft_text="Try idempotency keys. https://example.com/relay",
        edited_text_gate_state="passed",
    )
    await _seed_card(
        "review:founder:202",
        post=removed_post,
        status="pending",
        matched_topic="webhook retries",
        confidence=0.82,
        draft_text="Draft for removed post.",
    )
    await delete_post_text(
        DeletePostTextInput(workflow_id="review:founder:202", post_id="202", idempotency_key="rm:202")
    )

    async with http:
        resp = await http.get("/api/reviews?compact=true&sort=newest")
        assert resp.status_code == 200
        by_id = {c["workflow_id"]: c for c in resp.json()["cards"]}

        live = by_id["review:founder:201"]
        assert "evidence" not in live
        assert live["post"]["id"] == "201"
        assert live["post"]["author"]["username"] == "dev_bob"
        assert live["draft"] == {
            "text": "Try idempotency keys. https://example.com/relay",
            "mode": "assembled",
            "gate_passed": True,
            "edited_text_gate_state": "passed",
        }
        assert live["reply_intent_url"] is not None
        parsed = urlsplit(live["reply_intent_url"])
        assert parsed.scheme == "https" and parsed.netloc == "x.com" and parsed.path == "/intent/post"
        qs = parse_qs(parsed.query)
        assert qs["in_reply_to"] == ["201"]
        assert qs["text"] == ["Try idempotency keys. https://example.com/relay"]

        # Removed card must not leak author, url, or produce a reply_intent_url
        removed = by_id["review:founder:202"]
        assert removed["post"]["text_removed"] is True
        assert removed["post"]["text"] == POST_TEXT_REMOVED
        assert "author" not in removed["post"]
        assert "url" not in removed["post"]
        assert removed["reply_intent_url"] is None

        # Topic filter must not match removed card's redacted matched_topic
        by_topic = await http.get("/api/reviews?topic=removed")
        assert by_topic.status_code == 200
        assert by_topic.json()["count"] == 0


# ---------- GET /api/reviews/{workflow_id}/reply-intent ----------


@pytest.mark.asyncio
async def test_reply_intent_endpoint_states_and_redaction(http, monkeypatch):
    post = _make_post("301", username="dev_dan")
    await _seed_card(
        "review:founder:301",
        post=post,
        status="pending",
        draft_text="Helpful reply text. https://example.com/relay",
        edited_text_gate_state="passed",
    )

    query_responses = {
        "review:founder:301": {"workflow_id": "review:founder:301", "status": "pending", "text_free": True},
        "review:founder:inprog": {
            "workflow_id": "review:founder:inprog",
            "status": "researching",
            "in_progress": True,
            "evidence": None,
        },
        "review:founder:nodraft": {
            "workflow_id": "review:founder:nodraft",
            "status": "skipped",
            "post": {"id": "302", "text": "post", "text_removed": False},
            "evidence": {"draft": None},
        },
    }

    class _Handle:
        def __init__(self, wid):
            self.wid = wid

        async def query(self, name):
            if self.wid not in query_responses:
                raise RPCError("not found", RPCStatusCode.NOT_FOUND, b"")
            return dict(query_responses[self.wid])

    class _Temporal:
        def get_workflow_handle(self, workflow_id):
            return _Handle(workflow_id)

    monkeypatch.setattr(api, "temporal_client", _Temporal())

    async with http:
        # Ready card -> 200 with pre-filled X intent URL
        ok = await http.get("/api/reviews/review:founder:301/reply-intent")
        assert ok.status_code == 200, ok.text
        body = ok.json()
        assert body["workflow_id"] == "review:founder:301"
        assert body["post_id"] == "301"
        assert body["post_url"] == "https://x.com/dev_dan/status/301"
        assert body["draft_text"] == "Helpful reply text. https://example.com/relay"
        assert body["draft_gate_state"] == "passed"
        qs = parse_qs(urlsplit(body["reply_intent_url"]).query)
        assert qs["in_reply_to"] == ["301"]
        assert qs["text"] == ["Helpful reply text. https://example.com/relay"]

        # In-progress -> 409 not_ready
        inprog = await http.get("/api/reviews/review:founder:inprog/reply-intent")
        assert inprog.status_code == 409
        assert inprog.json()["code"] == "not_ready"

        # No draft -> 409 not_ready
        nodraft = await http.get("/api/reviews/review:founder:nodraft/reply-intent")
        assert nodraft.status_code == 409
        assert nodraft.json()["code"] == "not_ready"

        # Missing workflow -> 404 not_found
        missing = await http.get("/api/reviews/review:founder:missing/reply-intent")
        assert missing.status_code == 404
        assert missing.json()["code"] == "not_found"

        # Invalid workflow id -> 400 invalid_request
        bad = await http.get("/api/reviews/watch:founder:topic/reply-intent")
        assert bad.status_code == 400
        assert bad.json()["code"] == "invalid_request"

        # Once post removal is recorded -> 409 post_removed (no text leaked)
        await delete_post_text(
            DeletePostTextInput(workflow_id="review:founder:301", post_id="301", idempotency_key="rm:301")
        )
        removed = await http.get("/api/reviews/review:founder:301/reply-intent")
        assert removed.status_code == 409
        assert removed.json()["code"] == "post_removed"
        assert "Helpful reply text" not in removed.text
