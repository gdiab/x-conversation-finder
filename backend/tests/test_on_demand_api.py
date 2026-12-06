"""Tests for on-demand single-post review and one-shot topic search endpoints.

Covers:
- POST /api/reviews/start:
  - By X status URL and by numeric post ID -> stores post in SQLite, runs full
    text-free ReviewWorkflow on time-skipping Temporal server, creates pending
    card, verifies ZERO post text or author handle leaks into Temporal Event History
  - Duplicate call returns already_exists=True with 0 additional X lookups or budget spent
  - Race condition (WorkflowAlreadyStartedError) handled gracefully
  - Already-removed post returns 409 post_removed without calling X or starting workflow
  - Missing post (X returns None) returns 404 post_not_found and reconciles budget to 0
  - Budget exceeded (cap / kill switch) returns 429 budget_exceeded without calling X
  - Unbilled X errors release budget reservation; 5xx errors keep reservation
  - Invalid post_url_or_id returns 422 invalid_request
- POST /api/search/once:
  - Finds posts, applies global skipped accounts (query -from: + post-search filter),
    excludes already-removed posts, stores surviving posts, starts text-free
    ReviewWorkflows, produces pending cards, verifies ZERO post text/handle in
    Temporal Event History, verifies NO TopicWatch workflow is started
  - Second call deduplicates both running (pending) and completed (skipped) reviews
  - Budget exceeded returns 429 budget_exceeded without calling X
  - Unbilled X error releases reservation; 5xx keeps reservation
  - Invalid max_results returns 422 invalid_request
- Cached read-only HttpXClient singleton reuse and FastAPI lifespan shutdown cleanup
- Temporal disconnected returns 500 server_error without calling X

Synthetic posts and handles only.
"""

import base64
from datetime import datetime, timezone
import json
from types import SimpleNamespace
from typing import Dict, List, Optional

import httpx
import pytest
from temporalio.client import WorkflowHistory
from temporalio.exceptions import ApplicationError, WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from backend import api
from backend.activities.store_activities import (
    DeletePostTextInput,
    StoreCardInput,
    delete_post_text,
    store_card,
)
from backend.adapters import FakeClaimChecker, FakeReplyAgent, FakeXClient
from backend.budget import get_today_budget, set_kill_switch
from backend.config import get_settings
from backend.models import Author, Evidence, Post, ReviewCard
from backend.ports import SearchResult, XClientPort
from backend.skipped_accounts import add_skipped_accounts
from backend.tests.review_waits import wait_for_card_ready
from backend.worker import build_activities
from backend.workflows import ReviewWorkflow, TopicWatchWorkflow

# Unique synthetic markers used to verify zero leakage into Temporal Event History
MARKER = "quixotril"
HANDLE = "quixotril_dev"


def _make_post(
    post_id: str,
    *,
    text: str,
    username: str = HANDLE,
    name: str = f"Pat {MARKER}",
    followers: int = 8000,
) -> Post:
    return Post(
        id=post_id,
        text=text,
        author=Author(
            id=f"author-{post_id}",
            username=username,
            name=name,
            followers_count=followers,
            verified=False,
        ),
        created_at=datetime.now(timezone.utc).isoformat(),
        like_count=20,
        reply_count=4,
        repost_count=2,
        quote_count=1,
        conversation_id=post_id,
        reply_settings="everyone",
        url=f"https://x.com/{username}/status/{post_id}",
    )


