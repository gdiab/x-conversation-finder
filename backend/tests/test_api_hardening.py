"""API security hardening and performance tests.

Covers:
- Loopback Host and Origin allowlist middleware (DNS rebinding & cross-site defense)
- Non-loopback API_HOST startup warning
- Sliding-window rate limiting on POST /api/brief/suggestions (skipping local refusals)
- CORS origins (loopback ports) and DELETE method
- Input validation on StartWatchRequest (X handle account, punctuation in topics) and workflow_id
- End-to-end watch -> list -> get -> edit -> approve flow for a topic with /, :, ?, #
- 500 error responses preserving cause detail for the local owner
- Offloading sync SQLite calls via asyncio.to_thread
- Reusing PlainBriefSuggester singleton and closing its client on shutdown
- GET /api/reviews ?status= filtering and ETag / If-None-Match 304 responses
"""

import asyncio
import json
import logging
import threading
from types import SimpleNamespace
from urllib.parse import quote

import httpx
import pytest
from pydantic import ValidationError
from temporalio.client import WorkflowUpdateFailedError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from backend import api
from backend.activities.store_activities import StoreCardInput, store_card
from backend.adapters import FakeClaimChecker, FakeReplyAgent, FakeXClient
from backend.adapters.fake_brief_suggester import FakeBriefSuggester
from backend.adapters.fake_page_fetcher import FakePageFetcher
from backend.brief_suggestions import MAX_BRIEF_BYTES
from backend.config import get_settings
from backend.models import Evidence, ReviewCard
from backend.ports.page_fetcher import URL_REFUSED, PageFetchError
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


async def _seed_card(sample_post, workflow_id: str, status: str):
    now = "2026-11-29T12:00:00+00:00"
    card = ReviewCard(
        workflow_id=workflow_id,
        post=sample_post,
        evidence=Evidence(
            post_id=sample_post.id,
            matched_topic="reliability",
            why_it_fits="Synthetic reason",
            confidence_score=0.8,
            confidence_inputs={},
            founder_materials=[],
            draft=None,
            skip_reason="Synthetic skip" if status == "skipped" else None,
        ),
        status=status,
        created_at=now,
        updated_at=now,
        skip_reason="Synthetic skip" if status == "skipped" else None,
    )
    await store_card(StoreCardInput(card=card, idempotency_key=f"seed:{workflow_id}"))


# ---------- Host & Origin allowlist + lifespan startup warning ----------


@pytest.mark.asyncio
@pytest.mark.parametrize("host,origin", [
    ("localhost:8000", "http://localhost:3000"),  # Vite dev proxy (changeOrigin: true)
    ("127.0.0.1:8000", "http://127.0.0.1:3000"),
    ("localhost", None),
    ("127.0.0.1:8000", None),
    ("[::1]:8000", None),
    ("[::1]:8000", "http://[::1]:3000"),
    ("localhost:8000", "http://localhost:5173"),
])
async def test_loopback_host_and_origin_allowed(host, origin):
    headers = {"Host": host}
    if origin is not None:
        headers["Origin"] = origin
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://localhost:8000") as c:
        resp = await c.get("/api/reviews", headers=headers)
        assert resp.status_code == 200
        assert resp.json() == {"cards": [], "count": 0}


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_host", [
    "evil.example",
    "evil.example:8000",
    "localhost.evil.example:8000",
    "127.0.0.1.evil.example",
    "192.168.1.5:8000",
    "localhost:notaport",
    "user@localhost:8000",
    "",
])
async def test_dns_rebinding_host_rejected_with_403(bad_host):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://localhost:8000") as c:
        resp = await c.get("/api/reviews", headers={"Host": bad_host})
        assert resp.status_code == 403
        assert resp.json()["code"] == "forbidden"


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_origin", [
    "https://evil.example",
    "http://evil.example:3000",
    "http://localhost.evil.example:3000",
    "https://localhost:3000",
    "null",
    "",
    "http://localhost:3000/extra-path",
])
async def test_cross_site_origin_rejected_with_403(bad_origin, monkeypatch):
    class _SpyTemporal:
        async def start_workflow(self, *args, **kwargs):
            raise AssertionError("Temporal should not be called for cross-site Origin")

    monkeypatch.setattr(api, "temporal_client", _SpyTemporal())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://localhost:8000") as c:
        resp = await c.post(
            "/api/watch/start",
            json=_watch_payload(),
            headers={"Host": "localhost:8000", "Origin": bad_origin},
        )
        assert resp.status_code == 403
        assert resp.json()["code"] == "forbidden"


