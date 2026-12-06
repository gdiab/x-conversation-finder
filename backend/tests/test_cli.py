"""Tests for the headless `xcf` CLI (`backend/cli.py`).

Tests run `run_cli(...)` against the real FastAPI app via Starlette's
TestClient (subclass of httpx.Client) with fake adapters and synthetic data.
"""

import io
import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from backend import api
from backend.activities.store_activities import (
    DeletePostTextInput,
    StoreCardInput,
    delete_post_text,
    store_card,
)
from backend.adapters.fake_brief_suggester import FakeBriefSuggester
from backend.adapters.fake_page_fetcher import FakePageFetcher
from backend.cli import EXIT_API_ERROR, EXIT_OK, EXIT_USAGE_OR_CONN, run_cli
from backend.models import Author, ClaimGateResult, Draft, Evidence, Post, ReviewCard


@pytest.fixture
def test_client():
    return TestClient(api.app, base_url="http://localhost:8000")


def _invoke(client, argv, **kwargs):
    out = io.StringIO()
    err = io.StringIO()
    code = run_cli(argv, client=client, stdout=out, stderr=err, **kwargs)
    return code, out.getvalue(), err.getvalue()


def _make_post(post_id: str, username: str = "dev_alice") -> Post:
    return Post(
        id=post_id,
        text=f"Synthetic question about retries ({post_id}).",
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


def test_cli_health_and_json_flag_positions(test_client, monkeypatch):
    monkeypatch.setattr(api, "temporal_client", SimpleNamespace())

    # --json before subcommand
    code, out, err = _invoke(test_client, ["--json", "health"])
    assert code == EXIT_OK and err == ""
    data = json.loads(out)
    assert data["status"] == "ok" and data["temporal_connected"] is True

    # --json after subcommand
    code2, out2, err2 = _invoke(test_client, ["health", "--json"])
    assert code2 == EXIT_OK and err2 == ""
    assert json.loads(out2) == data

    # Degraded health returns EXIT_API_ERROR (1)
    monkeypatch.setattr(api, "temporal_client", None)
    code3, out3, _ = _invoke(test_client, ["health", "--json"])
    assert code3 == EXIT_API_ERROR
    assert json.loads(out3)["status"] == "degraded"


def test_cli_connection_error_returns_exit_2():
    def _boom(request):
        raise httpx.ConnectError("Connection refused")

    client = httpx.Client(base_url="http://127.0.0.1:8000", transport=httpx.MockTransport(_boom))
    code, out, err = _invoke(client, ["health", "--json"])
    assert code == EXIT_USAGE_OR_CONN
    assert out == ""
    assert json.loads(err)["code"] == "connection_error"


def test_cli_budget_and_skipped_accounts(test_client):
    code, out, err = _invoke(test_client, ["budget", "--json"])
    assert code == EXIT_OK and err == ""
    assert "x_reads" in json.loads(out)

    # Add, list, and remove skipped accounts
    code, out, _ = _invoke(test_client, ["skipped", "add", "@BotOne", "bot_two", "--json"])
    assert code == EXIT_OK
    assert json.loads(out)["handles"] == ["botone", "bot_two"]

    code, out, _ = _invoke(test_client, ["skipped", "list"])
    assert code == EXIT_OK
    assert "@botone" in out and "@bot_two" in out

    code, out, _ = _invoke(test_client, ["skipped", "remove", "@botone", "--json"])
    assert code == EXIT_OK
    assert json.loads(out)["handles"] == ["bot_two"]


def test_cli_watch_start_and_stop_with_brief_file(test_client, tmp_path, monkeypatch):
    started = []
    signaled = []

    class _Handle:
        def __init__(self, wid):
            self.wid = wid

        async def signal(self, name):
            signaled.append((self.wid, name))

    class _Temporal:
        async def start_workflow(self, fn, arg, id, task_queue):
            started.append((id, arg.product_brief, arg.product_aliases, arg.key_features))

        def get_workflow_handle(self, wid):
            return _Handle(wid)

    monkeypatch.setattr(api, "temporal_client", _Temporal())

    brief_file = tmp_path / "brief.txt"
    brief_file.write_text("Acme Relay delivers webhooks reliably.", encoding="utf-8")

    code, out, err = _invoke(
        test_client,
        [
            "watch",
            "start",
            "--account",
            "@founder",
            "--topic",
            "AI/ML: v2? #1",
            "--query",
            "webhook retries",
            "--product-name",
            "Acme Relay",
            "--product-url",
            "https://example.com/relay",
            "--brief-file",
            str(brief_file),
            "--alias",
            "Relay",
            "--key-feature",
            "idempotency",
            "--json",
        ],
    )
    assert code == EXIT_OK, err
    wid = json.loads(out)["workflow_id"]
    assert wid == "watch:founder:AI/ML: v2? #1"
    assert started == [
        ("watch:founder:AI/ML: v2? #1", "Acme Relay delivers webhooks reliably.", ["Relay"], ["idempotency"])
    ]

    # Stop watch with punctuation in workflow_id
    code, out, err = _invoke(test_client, ["watch", "stop", wid, "--json"])
    assert code == EXIT_OK, err
    assert json.loads(out) == {"workflow_id": wid, "message": "Stop requested"}
    assert signaled == [(wid, "stop")]


@pytest.mark.asyncio
async def test_cli_reviews_list_open_and_approve_confirm(test_client, monkeypatch):
    post = _make_post("501", username="dev_erin")
    await _seed_card("review:founder:501", post, edited_text_gate_state="passed")

    recorded_updates = []

    class _Handle:
        async def query(self, name):
            return {"workflow_id": "review:founder:501", "status": "pending", "text_free": True}

        async def execute_update(self, name, args):
            recorded_updates.append((name, args))
            return "Approved" if name == "approve" else "Confirmed"

        async def signal(self, name, args):
            recorded_updates.append((name, args))

    class _Temporal:
        def get_workflow_handle(self, wid):
            return _Handle()

    monkeypatch.setattr(api, "temporal_client", _Temporal())

    # List compact reviews (default)
    code, out, err = _invoke(
        test_client,
        ["reviews", "list", "--status", "pending", "--account", "founder", "--limit", "5", "--json"],
    )
    assert code == EXIT_OK, err
    listed = json.loads(out)
    assert listed["count"] == 1
    assert listed["total_count"] == 1
    assert listed["cards"][0]["workflow_id"] == "review:founder:501"
    assert "reply_intent_url" in listed["cards"][0]
    assert "evidence" not in listed["cards"][0]

    # Open reply intent (browser + clipboard hooks)
    opened_urls = []
    copied_texts = []
    code, out, err = _invoke(
        test_client,
        ["reviews", "open", "review:founder:501", "--copy"],
        open_browser=lambda u: opened_urls.append(u) or True,
        copy_clipboard=lambda t: copied_texts.append(t) or True,
    )
    assert code == EXIT_OK, err
    assert len(opened_urls) == 1
    qs = parse_qs(urlsplit(opened_urls[0]).query)
    assert qs["in_reply_to"] == ["501"]
    assert qs["text"] == ["Try idempotency keys. https://example.com/relay"]
    assert copied_texts == ["Try idempotency keys. https://example.com/relay"]
    assert "Intent URL:" in out

    # --json mode on open does NOT launch browser
    opened_urls.clear()
    code, out, err = _invoke(
        test_client,
        ["reviews", "open", "review:founder:501", "--json"],
        open_browser=lambda u: opened_urls.append(u) or True,
        copy_clipboard=lambda t: False,
    )
    assert code == EXIT_OK, err
    assert opened_urls == []
    assert json.loads(out)["opened_browser"] is False

    # Approve + confirm in one command (auto-fetches current draft & gate state)
    code, out, err = _invoke(
        test_client,
        [
            "reviews",
            "approve",
            "review:founder:501",
            "https://x.com/founder/status/999",
            "--confirm",
            "--request-id",
            "req-42",
            "--json",
        ],
    )
    assert code == EXIT_OK, err
    assert [u[0] for u in recorded_updates] == ["approve", "confirm_posted"]
    approve_args = recorded_updates[0][1]
    assert approve_args[0] == "https://x.com/founder/status/999"
    assert approve_args[1] == "req-42"
    assert approve_args[2] is False
    assert approve_args[3]["gate_state"] == "passed"

    # Skip command
    code, out, err = _invoke(
        test_client,
        ["reviews", "skip", "review:founder:501", "Already answered", "--request-id", "skip-1", "--json"],
    )
    assert code == EXIT_OK, err
    assert recorded_updates[-1] == ("skip", ["Already answered", "skip-1"])

    # Removed post makes `reviews open` exit 1 with post_removed
    await delete_post_text(
        DeletePostTextInput(workflow_id="review:founder:501", post_id="501", idempotency_key="rm:501")
    )
    code, out, err = _invoke(test_client, ["reviews", "open", "review:founder:501", "--no-browser", "--json"])
    assert code == EXIT_API_ERROR
    assert json.loads(err)["code"] == "post_removed"


def test_cli_brief_suggest_and_cost(test_client, monkeypatch):
    fetcher = FakePageFetcher({"https://example.com/relay": "Acme Relay delivers webhooks to your services."})
    suggester = FakeBriefSuggester()
    monkeypatch.setattr(api, "brief_suggestion_adapters", lambda: (fetcher, suggester))

    code, out, err = _invoke(test_client, ["brief", "cost", "--json"])
    assert code == EXIT_OK, err
    assert isinstance(json.loads(out), dict)

    code, out, err = _invoke(
        test_client,
        [
            "brief",
            "suggest",
            "https://example.com/relay",
            "--product-brief",
            "Acme Relay.",
            "--product-name",
            "Acme Relay",
            "--json",
        ],
    )
    assert code == EXIT_OK, err
    assert "suggestions" in json.loads(out)


def test_cli_up_subcommand_is_registered():
    from backend.cli import build_parser

    parser = build_parser()
    args = parser.parse_args(["up", "--no-temporal", "--ready-timeout", "12"])
    assert args.command == "up"
    assert args.no_temporal is True
    assert args.ready_timeout == 12.0


def test_cli_reviews_start_and_search_once(test_client, monkeypatch):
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

    fake_x = FakeXClient()
    monkeypatch.setattr(api, "temporal_client", _Temporal())
    monkeypatch.setattr(api, "on_demand_x_client", lambda: fake_x)

    # Single-post on-demand review start by URL
    code, out, err = _invoke(
        test_client,
        [
            "reviews",
            "start",
            "https://x.com/alice_dev/status/1001",
            "--account",
            "@founder",
            "--topic",
            "distributed systems",
            "--product-name",
            "Acme Relay",
            "--product-url",
            "https://example.com/relay",
            "--product-brief",
            "Acme Relay delivers webhooks reliably.",
            "--json",
        ],
    )
    assert code == EXIT_OK, err
    start_data = json.loads(out)
    assert start_data["workflow_id"] == "review:founder:1001"
    assert start_data["post_id"] == "1001"
    assert start_data["already_exists"] is False
    assert started == [("review:founder:1001", None, "1001")]

    # One-shot search without leaving a persistent watch
    started.clear()
    code, out, err = _invoke(
        test_client,
        [
            "search",
            "once",
            "--account",
            "founder",
            "--topic",
            "distributed systems",
            "--query",
            "distributed systems",
            "--product-name",
            "Acme Relay",
            "--product-url",
            "https://example.com/relay",
            "--product-brief",
            "Acme Relay delivers webhooks reliably.",
            "--max-results",
            "5",
            "--json",
        ],
    )
    assert code == EXIT_OK, err
    search_data = json.loads(out)
    assert search_data["found_count"] >= 1
    assert len(search_data["started_workflow_ids"]) == search_data["found_count"]
    assert all(post is None for _, post, _ in started)