class StubXClient(XClientPort):
    """Read-only synthetic X client with explicit lookup map, search tracking,
    and configurable error injection."""

    def __init__(
        self,
        posts: Optional[List[Post]] = None,
        *,
        lookup_error: Optional[Exception] = None,
        search_error: Optional[Exception] = None,
        ignore_exclusions_in_search: bool = False,
    ):
        self.posts: Dict[str, Post] = {p.id: p for p in (posts or [])}
        self.lookup_calls: List[str] = []
        self.search_calls: List[dict] = []
        self.lookup_error = lookup_error
        self.search_error = search_error
        self.ignore_exclusions_in_search = ignore_exclusions_in_search

    def billable_max_results(self, max_results: int) -> int:
        return max(10, min(max_results, 100))

    async def lookup_post(self, post_id: str) -> Optional[Post]:
        self.lookup_calls.append(post_id)
        if self.lookup_error is not None:
            raise self.lookup_error
        return self.posts.get(post_id)

    async def search_recent(
        self,
        query: str,
        since_id: Optional[str] = None,
        max_results: int = 10,
    ) -> SearchResult:
        self.search_calls.append(
            {"query": query, "since_id": since_id, "max_results": max_results}
        )
        if self.search_error is not None:
            raise self.search_error

        terms, excluded = [], set()
        for term in query.replace("(", " ").replace(")", " ").split():
            if term.lower().startswith("-from:"):
                excluded.add(term[len("-from:") :].lower())
            else:
                terms.append(term)

        # Ignore operator-only author thread followups cleanly
        if any(t.startswith(("conversation_id:", "in_reply_to_tweet_id:")) for t in terms):
            return SearchResult(posts=[], newest_id=since_id, billable_reads=0)

        matched = [
            p
            for p in self.posts.values()
            if not terms or any(t.lower() in p.text.lower() for t in terms)
        ]
        if not self.ignore_exclusions_in_search:
            matched = [p for p in matched if p.author.username.lower() not in excluded]
        matched.sort(key=lambda p: int(p.id), reverse=True)
        results = matched[:max_results]
        newest_id = results[0].id if results else since_id
        return SearchResult(posts=results, newest_id=newest_id, billable_reads=len(results))


def _review_payload(**overrides):
    data = {
        "post_url_or_id": "https://x.com/quixotril_dev/status/1001",
        "account": "founder_acct",
        "topic": "distributed systems",
        "product_brief": (
            "Our product helps developers build reliable distributed systems. "
            "Our product provides automatic failover and real-time monitoring. "
            "Our product guarantees strong consistency and reliability."
        ),
        "product_name": "Acme Relay",
        "product_aliases": ["Relay"],
        "key_features": ["automatic failover"],
        "product_url": "https://example.com/relay",
    }
    data.update(overrides)
    return data


def _search_payload(**overrides):
    data = {
        "account": "founder_acct",
        "topic": "distributed systems",
        "query": "reliability",
        "product_brief": (
            "Our product helps developers build reliable distributed systems. "
            "Our product provides automatic failover and real-time monitoring. "
            "Our product guarantees strong consistency and reliability."
        ),
        "product_name": "Acme Relay",
        "product_aliases": ["Relay"],
        "key_features": ["automatic failover"],
        "product_url": "https://example.com/relay",
    }
    data.update(overrides)
    return data