@pytest.mark.asyncio
async def test_lifespan_warns_when_non_loopback_host(monkeypatch, caplog):
    async def fake_connect(host, namespace):
        return SimpleNamespace()

    monkeypatch.setattr(api.Client, "connect", fake_connect)
    monkeypatch.setattr(api, "init_db", lambda: False)

    # Non-loopback -> warning logged
    monkeypatch.setenv("API_HOST", "0.0.0.0")
    get_settings.cache_clear()
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        async with api.lifespan(api.app):
            pass
    assert "non-loopback" in caplog.text.lower()

    # Loopback -> no warning
    for host in ("127.0.0.1", "localhost", "::1"):
        monkeypatch.setenv("API_HOST", host)
        get_settings.cache_clear()
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            async with api.lifespan(api.app):
                pass
        assert "non-loopback" not in caplog.text.lower()


# ---------- CORS ----------


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", [
    "http://localhost:3000",
    "http://127.0.0.1:3000",
    "http://localhost:5173",
    "http://127.0.0.1:5173",
])
async def test_cors_allows_loopback_origins_and_delete(http, origin):
    async with http:
        preflight = await http.options(
            "/api/settings/skipped-accounts/grok",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "DELETE",
                "Access-Control-Request-Headers": "Content-Type",
            },
        )
        assert preflight.status_code == 200
        assert preflight.headers.get("access-control-allow-origin") == origin
        assert "DELETE" in preflight.headers.get("access-control-allow-methods", "")


