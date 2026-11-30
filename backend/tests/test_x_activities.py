
"""Tests for X activities."""

import pytest


@pytest.mark.asyncio
async def test_search_recent_http_adapter_rejects_sub_floor_poll():
    """Item 3: HTTP adapter rejects sub-1h poll interval with non-retryable error."""
    from backend.activities.x_activities import XActivities, SearchRecentInput
    from backend.adapters.http_x_client import HttpXClient
    from temporalio.exceptions import ApplicationError
    
    # Create HTTP client (will fail if no bearer token, but validation happens first)
    http_client = HttpXClient("test_bearer_token")
    x_activities = XActivities(http_client)
    
    # Try to search with sub-1h poll interval
    input_data = SearchRecentInput(
        query="test",
        max_results=10,
        idempotency_key="test_sub_floor",
        poll_interval_hours=0,  # Sub-floor
    )
    
    # Should raise non-retryable ApplicationError
    with pytest.raises(ApplicationError) as exc_info:
        await x_activities.search_recent(input_data)
    
    assert exc_info.value.non_retryable
    assert "HTTP X adapter requires poll interval >= 1h" in str(exc_info.value)


@pytest.mark.asyncio
async def test_search_recent_negative_poll_interval_rejected():
    """Item 3: Negative poll interval rejected regardless of adapter."""
    from backend.activities.x_activities import XActivities, SearchRecentInput
    from backend.adapters.fake_x_client import FakeXClient
    from temporalio.exceptions import ApplicationError
    
    fake_client = FakeXClient()
    x_activities = XActivities(fake_client)
    
    # Try to search with negative poll interval
    input_data = SearchRecentInput(
        query="test",
        max_results=10,
        idempotency_key="test_negative",
        poll_interval_hours=-1,  # Negative
    )
    
    # Should raise non-retryable ApplicationError
    with pytest.raises(ApplicationError) as exc_info:
        await x_activities.search_recent(input_data)
    
    assert exc_info.value.non_retryable
    assert "Poll interval cannot be negative" in str(exc_info.value)


@pytest.mark.asyncio
async def test_search_recent_fake_adapter_allows_zero_poll():
    """Item 3: Fake adapter allows 0h poll interval (validation passes)."""
    from backend.activities.x_activities import XActivities, SearchRecentInput
    from backend.adapters.fake_x_client import FakeXClient
    from temporalio.exceptions import ApplicationError
    
    fake_client = FakeXClient()
    x_activities = XActivities(fake_client)
    
    # Search with 0h poll interval (allowed with fake)
    input_data = SearchRecentInput(
        query="reliability",
        max_results=10,
        idempotency_key="test_zero_poll",
        poll_interval_hours=0,  # Allowed with fake
    )
    
    # Validation should pass (won't execute full activity without proper context)
    # The validation logic checks adapter type before activity.info() is called
    try:
        # This will fail on activity.info() but we're testing validation passes first
        await x_activities.search_recent(input_data)
    except RuntimeError as e:
        # Expected: not in activity context (means validation passed)
        assert "Not in activity context" in str(e)


@pytest.mark.asyncio
async def test_check_followup_uses_explicit_conversation_id_and_filters_thread():
    """When conversation_id differs from reply_post_id, check_followup queries the thread (X's
    maximum page, newer than the founder's reply) and keeps only the direct replies to that reply."""
    import dataclasses
    from temporalio.testing import ActivityEnvironment
    from backend.activities.x_activities import CheckFollowupInput, XActivities
    from backend.models import Author, Post
    from backend.ports import SearchResult, XClientPort

    calls = []

    def _post(pid: str, conv_id: str, replied_to_id=None) -> Post:
        return Post(
            id=pid,
            text=f"Post {pid}",
            author=Author(id=f"u_{pid}", username=f"user_{pid}", name=f"User {pid}", followers_count=10),
            created_at="2026-11-29T00:00:00Z",
            like_count=0,
            reply_count=0,
            repost_count=0,
            quote_count=0,
            conversation_id=conv_id,
            replied_to_id=replied_to_id,
        )

    class StubXClient(XClientPort):
        async def search_recent(self, query, since_id=None, max_results=10):
            calls.append((query, since_id, max_results))
            # The thread: root, a reply to it, the founder's reply to the
            # target 2000, a reply to the founder's reply (the follow-up), and
            # newer posts elsewhere in the thread that are not follow-ups
            returned = [
                _post("1000", "1000"),
                _post("2500", "1000", replied_to_id="1000"),
                _post("3000", "1000", replied_to_id="2000"),
                _post("4000", "1000", replied_to_id="3000"),
                _post("4100", "1000", replied_to_id="2500"),
                _post("4200", "1000", replied_to_id="4000"),
            ]
            return SearchResult(posts=returned, newest_id="4200", billable_reads=6)

        async def lookup_post(self, post_id):
            return None

    env = ActivityEnvironment()
    env.info = dataclasses.replace(
        env.info, workflow_id="review:test:conv", workflow_run_id="run-1", activity_id="1", attempt=1
    )
    x_activities = XActivities(StubXClient())
    replies = await env.run(
        x_activities.check_followup,
        CheckFollowupInput(reply_post_id="3000", idempotency_key="k", conversation_id="1000"),
    )

    assert calls == [("conversation_id:1000", "3000", 100)]
    assert [p.id for p in replies] == ["4000"]


