"""Tests for the zero-dependency stdio MCP server (`backend/mcp_server.py`).

Drives `McpServer` and `serve_stdio` against the real FastAPI app via
Starlette's `TestClient` with fake adapters and synthetic data only.
"""

from datetime import datetime, timezone
import io
import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
import uuid

import httpx
import pytest
from fastapi.testclient import TestClient
from temporalio.client import WorkflowExecutionStatus

from backend import api
from backend.activities.store_activities import (
    DeletePostTextInput,
    StoreCardInput,
    delete_post_text,
    store_card,
)
from backend.adapters.fake_brief_suggester import FakeBriefSuggester
from backend.adapters.fake_page_fetcher import FakePageFetcher
from backend.mcp_server import (
    DEFAULT_PROTOCOL_VERSION,
    ERR_INVALID_PARAMS,
    ERR_INVALID_REQUEST,
    ERR_METHOD_NOT_FOUND,
    ERR_PARSE,
    McpServer,
    main as mcp_main,
    serve_stdio,
)
from backend.models import Author, ClaimGateResult, Draft, Evidence, Post, ReviewCard

EXPECTED_BASE_TOOLS = {
    "xcf_health",
    "xcf_budget",
    "xcf_list_watches",
    "xcf_get_watch",
    "xcf_start_watch",
    "xcf_stop_watch",
    "xcf_start_review",
    "xcf_search_once",
    "xcf_list_reviews",
    "xcf_get_review",
    "xcf_edit_review",
    "xcf_nudge_review",
    "xcf_skip_review",
    "xcf_get_reply_intent",
    "xcf_list_skipped_accounts",
    "xcf_add_skipped_accounts",
    "xcf_remove_skipped_account",
    "xcf_suggest_brief",
    "xcf_brief_suggestion_cost",
}
APPROVE_TOOLS = {"xcf_approve_review", "xcf_confirm_posted"}


@pytest.fixture
def test_client():
    return TestClient(api.app, base_url="http://localhost:8000")


def _rpc(server: McpServer, method: str, params=None, req_id=1):
    msg = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        msg["params"] = params
    return server.handle_message(msg)


def _call_tool(server: McpServer, name: str, arguments=None, req_id=1):
    params = {"name": name}
    if arguments is not None:
        params["arguments"] = arguments
    resp = _rpc(server, "tools/call", params=params, req_id=req_id)
    assert "result" in resp, f"Expected tool result, got error: {resp}"
    result = resp["result"]
    assert isinstance(result["content"], list) and len(result["content"]) == 1
    assert result["content"][0]["type"] == "text"
    parsed = json.loads(result["content"][0]["text"])
    return result["isError"], parsed


def _make_post(post_id: str, username: str = "dev_alice") -> Post:
    return Post(
        id=post_id,
        text=f"Synthetic question about webhook retries ({post_id}).",
        author=Author(
            id=f"author-{post_id}",
            username=username,
            name="Alice Dev",
            followers_count=2500,
            verified=False,
        ),
        created_at="2026-11-29T12:00:00+00:00",
        like_count=15,
        reply_count=2,
        repost_count=1,
        quote_count=0,
        conversation_id=post_id,
        url=f"https://x.com/{username}/status/{post_id}",
    )


async def _seed_card(
    workflow_id: str,
    post: Post,
    *,
    status: str = "pending",
    matched_topic: str = "webhook retries",
    confidence: float = 0.85,
    draft_text: str = "Try idempotency keys. https://example.com/relay",
    edited_text_gate_state: str | None = None,
) -> None:
    card = ReviewCard(
        workflow_id=workflow_id,
        post=post,
        evidence=Evidence(
            post_id=post.id,
            matched_topic=matched_topic,
            why_it_fits="Synthetic fit",
            confidence_score=confidence,
            confidence_inputs={},
            founder_materials=[],
            draft=Draft(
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
            ),
            skip_reason=None,
        ),
        status=status,
        created_at="2026-11-29T12:00:00+00:00",
        updated_at="2026-11-29T12:00:00+00:00",
        edited_text_gate_state=edited_text_gate_state,
    )
    await store_card(StoreCardInput(card=card, idempotency_key=f"seed:{workflow_id}"))