@pytest.mark.asyncio
async def test_cors_rejects_unlisted_origin(http):
    async with http:
        preflight = await http.options(
            "/api/reviews",
            headers={
                "Origin": "https://evil.example",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert preflight.status_code == 403
        assert "access-control-allow-origin" not in preflight.headers


# ---------- Rate limiting on POST /api/brief/suggestions ----------


@pytest.mark.asyncio
async def test_brief_suggestions_rate_limit_enforces_sliding_window(http, monkeypatch):
    now = [1000.0]
    limiter = api.SlidingWindowRateLimiter(window_seconds=60.0, clock=lambda: now[0])
    monkeypatch.setattr(api, "_suggest_rate_limiter", limiter)
    monkeypatch.setenv("SUGGEST_RATE_LIMIT_PER_MIN", "2")
    get_settings.cache_clear()

    fetcher = FakePageFetcher({"https://example.com/relay": "Acme Relay delivers webhooks to your services."})
    suggester = FakeBriefSuggester()
    monkeypatch.setattr(api, "brief_suggestion_adapters", lambda: (fetcher, suggester))

    body = {"product_url": "https://example.com/relay", "product_brief": "Acme Relay.", "product_name": "Acme"}
    async with http:
        r1 = await http.post("/api/brief/suggestions", json=body)
        r2 = await http.post("/api/brief/suggestions", json=body)
        r3 = await http.post("/api/brief/suggestions", json=body)

        assert r1.status_code == 200
        assert r2.status_code == 200
        assert r3.status_code == 429
        assert r3.json()["code"] == "rate_limited"
        assert int(r3.headers["retry-after"]) >= 1

        # Once the 60s window slides past, requests succeed again
        now[0] += 61.0
        r4 = await http.post("/api/brief/suggestions", json=body)
        assert r4.status_code == 200


@pytest.mark.asyncio
async def test_brief_suggestions_url_refused_does_not_consume_rate_limit(http, monkeypatch):
    limiter = api.SlidingWindowRateLimiter(window_seconds=60.0, clock=lambda: 1000.0)
    monkeypatch.setattr(api, "_suggest_rate_limiter", limiter)
    monkeypatch.setenv("SUGGEST_RATE_LIMIT_PER_MIN", "1")
    get_settings.cache_clear()

    class _RefusingFetcher:
        async def fetch(self, url: str):
            if "private" in url:
                raise PageFetchError(URL_REFUSED, "Private address refused.")
            return await FakePageFetcher(
                {"https://example.com/relay": "Acme Relay delivers webhooks to your services."}
            ).fetch(url)

    monkeypatch.setattr(api, "brief_suggestion_adapters", lambda: (_RefusingFetcher(), FakeBriefSuggester()))

    async with http:
        refused = await http.post(
            "/api/brief/suggestions",
            json={"product_url": "https://private.example/relay", "product_brief": "Acme Relay.", "product_name": "Acme"},
        )
        assert refused.status_code == 400
        assert refused.json()["code"] == "url_refused"

        ok = await http.post(
            "/api/brief/suggestions",
            json={"product_url": "https://example.com/relay", "product_brief": "Acme Relay.", "product_name": "Acme"},
        )
        assert ok.status_code == 200


@pytest.mark.asyncio
async def test_brief_suggestions_rate_limit_zero_disables_limiting(http, monkeypatch):
    monkeypatch.setenv("SUGGEST_RATE_LIMIT_PER_MIN", "0")
    get_settings.cache_clear()

    fetcher = FakePageFetcher({"https://example.com/relay": "Acme Relay delivers webhooks to your services."})
    suggester = FakeBriefSuggester()
    monkeypatch.setattr(api, "brief_suggestion_adapters", lambda: (fetcher, suggester))

    body = {"product_url": "https://example.com/relay", "product_brief": "Acme Relay.", "product_name": "Acme"}
    async with http:
        for _ in range(12):
            resp = await http.post("/api/brief/suggestions", json=body)
            assert resp.status_code == 200


# ---------- StartWatchRequest validation ----------


def test_start_watch_request_trims_valid_fields_and_allows_topic_punctuation():
    req = api.StartWatchRequest(**_watch_payload(
        account="  @founder_1  ",
        topic="  AI/ML: v2? #1  ",
        query="  webhook retries  ",
        product_brief="\nAcme Relay delivers webhooks.\nSecond line.\n",
    ))
    assert req.account == "founder_1"
    assert req.topic == "AI/ML: v2? #1"
    assert req.query == "webhook retries"
    assert req.product_brief == "Acme Relay delivers webhooks.\nSecond line."


@pytest.mark.parametrize("field,bad_value", [
    ("account", ""),
    ("account", "   "),
    ("account", "@"),
    ("account", "a" * 16),  # X handles are at most 15 chars
    ("account", "two words"),
    ("account", "bad-handle"),
    ("account", "a:b"),
    ("account", "a/b"),
    ("account", "a?b"),
    ("account", "a#b"),
    ("account", "a\x00b"),
    ("topic", ""),
    ("topic", "   "),
    ("topic", "t" * 101),
    ("topic", "topic\nbad"),
    ("topic", "topic\x00bad"),
    ("query", ""),
    ("query", "   "),
    ("query", "q" * 513),
    ("product_brief", ""),
    ("product_brief", "   \n  "),
    ("product_brief", "x" * (MAX_BRIEF_BYTES + 1)),
    # Multi-byte UTF-8: 5001 4-byte emoji = 20004 bytes > 20000 bytes
    ("product_brief", "\U0001F600" * (MAX_BRIEF_BYTES // 4 + 1)),
])
def test_start_watch_request_rejects_invalid_fields(field, bad_value):
    with pytest.raises(ValidationError):
        api.StartWatchRequest(**_watch_payload(**{field: bad_value}))


@pytest.mark.asyncio
async def test_topic_with_punctuation_works_end_to_end_via_encoded_workflow_id(monkeypatch):
    """A topic containing '/', ':', '?' and '#' works end to end: start watch,
    list cards, then get, edit and approve via the percent-encoded workflow ID."""
    monkeypatch.setenv("X_CLIENT_ADAPTER", "fake")
    monkeypatch.setenv("WATCH_POLL_INTERVAL_HOURS", "1")
    monkeypatch.setenv("CONFIDENCE_THRESHOLD", "0.5")
    get_settings.cache_clear()

    topic = "AI/ML: v2? #1"
    x_client = FakeXClient()
    reply_agent = FakeReplyAgent()
    claim_checker = FakeClaimChecker()

    async with await WorkflowEnvironment.start_time_skipping() as env:
        monkeypatch.setattr(api, "temporal_client", env.client)
        async with Worker(
            env.client,
            task_queue="x-conversation-finder",
            workflows=[TopicWatchWorkflow, ReviewWorkflow],
            activities=build_activities(x_client, reply_agent, claim_checker),
        ):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=api.app), base_url="http://localhost:8000"
            ) as client:
                start_resp = await client.post(
                    "/api/watch/start",
                    json=_watch_payload(
                        account="founder_1",
                        topic=topic,
                        query="distributed systems",
                        product_brief="Acme Relay helps teams handle eventual consistency in distributed systems.",
                    ),
                )
                assert start_resp.status_code == 200
                watch_id = start_resp.json()["workflow_id"]
                assert watch_id == f"watch:founder_1:{topic}"

                # Stop the watch after it spawns reviews so time-skipping stays bounded
                cards = []
                for _ in range(100):
                    list_resp = await client.get("/api/reviews?status=pending")
                    assert list_resp.status_code == 200
                    cards = list_resp.json()["cards"]
                    if cards:
                        break
                    await asyncio.sleep(0.05)
                await env.client.get_workflow_handle(watch_id).signal("stop")

                assert cards, "Expected TopicWatch to produce at least one pending card"
                card = cards[0]
                workflow_id = card["workflow_id"]
                encoded_id = quote(workflow_id, safe="")

                get_resp = await client.get(f"/api/reviews/{encoded_id}")
                assert get_resp.status_code == 200
                fetched = get_resp.json()
                assert fetched["workflow_id"] == workflow_id

                edit_resp = await client.post(
                    f"/api/reviews/{encoded_id}/edit",
                    json={"new_text": "Hey! What stack are you on?", "client_request_id": "edit-1"},
                )
                assert edit_resp.status_code == 200
                edited_text = edit_resp.json()["new_text"]

                after_edit = (await client.get(f"/api/reviews/{encoded_id}")).json()
                approve_resp = await client.post(
                    f"/api/reviews/{encoded_id}/approve",
                    json={
                        "posted_url": "https://x.com/founder_1/status/9999",
                        "client_request_id": "approve-1",
                        "post_anyway": True,
                        "draft_text": edited_text,
                        "draft_gate_state": after_edit["edited_text_gate_state"],
                    },
                )
                assert approve_resp.status_code == 200
                assert approve_resp.json()["message"] == "Approved"


# ---------- workflow_id validation on /api/reviews/{workflow_id}* ----------


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_id", [
    "watch:founder:reliability",
    "WATCH:founder:reliability",
    "review..escape",
    "review%3Fquery",
    "review%23hash",
    "review%00null",
    "review%0Anewline",
    "%20%20",
])
async def test_review_endpoints_reject_invalid_workflow_ids(http, bad_id, monkeypatch):
    class _SpyTemporal:
        def get_workflow_handle(self, workflow_id):
            raise AssertionError(f"Temporal should not be called for invalid workflow_id {workflow_id!r}")

    monkeypatch.setattr(api, "temporal_client", _SpyTemporal())

    async with http:
        get_resp = await http.get(f"/api/reviews/{bad_id}")
        assert get_resp.status_code == 400 and get_resp.json()["code"] == "invalid_request"

        approve_resp = await http.post(
            f"/api/reviews/{bad_id}/approve",
            json={
                "posted_url": "https://x.com/me/status/1",
                "client_request_id": "req-1",
                "draft_text": "hi",
                "draft_gate_state": None,
            },
        )
        assert approve_resp.status_code == 400 and approve_resp.json()["code"] == "invalid_request"

        skip_resp = await http.post(
            f"/api/reviews/{bad_id}/skip",
            json={"reason": "no", "client_request_id": "req-1"},
        )
        assert skip_resp.status_code == 400 and skip_resp.json()["code"] == "invalid_request"

        edit_resp = await http.post(
            f"/api/reviews/{bad_id}/edit",
            json={"new_text": "hi", "client_request_id": "req-1"},
        )
        assert edit_resp.status_code == 400 and edit_resp.json()["code"] == "invalid_request"

        nudge_resp = await http.post(
            f"/api/reviews/{bad_id}/nudge",
            json={"instruction": "shorter", "client_request_id": "req-1"},
        )
        assert nudge_resp.status_code == 400 and nudge_resp.json()["code"] == "invalid_request"

        confirm_resp = await http.post(
            f"/api/reviews/{bad_id}/confirm_posted",
            json={"reply_url": "https://x.com/me/status/1", "client_request_id": "req-1"},
        )
        assert confirm_resp.status_code == 400 and confirm_resp.json()["code"] == "invalid_request"