@pytest.mark.asyncio
async def test_check_followup_http_client_reads_conversation_id_from_stored_card(monkeypatch):
    """On real HttpXClient with conversation_id=None, check_followup resolves the thread conversation_id from review_cards."""
    import dataclasses
    import httpx
    from temporalio.testing import ActivityEnvironment
    from backend.activities.x_activities import CheckFollowupInput, XActivities
    from backend.adapters.http_x_client import HttpXClient
    from backend.database import ReviewCardDB, get_db

    workflow_id = "review:test:http_followup_conv"
    db = get_db()
    try:
        db.merge(
            ReviewCardDB(
                workflow_id=workflow_id,
                post_data={"id": "2000", "conversation_id": "1000", "text": "Target reply"},
                evidence_data={},
                status="approved",
                created_at="2026-11-29T00:00:00Z",
                updated_at="2026-11-29T00:00:00Z",
            )
        )
        db.commit()
    finally:
        db.close()

    seen_params = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_params.append(dict(request.url.params))
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "3000",
                        "text": "Founder reply",
                        "author_id": "a_founder",
                        "created_at": "2026-11-29T00:01:00Z",
                        "conversation_id": "1000",
                        "referenced_tweets": [{"type": "replied_to", "id": "2000"}],
                    },
                    {
                        "id": "4005",
                        "text": "Follow-up question!",
                        "author_id": "a_user",
                        "created_at": "2026-11-29T00:02:00Z",
                        "conversation_id": "1000",
                        "referenced_tweets": [{"type": "replied_to", "id": "3000"}],
                    },
                    {
                        "id": "4006",
                        "text": "Someone else's reply to the target",
                        "author_id": "a_user",
                        "created_at": "2026-11-29T00:03:00Z",
                        "conversation_id": "1000",
                        "referenced_tweets": [{"type": "replied_to", "id": "2000"}],
                    },
                ],
                "includes": {
                    "users": [
                        {"id": "a_founder", "username": "founder", "name": "Founder"},
                        {"id": "a_user", "username": "alice", "name": "Alice"},
                    ]
                },
            },
            request=request,
        )

    http_client = HttpXClient("synthetic-token", client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    x_activities = XActivities(http_client)
    env = ActivityEnvironment()
    env.info = dataclasses.replace(
        env.info, workflow_id=workflow_id, workflow_run_id="run-1", activity_id="2", attempt=1
    )

    try:
        replies = await env.run(
            x_activities.check_followup,
            CheckFollowupInput(reply_post_id="3000", idempotency_key="k"),
        )
    finally:
        await http_client._client.aclose()

    assert seen_params[0]["query"] == "conversation_id:1000"
    assert seen_params[0]["since_id"] == "3000"
    assert seen_params[0]["max_results"] == "100"
    assert "referenced_tweets" in seen_params[0]["tweet.fields"].split(",")
    assert [p.id for p in replies] == ["4005"]


@pytest.mark.asyncio
async def test_x_activities_to_thread_preserves_attempt_for_budget_reservations():
    """Offloading DB calls via asyncio.to_thread explicitly passes attempt=info.attempt across retries."""
    import dataclasses
    from temporalio.testing import ActivityEnvironment
    from backend.activities.x_activities import LookupPostInput, XActivities
    from backend.adapters.fake_x_client import FakeXClient
    from backend.database import BudgetReservationDB, get_db

    x_activities = XActivities(FakeXClient())
    for attempt in (1, 2):
        env = ActivityEnvironment()
        env.info = dataclasses.replace(
            env.info,
            workflow_id="review:test:attempt_thread",
            workflow_run_id="run-thread-1",
            activity_id="9",
            attempt=attempt,
        )
        post = await env.run(
            x_activities.lookup_post,
            LookupPostInput(post_id="1001", idempotency_key="k"),
        )
        assert post is not None and post.id == "1001"

    db = get_db()
    try:
        keys = sorted(
            r.reservation_key
            for r in db.query(BudgetReservationDB)
            .filter(BudgetReservationDB.workflow_id == "review:test:attempt_thread")
            .all()
        )
    finally:
        db.close()

    assert len(keys) == 2
    assert any(":a1:" in k for k in keys)
    assert any(":a2:" in k for k in keys)