def test_stdio_protocol_lifecycle_and_errors(test_client):
    server = McpServer(client=test_client, allow_approve=False)

    lines = [
        # Echo client protocolVersion
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05", "clientInfo": {"name": "test"}},
            }
        ),
        # Default protocolVersion when omitted
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "initialize"}),
        # Notification -> MUST produce no response
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
        # Blank line -> ignored
        "   ",
        # Ping
        json.dumps({"jsonrpc": "2.0", "id": "p-1", "method": "ping"}),
        # Invalid JSON -> -32700
        "{not valid json",
        # Invalid request (non-object) -> -32600
        json.dumps([1, 2, 3]),
        # Invalid request (bad jsonrpc version) -> -32600
        json.dumps({"jsonrpc": "1.0", "id": 3, "method": "ping"}),
        # Unknown method -> -32601
        json.dumps({"jsonrpc": "2.0", "id": 4, "method": "resources/list"}),
        # Unknown notification -> no response
        json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled"}),
        # Unknown tool -> -32602
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "xcf_does_not_exist", "arguments": {}},
            }
        ),
        # Invalid tool params (missing required workflow_id) -> -32602
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "xcf_get_review", "arguments": {}},
            }
        ),
    ]

    stdin = io.StringIO("\n".join(lines) + "\n")
    stdout = io.StringIO()
    serve_stdio(server, stdin=stdin, stdout=stdout)

    responses = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    assert len(responses) == 9

    # 1: initialize echoing client version
    assert responses[0]["id"] == 1
    assert responses[0]["result"] == {
        "protocolVersion": "2024-11-05",
        "capabilities": {"tools": {}},
        "serverInfo": {"name": "x-conversation-finder", "version": "0.1.0"},
    }

    # 2: initialize default version
    assert responses[1]["id"] == 2
    assert responses[1]["result"]["protocolVersion"] == DEFAULT_PROTOCOL_VERSION

    # 3: ping (notifications/initialized produced nothing between id 2 and p-1)
    assert responses[2] == {"jsonrpc": "2.0", "id": "p-1", "result": {}}

    # 4: parse error
    assert responses[3]["id"] is None
    assert responses[3]["error"]["code"] == ERR_PARSE

    # 5 & 6: invalid requests
    assert responses[4]["id"] is None
    assert responses[4]["error"]["code"] == ERR_INVALID_REQUEST
    assert responses[5]["id"] == 3
    assert responses[5]["error"]["code"] == ERR_INVALID_REQUEST

    # 7: unknown method
    assert responses[6]["id"] == 4
    assert responses[6]["error"]["code"] == ERR_METHOD_NOT_FOUND

    # 8: unknown tool
    assert responses[7]["id"] == 5
    assert responses[7]["error"]["code"] == ERR_INVALID_PARAMS

    # 9: missing required arg
    assert responses[8]["id"] == 6
    assert responses[8]["error"]["code"] == ERR_INVALID_PARAMS


def test_tools_list_adr0004_guardrail(test_client):
    default_server = McpServer(client=test_client, allow_approve=False)
    listed = _rpc(default_server, "tools/list", req_id=1)["result"]["tools"]
    names = {t["name"] for t in listed}
    assert names == EXPECTED_BASE_TOOLS
    assert names.isdisjoint(APPROVE_TOOLS)

    for tool in listed:
        assert isinstance(tool["description"], str) and tool["description"]
        schema = tool["inputSchema"]
        assert schema["type"] == "object"
        assert isinstance(schema["properties"], dict)

    # Calling gated tools when allow_approve=False is rejected with -32602
    for gated in ("xcf_approve_review", "xcf_confirm_posted"):
        resp = _rpc(
            default_server,
            "tools/call",
            params={"name": gated, "arguments": {"workflow_id": "review:founder:1"}},
            req_id=2,
        )
        assert resp["error"]["code"] == ERR_INVALID_PARAMS
        assert "ADR-0004" in resp["error"]["message"]

    # When allow_approve=True, both approve and confirm tools are registered
    enabled_server = McpServer(client=test_client, allow_approve=True)
    enabled_names = {t["name"] for t in _rpc(enabled_server, "tools/list", req_id=3)["result"]["tools"]}
    assert enabled_names == EXPECTED_BASE_TOOLS | APPROVE_TOOLS


def test_main_env_and_flag_enable_allow_approve(monkeypatch):
    observed = []

    def _fake_serve(server, stdin=None, stdout=None):
        observed.append((str(server._client.base_url), server.allow_approve))

    monkeypatch.setattr("backend.mcp_server.serve_stdio", _fake_serve)
    monkeypatch.delenv("XCF_MCP_ALLOW_APPROVE", raising=False)
    monkeypatch.delenv("XCF_API_URL", raising=False)

    mcp_main([])
    mcp_main(["--api-url", "http://127.0.0.1:9001", "--allow-approve"])

    monkeypatch.setenv("XCF_API_URL", "http://127.0.0.1:9002")
    monkeypatch.setenv("XCF_MCP_ALLOW_APPROVE", "true")
    mcp_main([])

    assert observed == [
        ("http://127.0.0.1:8000", False),
        ("http://127.0.0.1:9001", True),
        ("http://127.0.0.1:9002", True),
    ]