@pytest.mark.parametrize("bad_id", [
    "",
    "   ",
    "watch:founder:topic",
    "review/slash",
    "review?query",
    "review#hash",
    "review..up",
    "review\x00null",
    "review\nline",
])
def test_validate_review_workflow_id_rejects_unsafe_values(bad_id):
    resp = api.validate_review_workflow_id(bad_id)
    assert resp is not None
    assert resp.status_code == 400
    assert json.loads(resp.body)["code"] == "invalid_request"


@pytest.mark.asyncio
async def test_review_endpoints_allow_arbitrary_valid_review_ids(http, monkeypatch):
    seen = []

    class _Handle:
        async def query(self, name):
            return {"workflow_id": "test-review-1", "status": "researching", "in_progress": True, "evidence": None}

    class _Temporal:
        def get_workflow_handle(self, workflow_id):
            seen.append(workflow_id)
            return _Handle()

    monkeypatch.setattr(api, "temporal_client", _Temporal())

    async with http:
        resp = await http.get("/api/reviews/test-review-1")
        assert resp.status_code == 200
        assert seen == ["test-review-1"]


# ---------- 500 responses preserve cause detail for the local owner ----------


@pytest.mark.asyncio
async def test_start_watch_500_logs_and_returns_cause_detail(http, monkeypatch, caplog):
    class _FailingTemporal:
        async def start_workflow(self, *args, **kwargs):
            raise RuntimeError("temporal connection refused on 7233")

    monkeypatch.setattr(api, "temporal_client", _FailingTemporal())

    caplog.clear()
    with caplog.at_level(logging.ERROR):
        async with http:
            resp = await http.post("/api/watch/start", json=_watch_payload())

    assert resp.status_code == 500
    body = resp.json()
    assert body["code"] == "server_error"
    assert "temporal connection refused on 7233" in body["detail"]
    assert "temporal connection refused on 7233" in caplog.text