def _decoded_strings(value):
    """Every string in a Temporal history JSON, with base64 payload data decoded."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "data" and isinstance(item, str):
                try:
                    yield base64.b64decode(item).decode("utf-8", "replace")
                except ValueError:
                    pass
            yield from _decoded_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _decoded_strings(item)
    elif isinstance(value, str):
        yield value


def _assert_history_has_no_marker(history: WorkflowHistory, marker: str = MARKER) -> None:
    data = json.loads(history.to_json())
    assert data["events"], "Expected non-empty Temporal history"
    for text in _decoded_strings(data):
        assert marker.lower() not in text.lower(), f"Marker leaked into Temporal history: {text[:200]}"


@pytest.fixture
def http():
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api.app),
        base_url="http://localhost:8000",
    )


# ---------- POST /api/reviews/start ----------


@pytest.mark.asyncio
async def test_start_review_by_url_and_id_runs_text_free_workflow_and_deduplicates(monkeypatch):
    monkeypatch.setenv("X_CLIENT_ADAPTER", "fake")
    monkeypatch.setenv("CONFIDENCE_THRESHOLD", "0.5")
    get_settings.cache_clear()

    post_url = _make_post(
        "1001",
        text=(
            f"Struggling with distributed systems reliability in {MARKER} clusters. "
            "How do you folks handle eventual consistency?"
        ),
        username=HANDLE,
    )
    post_id_only = _make_post(
        "1002",
        text=(
            f"Looking for better reliability monitoring for {MARKER} services. "
            "How do you handle failover and monitoring?"
        ),
        username="quixotril_ops",
    )
    x_client = StubXClient([post_url, post_id_only])
    monkeypatch.setattr(api, "on_demand_x_client", lambda: x_client)

    async with await WorkflowEnvironment.start_time_skipping() as env:
        monkeypatch.setattr(api, "temporal_client", env.client)
        async with Worker(
            env.client,
            task_queue="x-conversation-finder",
            workflows=[TopicWatchWorkflow, ReviewWorkflow],
            activities=build_activities(x_client, FakeReplyAgent(), FakeClaimChecker()),
        ):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=api.app),
                base_url="http://localhost:8000",
            ) as client:
                # 1. Start by full X status URL (with query params)
                resp1 = await client.post(
                    "/api/reviews/start",
                    json=_review_payload(
                        post_url_or_id=f"  https://x.com/{HANDLE}/status/1001?s=20  "
                    ),
                )
                assert resp1.status_code == 200
                body1 = resp1.json()
                assert body1["workflow_id"] == "review:founder_acct:1001"
                assert body1["post_id"] == "1001"
                assert body1["already_exists"] is False
                assert body1["cost_usd"] == pytest.approx(0.005)
                assert x_client.lookup_calls == ["1001"]

                handle1 = env.client.get_workflow_handle("review:founder_acct:1001")
                card1 = await wait_for_card_ready(handle1)
                assert card1["status"] == "pending"
                assert MARKER in card1["post"]["text"]
                assert card1["post"]["author"]["username"] == HANDLE

                # Verify ZERO post text or handle in Temporal Event History
                history1 = await handle1.fetch_history()
                _assert_history_has_no_marker(history1, MARKER)
                _assert_history_has_no_marker(history1, HANDLE)

                # 2. Start by bare numeric post ID
                resp2 = await client.post(
                    "/api/reviews/start",
                    json=_review_payload(post_url_or_id="1002"),
                )
                assert resp2.status_code == 200
                body2 = resp2.json()
                assert body2["workflow_id"] == "review:founder_acct:1002"
                assert body2["post_id"] == "1002"
                assert body2["already_exists"] is False
                assert body2["cost_usd"] == pytest.approx(0.005)
                assert x_client.lookup_calls == ["1001", "1002"]

                handle2 = env.client.get_workflow_handle("review:founder_acct:1002")
                card2 = await wait_for_card_ready(handle2)
                assert card2["status"] == "pending"
                assert MARKER in card2["post"]["text"]

                history2 = await handle2.fetch_history()
                _assert_history_has_no_marker(history2, MARKER)
                _assert_history_has_no_marker(history2, "quixotril_ops")

                # 3. Duplicate call must NOT spend another X lookup or budget read
                budget_before_dup = get_today_budget()
                dup_resp = await client.post(
                    "/api/reviews/start",
                    json=_review_payload(post_url_or_id="1001"),
                )
                assert dup_resp.status_code == 200
                dup_body = dup_resp.json()
                assert dup_body["workflow_id"] == "review:founder_acct:1001"
                assert dup_body["post_id"] == "1001"
                assert dup_body["already_exists"] is True
                assert dup_body["cost_usd"] == 0.0
                assert x_client.lookup_calls == ["1001", "1002"]
                assert get_today_budget()["x_reads"] == budget_before_dup["x_reads"]


@pytest.mark.asyncio
async def test_start_review_race_workflow_already_started_handled_gracefully(http, monkeypatch):
    post = _make_post("2001", text="Struggling with reliability questions.")
    x_client = StubXClient([post])
    monkeypatch.setattr(api, "on_demand_x_client", lambda: x_client)

    class _MissingDescribeHandle:
        async def describe(self):
            raise RPCError("not found", RPCStatusCode.NOT_FOUND, b"")

    class _RacingTemporal:
        def get_workflow_handle(self, workflow_id):
            return _MissingDescribeHandle()

        async def start_workflow(self, *args, **kwargs):
            raise WorkflowAlreadyStartedError(kwargs["id"], "Review")

    monkeypatch.setattr(api, "temporal_client", _RacingTemporal())

    async with http:
        resp = await http.post("/api/reviews/start", json=_review_payload(post_url_or_id="2001"))

    assert resp.status_code == 200
    body = resp.json()
    assert body["workflow_id"] == "review:founder_acct:2001"
    assert body["post_id"] == "2001"
    assert body["already_exists"] is True
    assert body["cost_usd"] == pytest.approx(0.005)


@pytest.mark.asyncio
async def test_start_review_removed_post_returns_409_without_fetching_or_starting(http, monkeypatch):
    # Seed and delete post text to record removal in SQLite
    removed_post = _make_post("3001", text="Original post before deletion.")
    card = ReviewCard(
        workflow_id="review:other_acct:3001",
        post=removed_post,
        evidence=Evidence(
            post_id="3001",
            matched_topic="reliability",
            why_it_fits="Synthetic",
            confidence_score=0.8,
            confidence_inputs={},
            founder_materials=[],
            draft=None,
        ),
        status="pending",
        created_at=datetime.now(timezone.utc).isoformat(),
        updated_at=datetime.now(timezone.utc).isoformat(),
    )
    await store_card(StoreCardInput(card=card, idempotency_key="seed:3001"))
    await delete_post_text(
        DeletePostTextInput(
            workflow_id="review:other_acct:3001",
            post_id="3001",
            idempotency_key="del:3001",
        )
    )

    x_client = StubXClient([removed_post])
    monkeypatch.setattr(api, "on_demand_x_client", lambda: x_client)

    class _FailIfCalledTemporal:
        def get_workflow_handle(self, workflow_id):
            raise AssertionError("Temporal should not be called for a removed post")

        async def start_workflow(self, *args, **kwargs):
            raise AssertionError("Temporal should not be called for a removed post")

    monkeypatch.setattr(api, "temporal_client", _FailIfCalledTemporal())

    async with http:
        resp = await http.post("/api/reviews/start", json=_review_payload(post_url_or_id="3001"))

    assert resp.status_code == 409
    assert resp.json()["code"] == "post_removed"
    assert x_client.lookup_calls == []
    assert get_today_budget()["x_reads"] == 0


@pytest.mark.asyncio
async def test_start_review_missing_post_returns_404_and_reconciles_to_zero_reads(http, monkeypatch):
    x_client = StubXClient([])
    monkeypatch.setattr(api, "on_demand_x_client", lambda: x_client)

    class _MissingHandle:
        async def describe(self):
            raise RPCError("not found", RPCStatusCode.NOT_FOUND, b"")

    class _Temporal:
        def get_workflow_handle(self, workflow_id):
            return _MissingHandle()

        async def start_workflow(self, *args, **kwargs):
            raise AssertionError("Workflow should not be started for a missing post")

    monkeypatch.setattr(api, "temporal_client", _Temporal())

    async with http:
        resp = await http.post("/api/reviews/start", json=_review_payload(post_url_or_id="999999"))

    assert resp.status_code == 404
    assert resp.json()["code"] == "post_not_found"
    assert x_client.lookup_calls == ["999999"]
    budget = get_today_budget()
    assert budget["x_reads"] == 0
    assert budget["x_cost_usd"] == 0.0


@pytest.mark.asyncio
async def test_start_review_budget_exceeded_returns_429_without_x_call(http, monkeypatch):
    set_kill_switch(True)
    x_client = StubXClient([_make_post("4001", text="Reliability question.")])
    monkeypatch.setattr(api, "on_demand_x_client", lambda: x_client)

    class _MissingHandle:
        async def describe(self):
            raise RPCError("not found", RPCStatusCode.NOT_FOUND, b"")

    class _Temporal:
        def get_workflow_handle(self, workflow_id):
            return _MissingHandle()

    monkeypatch.setattr(api, "temporal_client", _Temporal())

    async with http:
        resp = await http.post("/api/reviews/start", json=_review_payload(post_url_or_id="4001"))

    assert resp.status_code == 429
    assert resp.json()["code"] == "budget_exceeded"
    assert x_client.lookup_calls == []


@pytest.mark.asyncio
async def test_start_review_x_error_budget_release_and_keep(http, monkeypatch):
    class _MissingHandle:
        async def describe(self):
            raise RPCError("not found", RPCStatusCode.NOT_FOUND, b"")

    class _Temporal:
        def get_workflow_handle(self, workflow_id):
            return _MissingHandle()

    monkeypatch.setattr(api, "temporal_client", _Temporal())

    # 1. Unbilled error (429 RateLimitError) -> releases reservation
    rate_limited_x = StubXClient(
        [],
        lookup_error=ApplicationError("X API rate limited", type="RateLimitError"),
    )
    monkeypatch.setattr(api, "on_demand_x_client", lambda: rate_limited_x)

    async with http:
        r1 = await http.post("/api/reviews/start", json=_review_payload(post_url_or_id="5001"))
        assert r1.status_code == 503
        assert r1.json()["code"] == "rate_limited"
        assert get_today_budget()["x_reads"] == 0

        # 2. Possibly-billed error (500 HTTPStatusError) -> keeps reservation counted
        req = httpx.Request("GET", "https://api.twitter.com/2/tweets/5002")
        res = httpx.Response(500, request=req)
        server_err_x = StubXClient(
            [],
            lookup_error=httpx.HTTPStatusError("500", request=req, response=res),
        )
        monkeypatch.setattr(api, "on_demand_x_client", lambda: server_err_x)

        r2 = await http.post("/api/reviews/start", json=_review_payload(post_url_or_id="5002"))
        assert r2.status_code == 502
        assert r2.json()["code"] == "x_api_error"
        assert get_today_budget()["x_reads"] == 1


@pytest.mark.parametrize(
    "bad_post_ref",
    [
        "",
        "   ",
        "not-a-post-id",
        "123abc",
        "-1001",
        "http://x.com/alice/status/1001",
        "https://example.com/alice/status/1001",
        "https://x.com/alice/status/notnumeric",
        "https://x.com/alice/1001",
        "1001\n1002",
    ],
)
@pytest.mark.asyncio
async def test_start_review_invalid_post_url_or_id_returns_422(http, bad_post_ref):
    async with http:
        resp = await http.post(
            "/api/reviews/start",
            json=_review_payload(post_url_or_id=bad_post_ref),
        )
    assert resp.status_code == 422
    assert resp.json()["code"] == "invalid_request"


# ---------- POST /api/search/once ----------


@pytest.mark.asyncio
async def test_search_once_skips_accounts_and_removed_starts_text_free_reviews_and_deduplicates(
    monkeypatch,
):
    monkeypatch.setenv("X_CLIENT_ADAPTER", "fake")
    monkeypatch.setenv("CONFIDENCE_THRESHOLD", "0.5")
    get_settings.cache_clear()

    # Global skipped accounts
    add_skipped_accounts(["skipped_bot"])

    good_post_1 = _make_post(
        "6001",
        text=(
            f"Struggling with distributed systems reliability in {MARKER} clusters. "
            "How do you handle failover?"
        ),
        username=HANDLE,
    )
    good_post_2 = _make_post(
        "6002",
        text=(
            f"Looking for recommendations on reliability monitoring for {MARKER}. "
            "How do you handle consistency and monitoring?"
        ),
        username="quixotril_sre",
    )
    # Low-confidence post that will complete as skipped quickly (tests deduplication of completed workflows too)
    low_conf_post = _make_post(
        "6003",
        text=f"reliability {MARKER}",
        username="quixotril_brief",
        followers=10,
    )
    skipped_author_post = _make_post(
        "6004",
        text="Struggling with distributed systems reliability and failover.",
        username="skipped_bot",
    )
    removed_post = _make_post(
        "6005",
        text="Struggling with distributed systems reliability before deletion.",
        username="deleted_user",
    )

    # Record removal of 6005 in SQLite beforehand
    removed_card = ReviewCard(
        workflow_id="review:other_acct:6005",
        post=removed_post,
        evidence=Evidence(
            post_id="6005",
            matched_topic="reliability",
            why_it_fits="Synthetic",
            confidence_score=0.8,
            confidence_inputs={},
            founder_materials=[],
            draft=None,
        ),
        status="pending",
        created_at=datetime.now(timezone.utc).isoformat(),
        updated_at=datetime.now(timezone.utc).isoformat(),
    )
    await store_card(StoreCardInput(card=removed_card, idempotency_key="seed:6005"))
    await delete_post_text(
        DeletePostTextInput(
            workflow_id="review:other_acct:6005",
            post_id="6005",
            idempotency_key="del:6005",
        )
    )

    # Simulate an X client that returns even the skipped author (tests post-search drop_skipped_authors too)
    x_client = StubXClient(
        [good_post_1, good_post_2, low_conf_post, skipped_author_post, removed_post],
        ignore_exclusions_in_search=True,
    )
    monkeypatch.setattr(api, "on_demand_x_client", lambda: x_client)

    async with await WorkflowEnvironment.start_time_skipping() as env:
        started_calls = []
        original_start_workflow = env.client.start_workflow

        async def _spy_start_workflow(workflow, *args, **kwargs):
            started_calls.append((workflow, kwargs.get("id")))
            return await original_start_workflow(workflow, *args, **kwargs)

        monkeypatch.setattr(env.client, "start_workflow", _spy_start_workflow)
        monkeypatch.setattr(api, "temporal_client", env.client)
        async with Worker(
            env.client,
            task_queue="x-conversation-finder",
            workflows=[TopicWatchWorkflow, ReviewWorkflow],
            activities=build_activities(x_client, FakeReplyAgent(), FakeClaimChecker()),
        ):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=api.app),
                base_url="http://localhost:8000",
            ) as client:
                resp = await client.post(
                    "/api/search/once",
                    json=_search_payload(max_results=10),
                )
                assert resp.status_code == 200
                body = resp.json()

                # Query passed to X must include -from:skipped_bot
                assert len(x_client.search_calls) >= 1
                assert "-from:skipped_bot" in x_client.search_calls[0]["query"]

                # Only surviving non-skipped, non-removed posts become Review workflows
                assert body["found_count"] == 3
                assert body["started_workflow_ids"] == [
                    "review:founder_acct:6003",
                    "review:founder_acct:6002",
                    "review:founder_acct:6001",
                ]
                assert body["already_existing_workflow_ids"] == []
                # X returned and billed all 5 posts in result.billable_reads
                assert body["cost_usd"] == pytest.approx(5 * 0.005)

                # Wait for pending cards to be produced by the text-free ReviewWorkflows
                for wf_id in ("review:founder_acct:6001", "review:founder_acct:6002"):
                    handle = env.client.get_workflow_handle(wf_id)
                    card = await wait_for_card_ready(handle)
                    assert card["status"] == "pending"
                    assert MARKER in card["post"]["text"]
                    history = await handle.fetch_history()
                    _assert_history_has_no_marker(history, MARKER)

                # Also wait for 6003 to finish (pending or skipped)
                await wait_for_card_ready(env.client.get_workflow_handle("review:founder_acct:6003"))

                # Verify NO TopicWatch workflow was started (every started workflow is ReviewWorkflow)
                assert started_calls
                assert all(wf is ReviewWorkflow.run for wf, _ in started_calls)
                assert all(wf_id.startswith("review:") for _, wf_id in started_calls)
                with pytest.raises(RPCError) as watch_exc:
                    await env.client.get_workflow_handle(
                        "watch:founder_acct:distributed systems"
                    ).describe()
                assert watch_exc.value.status == RPCStatusCode.NOT_FOUND

                # Verify skipped_bot and removed 6005 never got workflows
                for excluded_id in ("review:founder_acct:6004", "review:founder_acct:6005"):
                    with pytest.raises(RPCError) as exc_info:
                        await env.client.get_workflow_handle(excluded_id).describe()
                    assert exc_info.value.status == RPCStatusCode.NOT_FOUND

                # Second identical search deduplicates all 3 workflows
                resp2 = await client.post(
                    "/api/search/once",
                    json=_search_payload(max_results=10),
                )
                assert resp2.status_code == 200
                body2 = resp2.json()
                assert body2["found_count"] == 3
                assert body2["started_workflow_ids"] == []
                assert body2["already_existing_workflow_ids"] == [
                    "review:founder_acct:6003",
                    "review:founder_acct:6002",
                    "review:founder_acct:6001",
                ]


@pytest.mark.asyncio
async def test_search_once_budget_exceeded_returns_429_without_x_call(http, monkeypatch):
    monkeypatch.setenv("DAILY_POST_READ_CAP", "5")
    get_settings.cache_clear()

    x_client = StubXClient([_make_post("7001", text="Reliability test.")])
    monkeypatch.setattr(api, "on_demand_x_client", lambda: x_client)
    monkeypatch.setattr(api, "temporal_client", SimpleNamespace())

    # billable_max_results(10) = 10 > cap 5 -> BudgetExceeded
    async with http:
        resp = await http.post("/api/search/once", json=_search_payload(max_results=10))

    assert resp.status_code == 429
    assert resp.json()["code"] == "budget_exceeded"
    assert x_client.search_calls == []


@pytest.mark.asyncio
async def test_search_once_x_error_releases_unbilled_and_keeps_billed(http, monkeypatch):
    monkeypatch.setattr(api, "temporal_client", SimpleNamespace())

    # Unbilled error (ConnectError) -> reservation released to 0
    connect_err_x = StubXClient([], search_error=httpx.ConnectError("dns failed"))
    monkeypatch.setattr(api, "on_demand_x_client", lambda: connect_err_x)

    async with http:
        r1 = await http.post("/api/search/once", json=_search_payload(max_results=10))
        assert r1.status_code == 502
        assert r1.json()["code"] == "x_api_error"
        assert get_today_budget()["x_reads"] == 0

        # Possibly-billed error (503 HTTPStatusError) -> reservation kept (10 reads)
        req = httpx.Request("GET", "https://api.twitter.com/2/tweets/search/recent")
        res = httpx.Response(503, request=req)
        outage_x = StubXClient(
            [],
            search_error=httpx.HTTPStatusError("503", request=req, response=res),
        )
        monkeypatch.setattr(api, "on_demand_x_client", lambda: outage_x)

        r2 = await http.post("/api/search/once", json=_search_payload(max_results=10))
        assert r2.status_code == 502
        assert r2.json()["code"] == "x_api_error"
        assert get_today_budget()["x_reads"] == 10


@pytest.mark.parametrize("bad_max", [0, -1, 101])
@pytest.mark.asyncio
async def test_search_once_invalid_max_results_returns_422(http, bad_max):
    async with http:
        resp = await http.post("/api/search/once", json=_search_payload(max_results=bad_max))
    assert resp.status_code == 422
    assert resp.json()["code"] == "invalid_request"


# ---------- Cached read-only X client singleton + lifespan cleanup ----------


@pytest.mark.asyncio
async def test_on_demand_http_x_client_is_reused_and_closed_on_shutdown(monkeypatch):
    created = []

    class _FakeHttpXClient:
        def __init__(self, bearer_token: str):
            self.bearer_token = bearer_token
            self.closed = False
            created.append(self)

        async def aclose(self):
            self.closed = True

    monkeypatch.setattr(api, "HttpXClient", _FakeHttpXClient)
    monkeypatch.setattr(api, "_http_x_client", None)
    monkeypatch.setenv("X_CLIENT_ADAPTER", "real")
    monkeypatch.setenv("X_BEARER_TOKEN", "synthetic-test-token")
    get_settings.cache_clear()

    first = api.on_demand_x_client()
    second = api.on_demand_x_client()
    assert first is second
    assert len(created) == 1
    assert first.bearer_token == "synthetic-test-token"

    # Lifespan shutdown closes the cached client and clears the singleton
    async def fake_connect(host, namespace):
        return SimpleNamespace()

    monkeypatch.setattr(api.Client, "connect", fake_connect)
    monkeypatch.setattr(api, "init_db", lambda: False)
    async with api.lifespan(api.app):
        pass

    assert first.closed is True
    assert api._http_x_client is None


@pytest.mark.asyncio
async def test_on_demand_x_client_returns_fake_when_adapter_not_real(monkeypatch):
    monkeypatch.setenv("X_CLIENT_ADAPTER", "fake")
    get_settings.cache_clear()
    client = api.on_demand_x_client()
    assert isinstance(client, FakeXClient)


# ---------- Temporal disconnected ----------


@pytest.mark.asyncio
async def test_on_demand_endpoints_return_500_when_temporal_disconnected(http, monkeypatch):
    monkeypatch.setattr(api, "temporal_client", None)
    x_client = StubXClient([])
    monkeypatch.setattr(api, "on_demand_x_client", lambda: x_client)

    async with http:
        r1 = await http.post("/api/reviews/start", json=_review_payload(post_url_or_id="1001"))
        assert r1.status_code == 500
        assert r1.json()["code"] == "server_error"

        r2 = await http.post("/api/search/once", json=_search_payload())
        assert r2.status_code == 500
        assert r2.json()["code"] == "server_error"

    assert x_client.lookup_calls == []
    assert x_client.search_calls == []