def test_health_and_budget_tools(test_client, monkeypatch):
    server = McpServer(client=test_client)

    monkeypatch.setattr(api, "temporal_client", SimpleNamespace())
    is_err, data = _call_tool(server, "xcf_health")
    assert is_err is False
    assert data["status"] == "ok"
    assert data["temporal_connected"] is True
    assert data["database_ok"] is True

    # Degraded health (503) sets isError=True while returning health payload
    monkeypatch.setattr(api, "temporal_client", None)
    is_err, degraded = _call_tool(server, "xcf_health")
    assert is_err is True
    assert degraded["status"] == "degraded"
    assert degraded["temporal_connected"] is False

    is_err, budget = _call_tool(server, "xcf_budget")
    assert is_err is False
    assert "x_reads" in budget
    assert "inference_limit_usd" in budget


def test_watch_tools_with_punctuation_in_topic(test_client, monkeypatch):
    started = []
    signaled = []
    now = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)

    class _Handle:
        def __init__(self, wid):
            self.wid = wid

        async def signal(self, name):
            signaled.append((self.wid, name))

        async def describe(self):
            return SimpleNamespace(
                id=self.wid,
                run_id="run-1",
                status=WorkflowExecutionStatus.RUNNING,
                start_time=now,
                close_time=None,
            )

        async def query(self, name):
            return {
                "iteration": 2,
                "poll_interval_hours": 1,
                "consecutive_search_failures": 0,
            }

    class _Temporal:
        async def start_workflow(self, fn, arg, id, task_queue):
            started.append((id, arg.product_brief, arg.product_aliases, arg.key_features))

        def get_workflow_handle(self, wid, run_id=None):
            return _Handle(wid)

        async def list_workflows(self, query, page_size=100):
            for wid, _, _, _ in started:
                yield SimpleNamespace(
                    id=wid,
                    run_id="run-1",
                    status=WorkflowExecutionStatus.RUNNING,
                    start_time=now,
                    close_time=None,
                )

    monkeypatch.setattr(api, "temporal_client", _Temporal())
    server = McpServer(client=test_client)

    is_err, start_data = _call_tool(
        server,
        "xcf_start_watch",
        {
            "account": "@founder",
            "topic": "AI/ML: v2? #1",
            "query": "webhook retries",
            "product_brief": "Acme Relay delivers webhooks reliably.",
            "product_name": "Acme Relay",
            "product_url": "https://example.com/relay",
            "product_aliases": ["Relay"],
            "key_features": ["idempotency"],
        },
    )
    assert is_err is False
    wid = start_data["workflow_id"]
    assert wid == "watch:founder:AI/ML: v2? #1"
    assert started == [
        ("watch:founder:AI/ML: v2? #1", "Acme Relay delivers webhooks reliably.", ["Relay"], ["idempotency"])
    ]

    is_err, listed = _call_tool(server, "xcf_list_watches")
    assert is_err is False
    assert [w["workflow_id"] for w in listed["watches"]] == [wid]

    is_err, detail = _call_tool(server, "xcf_get_watch", {"workflow_id": wid})
    assert is_err is False
    assert detail["workflow_id"] == wid
    assert detail["state"] == "running"
    assert detail["status"]["iteration"] == 2

    is_err, stop_data = _call_tool(server, "xcf_stop_watch", {"workflow_id": wid})
    assert is_err is False
    assert stop_data == {"workflow_id": wid, "message": "Stop requested"}
    assert signaled == [(wid, "stop")]