def test_review_error_response_500_logs_and_returns_cause_detail(caplog):
    cause_detail = "boom-detail-999"
    exc = WorkflowUpdateFailedError(RuntimeError(cause_detail))
    caplog.clear()
    with caplog.at_level(logging.ERROR):
        resp = api.review_error_response(exc, "Approve")

    assert resp.status_code == 500
    body = json.loads(resp.body)
    assert body["code"] == "server_error"
    assert cause_detail in body["detail"]
    assert cause_detail in caplog.text


# ---------- PlainBriefSuggester singleton reuse and shutdown close ----------


@pytest.mark.asyncio
async def test_plain_brief_suggester_is_reused_and_closed_on_shutdown(monkeypatch):
    created = []

    class _FakePlainSuggester:
        def __init__(self):
            self.closed = False
            suggester = self

            class _Client:
                async def close(self):
                    suggester.closed = True

            self.client = _Client()
            created.append(self)

    monkeypatch.setattr(api, "PlainBriefSuggester", _FakePlainSuggester)
    monkeypatch.setattr(api, "_plain_brief_suggester", None)
    monkeypatch.setenv("REPLY_AGENT_ADAPTER", "plain")
    get_settings.cache_clear()

    _, first = api.brief_suggestion_adapters()
    _, second = api.brief_suggestion_adapters()
    assert first is second
    assert len(created) == 1

    # Lifespan shutdown closes the cached client and clears the singleton
    async def fake_connect(host, namespace):
        return SimpleNamespace()

    monkeypatch.setattr(api.Client, "connect", fake_connect)
    monkeypatch.setattr(api, "init_db", lambda: False)
    async with api.lifespan(api.app):
        pass

    assert first.closed is True
    assert api._plain_brief_suggester is None