@pytest.mark.asyncio
async def test_review_tools_and_removed_post_and_approve_guard(test_client, monkeypatch):
    post = _make_post("701", username="dev_erin")
    await _seed_card("review:founder:701", post, edited_text_gate_state="passed")

    recorded = []

    class _Handle:
        async def query(self, name):
            return {
                "workflow_id": "review:founder:701",
                "post_id": "701",
                "status": "pending",
                "text_free": True,
            }

        async def execute_update(self, name, args):
            recorded.append((name, args))
            if name == "approve":
                return "Approved"
            if name == "confirm_posted":
                return "Confirmed"
            return "Updated"

        async def signal(self, name, args):
            recorded.append((name, args))

    class _Temporal:
        def get_workflow_handle(self, wid):
            return _Handle()

    monkeypatch.setattr(api, "temporal_client", _Temporal())

    server = McpServer(client=test_client, allow_approve=False)

    # List reviews defaults to compact=true and sort=priority
    is_err, listed = _call_tool(
        server,
        "xcf_list_reviews",
        {"status": "pending", "account": "founder", "limit": 5},
    )
    assert is_err is False
    assert listed["count"] == 1
    assert listed["total_count"] == 1
    assert listed["cards"][0]["workflow_id"] == "review:founder:701"
    assert "reply_intent_url" in listed["cards"][0]
    assert "evidence" not in listed["cards"][0]

    # full=True returns full card payload
    is_err, listed_full = _call_tool(server, "xcf_list_reviews", {"full": True})
    assert is_err is False
    assert "evidence" in listed_full["cards"][0]

    # Get review
    is_err, card = _call_tool(server, "xcf_get_review", {"workflow_id": "review:founder:701"})
    assert is_err is False
    assert card["workflow_id"] == "review:founder:701"
    assert card["post"]["id"] == "701"

    # Edit / nudge / skip auto-generate UUID client_request_id when omitted
    is_err, edit_res = _call_tool(
        server,
        "xcf_edit_review",
        {"workflow_id": "review:founder:701", "new_text": "Edited reply text."},
    )
    assert is_err is False
    assert edit_res["message"] == "Edited"
    assert recorded[-1][0] == "edit"
    uuid.UUID(recorded[-1][1][1])  # valid auto-generated UUID4

    is_err, nudge_res = _call_tool(
        server,
        "xcf_nudge_review",
        {"workflow_id": "review:founder:701", "instruction": "Make it shorter"},
    )
    assert is_err is False
    assert nudge_res["message"] == "Nudged"
    assert recorded[-1][0] == "nudge"
    uuid.UUID(recorded[-1][1][1])

    is_err, skip_res = _call_tool(
        server,
        "xcf_skip_review",
        {"workflow_id": "review:founder:701", "reason": "Already answered", "client_request_id": "skip-701"},
    )
    assert is_err is False
    assert skip_res == {"message": "Skipped"}
    assert recorded[-1] == ("skip", ["Already answered", "skip-701"])

    # Reply intent (live post)
    is_err, intent = _call_tool(server, "xcf_get_reply_intent", {"workflow_id": "review:founder:701"})
    assert is_err is False
    qs = parse_qs(urlsplit(intent["reply_intent_url"]).query)
    assert qs["in_reply_to"] == ["701"]
    assert qs["text"] == ["Try idempotency keys. https://example.com/relay"]
    assert intent["draft_gate_state"] == "passed"

    # Approve refused when allow_approve=False
    refused = _rpc(
        server,
        "tools/call",
        params={
            "name": "xcf_approve_review",
            "arguments": {
                "workflow_id": "review:founder:701",
                "posted_url": "https://x.com/founder/status/999",
            },
        },
    )
    assert refused["error"]["code"] == ERR_INVALID_PARAMS

    # Approve + confirm succeeds when allow_approve=True (auto-fetches draft & gate state)
    recorded.clear()
    approve_server = McpServer(client=test_client, allow_approve=True)
    is_err, approved = _call_tool(
        approve_server,
        "xcf_approve_review",
        {
            "workflow_id": "review:founder:701",
            "posted_url": "https://x.com/founder/status/999",
            "confirm": True,
            "client_request_id": "req-701",
        },
    )
    assert is_err is False
    assert approved == {
        "approve": {"message": "Approved"},
        "confirm": {"message": "Confirmed", "result": "Confirmed"},
    }
    assert [u[0] for u in recorded] == ["approve", "confirm_posted"]
    approve_args = recorded[0][1]
    assert approve_args[0] == "https://x.com/founder/status/999"
    assert approve_args[1] == "req-701"
    assert approve_args[2] is False
    assert approve_args[3]["gate_state"] == "passed"
    assert recorded[1] == ("confirm_posted", ["https://x.com/i/web/status/999", "req-701:confirm"])

    # Standalone xcf_confirm_posted when allow_approve=True
    recorded.clear()
    is_err, confirmed = _call_tool(
        approve_server,
        "xcf_confirm_posted",
        {
            "workflow_id": "review:founder:701",
            "reply_url": "https://x.com/founder/status/1000",
        },
    )
    assert is_err is False
    assert confirmed == {"message": "Confirmed", "result": "Confirmed"}
    assert recorded[0][0] == "confirm_posted"
    uuid.UUID(recorded[0][1][1])

    # Removed post -> reply intent returns isError=True with code="post_removed"
    await delete_post_text(
        DeletePostTextInput(workflow_id="review:founder:701", post_id="701", idempotency_key="rm:701")
    )
    is_err, removed_err = _call_tool(server, "xcf_get_reply_intent", {"workflow_id": "review:founder:701"})
    assert is_err is True
    assert removed_err["code"] == "post_removed"


def test_skipped_accounts_and_brief_tools(test_client, monkeypatch):
    server = McpServer(client=test_client)

    is_err, added = _call_tool(
        server,
        "xcf_add_skipped_accounts",
        {"handles": ["@BotAlpha", "bot_beta"]},
    )
    assert is_err is False
    assert added["handles"] == ["botalpha", "bot_beta"]

    is_err, listed = _call_tool(server, "xcf_list_skipped_accounts")
    assert is_err is False
    assert listed["handles"] == ["botalpha", "bot_beta"]

    is_err, removed = _call_tool(
        server,
        "xcf_remove_skipped_account",
        {"handle": "@botalpha"},
    )
    assert is_err is False
    assert removed["handles"] == ["bot_beta"]

    # Brief cost & suggestions with fake adapters
    fetcher = FakePageFetcher({"https://example.com/relay": "Acme Relay delivers webhooks to your services."})
    suggester = FakeBriefSuggester()
    monkeypatch.setattr(api, "brief_suggestion_adapters", lambda: (fetcher, suggester))

    is_err, cost = _call_tool(server, "xcf_brief_suggestion_cost")
    assert is_err is False
    assert isinstance(cost, dict)

    is_err, suggested = _call_tool(
        server,
        "xcf_suggest_brief",
        {
            "product_url": "https://example.com/relay",
            "product_brief": "Acme Relay.",
            "product_name": "Acme Relay",
        },
    )
    assert is_err is False
    assert "suggestions" in suggested


def test_connection_error_returns_mcp_is_error():
    def _boom(request):
        raise httpx.ConnectError("Connection refused")

    client = httpx.Client(base_url="http://127.0.0.1:8000", transport=httpx.MockTransport(_boom))
    server = McpServer(client=client)

    is_err, payload = _call_tool(server, "xcf_health")
    assert is_err is True
    assert payload["code"] == "connection_error"
    assert "127.0.0.1:8000" in payload["detail"]


def test_mcp_on_demand_start_review_and_search_once(test_client, monkeypatch):
    from temporalio.service import RPCError, RPCStatusCode

    from backend.adapters import FakeXClient

    started = []

    class _MissingHandle:
        async def describe(self):
            raise RPCError("not found", RPCStatusCode.NOT_FOUND, b"")

    class _Temporal:
        def get_workflow_handle(self, wid):
            return _MissingHandle()

        async def start_workflow(self, fn, arg, id, task_queue, **kwargs):
            started.append((id, arg.post, arg.post_id))

    monkeypatch.setattr(api, "temporal_client", _Temporal())
    monkeypatch.setattr(api, "on_demand_x_client", lambda: FakeXClient())

    server = McpServer(client=test_client)

    is_err, res = _call_tool(
        server,
        "xcf_start_review",
        {
            "post_url_or_id": "https://x.com/alice_dev/status/1001",
            "account": "founder",
            "topic": "distributed systems",
            "product_brief": "Acme Relay delivers webhooks reliably.",
            "product_name": "Acme Relay",
            "product_url": "https://example.com/relay",
        },
    )
    assert is_err is False, res
    assert res["workflow_id"] == "review:founder:1001"
    assert res["already_exists"] is False
    assert started == [("review:founder:1001", None, "1001")]

    started.clear()
    is_err, res2 = _call_tool(
        server,
        "xcf_search_once",
        {
            "account": "founder",
            "topic": "distributed systems",
            "query": "distributed systems",
            "product_brief": "Acme Relay delivers webhooks reliably.",
            "product_name": "Acme Relay",
            "product_url": "https://example.com/relay",
            "max_results": 5,
        },
    )
    assert is_err is False, res2
    assert res2["found_count"] >= 1
    assert len(res2["started_workflow_ids"]) == res2["found_count"]
    assert all(post is None for _, post, _ in started)