# ---------- GET /api/reviews filtering & ETag / If-None-Match ----------


@pytest.mark.asyncio
async def test_list_reviews_status_filtering_and_etag(http, sample_post):
    await _seed_card(sample_post, "review:test:pending-1", "pending")
    await _seed_card(sample_post, "review:test:approved-1", "approved")
    await _seed_card(sample_post, "review:test:skipped-1", "skipped")

    async with http:
        all_resp = await http.get("/api/reviews")
        assert all_resp.status_code == 200
        all_body = all_resp.json()
        assert all_body["count"] == 3
        assert {c["workflow_id"] for c in all_body["cards"]} == {
            "review:test:pending-1",
            "review:test:approved-1",
            "review:test:skipped-1",
        }
        etag = all_resp.headers.get("etag")
        assert etag and etag.startswith('"') and etag.endswith('"')

        # Unchanged -> 304 Not Modified (exact and weak ETag forms)
        not_mod = await http.get("/api/reviews", headers={"If-None-Match": etag})
        assert not_mod.status_code == 304
        assert not_mod.content == b""
        assert not_mod.headers.get("etag") == etag

        weak_not_mod = await http.get("/api/reviews", headers={"If-None-Match": f"W/{etag}"})
        assert weak_not_mod.status_code == 304

        # Filtered views
        active_resp = await http.get("/api/reviews?status=active")
        assert active_resp.status_code == 200
        assert active_resp.json()["count"] == 2
        assert {c["workflow_id"] for c in active_resp.json()["cards"]} == {
            "review:test:pending-1",
            "review:test:approved-1",
        }
        assert active_resp.headers.get("etag") != etag

        pending_resp = await http.get("/api/reviews?status=pending")
        assert pending_resp.status_code == 200
        assert [c["workflow_id"] for c in pending_resp.json()["cards"]] == ["review:test:pending-1"]

        skipped_resp = await http.get("/api/reviews?status=skipped")
        assert skipped_resp.status_code == 200
        assert [c["workflow_id"] for c in skipped_resp.json()["cards"]] == ["review:test:skipped-1"]

        # After a new card is stored, the previous ETag returns 200 with a new ETag
        await _seed_card(sample_post, "review:test:pending-2", "pending")
        updated = await http.get("/api/reviews", headers={"If-None-Match": etag})
        assert updated.status_code == 200
        assert updated.json()["count"] == 4
        assert updated.headers.get("etag") != etag


# ---------- Sync DB calls run off the event loop thread ----------


@pytest.mark.asyncio
async def test_sync_db_calls_run_in_worker_thread(http, monkeypatch):
    main_tid = threading.get_ident()
    observed = {}

    def spy_cards():
        observed["cards"] = threading.get_ident()
        return []

    def spy_budget():
        observed["budget"] = threading.get_ident()
        return {"date": "2026-11-29", "x_reads": 0}

    monkeypatch.setattr(api, "get_all_cards", spy_cards)
    monkeypatch.setattr(api, "get_today_budget", spy_budget)

    async with http:
        assert (await http.get("/api/reviews")).status_code == 200
        assert (await http.get("/api/budget")).status_code == 200

    assert observed["cards"] != main_tid
    assert observed["budget"] != main_tid
