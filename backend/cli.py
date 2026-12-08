"""Headless CLI for x-conversation-finder (`xcf` / `python -m backend.cli`).

Thin synchronous HTTP client over the local FastAPI API (`backend/api.py`),
designed for both humans and coding/automation agents:
- `--json` (accepted before or after subcommands) emits machine-readable JSON.
- Deterministic exit codes: 0 ok, 1 API/business rejection, 2 connection/usage error.
- Auto-generates `client_request_id` (UUID4) on mutating requests unless `--request-id` is passed.
- Preserves ADR-0004 (read-only X; posting happens by hand via X Web Intent).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import uuid
import webbrowser
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, TextIO
from urllib.parse import quote

import httpx

from backend.headless import add_up_subparser

DEFAULT_API_URL = "http://127.0.0.1:8000"
DEFAULT_TIMEOUT_SEC = 60.0

EXIT_OK = 0
EXIT_API_ERROR = 1
EXIT_USAGE_OR_CONN = 2


class CliError(Exception):
    """Structured CLI error with an exit code and optional JSON payload."""

    def __init__(
        self,
        message: str,
        *,
        exit_code: int = EXIT_API_ERROR,
        code: str = "error",
        payload: Optional[Dict[str, Any]] = None,
    ):
        super().__init__(message)
        self.message = message
        self.exit_code = exit_code
        self.code = code
        self.payload = payload if payload is not None else {"code": code, "detail": message}


def _encode_id(value: str) -> str:
    return quote(value, safe="")


def _related_links_arg(values: List[str]) -> List[Dict[str, str]]:
    """--related-link values ("<url> <note>", issue #65) as the API's
    related_links; the API validates them. A URL has no spaces, so the first
    whitespace ends it."""
    links = []
    for value in values:
        url, about = (value.split(None, 1) + ["", ""])[:2]
        links.append({"url": url, "about": about.strip()})
    return links


def _read_text_arg(inline: Optional[str], file_path: Optional[str], label: str) -> str:
    if inline is not None and file_path is not None:
        raise CliError(
            f"Pass either inline {label} or its file flag, not both.",
            exit_code=EXIT_USAGE_OR_CONN,
            code="invalid_request",
        )
    if file_path is not None:
        if file_path == "-":
            return sys.stdin.read()
        try:
            return Path(file_path).read_text(encoding="utf-8")
        except OSError as exc:
            raise CliError(
                f"Could not read {label} file '{file_path}': {exc}",
                exit_code=EXIT_USAGE_OR_CONN,
                code="file_error",
            ) from exc
    if inline == "-":
        return sys.stdin.read()
    if inline is None:
        raise CliError(
            f"{label} is required.",
            exit_code=EXIT_USAGE_OR_CONN,
            code="invalid_request",
        )
    return inline


def _copy_to_clipboard(text: str) -> bool:
    """Copy text to the system clipboard if a standard clipboard tool exists."""
    for cmd in (["pbcopy"], ["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]):
        if shutil.which(cmd[0]):
            try:
                subprocess.run(cmd, input=text.encode("utf-8"), check=True)
                return True
            except subprocess.SubprocessError:
                return False
    return False


def _request_json(
    client: httpx.Client,
    method: str,
    path: str,
    *,
    params: Optional[Dict[str, Any]] = None,
    json_body: Optional[Dict[str, Any]] = None,
    allow_statuses: Sequence[int] = (200,),
) -> tuple[int, Any, httpx.Headers]:
    try:
        response = client.request(method, path, params=params, json=json_body)
    except httpx.HTTPError as exc:
        raise CliError(
            f"Could not reach API at {client.base_url}: {exc}",
            exit_code=EXIT_USAGE_OR_CONN,
            code="connection_error",
        ) from exc

    try:
        data = response.json()
    except ValueError:
        data = {"code": "invalid_response", "detail": response.text or f"HTTP {response.status_code}"}

    if response.status_code not in allow_statuses:
        if isinstance(data, dict):
            code = str(data.get("code") or f"http_{response.status_code}")
            detail = str(data.get("detail") or data.get("message") or f"HTTP {response.status_code}")
            payload = {"status_code": response.status_code, **data}
        else:
            code = f"http_{response.status_code}"
            detail = str(data)
            payload = {"status_code": response.status_code, "code": code, "detail": detail}
        raise CliError(detail, exit_code=EXIT_API_ERROR, code=code, payload=payload)

    return response.status_code, data, response.headers


# ---------- Formatting helpers (human-readable mode) ----------


def _format_health(data: Dict[str, Any]) -> str:
    adapters = data.get("adapters") or {}
    lines = [
        f"Status:   {data.get('status')}",
        f"Temporal: {'connected' if data.get('temporal_connected') else 'disconnected'}",
        f"Database: {'ok' if data.get('database_ok') else 'error'}",
        f"Adapters: x_client={adapters.get('x_client')} reply_agent={adapters.get('reply_agent')} draft_mode={adapters.get('draft_mode')}",
    ]
    return "\n".join(lines)


def _format_watches(data: Dict[str, Any]) -> str:
    watches = data.get("watches") or []
    if not watches:
        return "No active or recently failed watches."
    lines = []
    for w in watches:
        flags = []
        if w.get("search_warning"):
            flags.append("SEARCH_WARNING")
        if w.get("budget_paused"):
            flags.append("BUDGET_PAUSED")
        flag_str = f" [{', '.join(flags)}]" if flags else ""
        lines.append(f"{w.get('workflow_id')}  state={w.get('state')}{flag_str}")
    return "\n".join(lines)


def _format_watch_detail(data: Dict[str, Any]) -> str:
    lines = [
        f"Workflow: {data.get('workflow_id')}",
        f"Account:  @{data.get('account')}",
        f"Topic:    {data.get('topic')}",
        f"State:    {data.get('state')}",
    ]
    if data.get("started_at"):
        lines.append(f"Started:  {data['started_at']}")
    if data.get("closed_at"):
        lines.append(f"Closed:   {data['closed_at']}")
    status_obj = data.get("status")
    if isinstance(status_obj, dict):
        lines.append(
            f"Polls:    iteration={status_obj.get('iteration')} interval={status_obj.get('poll_interval_hours')}h failures={status_obj.get('consecutive_search_failures', 0)}"
        )
        if status_obj.get("budget_paused_at"):
            lines.append(f"Paused:   {status_obj.get('budget_pause_reason') or status_obj.get('budget_paused_at')}")
    if data.get("status_error"):
        lines.append(f"Warning:  {data['status_error']}")
    return "\n".join(lines)


def _format_reviews_list(data: Dict[str, Any], total_count: Optional[str]) -> str:
    cards = data.get("cards") or []
    if not cards:
        return "No matching reviews."
    header = f"Showing {len(cards)} review(s)"
    if total_count is not None and str(len(cards)) != total_count:
        header += f" (of {total_count} total)"
    lines = [header + ":"]
    for c in cards:
        post = c.get("post") or {}
        author = post.get("author") if isinstance(post.get("author"), dict) else None
        handle = f"@{author['username']}" if author and author.get("username") else "(unknown)"
        conf = c.get("confidence_score")
        if conf is None and isinstance(c.get("evidence"), dict):
            conf = c["evidence"].get("confidence_score")
        conf_str = f"{conf * 100:.0f}%" if isinstance(conf, (int, float)) else "-"
        topic = c.get("matched_topic")
        if topic is None and isinstance(c.get("evidence"), dict):
            topic = c["evidence"].get("matched_topic")
        draft_obj = c.get("draft") if isinstance(c.get("draft"), dict) else (c.get("evidence") or {}).get("draft")
        draft_text = (draft_obj or {}).get("text") if isinstance(draft_obj, dict) else None
        preview = (draft_text or "").replace("\n", " ")
        if len(preview) > 90:
            preview = preview[:87] + "..."
        hi = " [HIGH REACH]" if c.get("reach_highlighted") else ""
        lines.append(f"- {c.get('workflow_id')}  [{c.get('status')}] conf={conf_str} {handle} topic={topic!r}{hi}")
        if preview:
            lines.append(f"    draft: {preview}")
    return "\n".join(lines)


def _format_review_detail(card: Dict[str, Any]) -> str:
    lines = [
        f"Workflow: {card.get('workflow_id')}",
        f"Status:   {card.get('status')}",
    ]
    if card.get("in_progress"):
        lines.append("Note:     Review is still in progress.")
        return "\n".join(lines)
    post = card.get("post") or {}
    author = post.get("author") if isinstance(post.get("author"), dict) else None
    if author and author.get("username"):
        lines.append(f"Author:   {author.get('name', '')} (@{author['username']})")
    if post.get("url"):
        lines.append(f"Post URL: {post['url']}")
    if post.get("text"):
        lines.append(f"Post:\n  {post['text']}")
    evidence = card.get("evidence") or {}
    if evidence.get("matched_topic"):
        lines.append(f"Topic:    {evidence['matched_topic']}")
    if isinstance(evidence.get("confidence_score"), (int, float)):
        lines.append(f"Conf:     {evidence['confidence_score'] * 100:.0f}%")
    if evidence.get("why_it_fits"):
        lines.append(f"Fit:      {evidence['why_it_fits']}")
    draft = evidence.get("draft") if isinstance(evidence.get("draft"), dict) else None
    if draft and draft.get("text"):
        lines.append(f"Draft:\n  {draft['text']}")
    if card.get("edited_text_gate_state"):
        lines.append(f"EditGate: {card['edited_text_gate_state']}")
    if card.get("skip_reason"):
        lines.append(f"Skipped:  {card['skip_reason']}")
    if card.get("posted_url"):
        lines.append(f"Posted:   {card['posted_url']}")
    return "\n".join(lines)


def _format_budget(data: Dict[str, Any]) -> str:
    lines = [f"Date: {data.get('date', 'today')}"]
    for key in (
        "x_reads",
        "x_cost_usd",
        "daily_spend_limit_usd",
        "inference_calls",
        "inference_cost_usd",
        "daily_inference_limit_usd",
        "kill_switch",
    ):
        if key in data:
            lines.append(f"  {key}: {data[key]}")
    return "\n".join(lines)


# ---------- Command handlers ----------


def _cmd_health(args: argparse.Namespace, client: httpx.Client, **_kw) -> tuple[Any, str, int]:
    status_code, data, _ = _request_json(client, "GET", "/api/health", allow_statuses=(200, 503))
    exit_code = EXIT_OK if status_code == 200 else EXIT_API_ERROR
    return data, _format_health(data), exit_code


def _cmd_budget(args: argparse.Namespace, client: httpx.Client, **_kw) -> tuple[Any, str, int]:
    _, data, _ = _request_json(client, "GET", "/api/budget")
    return data, _format_budget(data), EXIT_OK


def _cmd_watch_list(args: argparse.Namespace, client: httpx.Client, **_kw) -> tuple[Any, str, int]:
    _, data, _ = _request_json(client, "GET", "/api/watches")
    return data, _format_watches(data), EXIT_OK


def _cmd_watch_show(args: argparse.Namespace, client: httpx.Client, **_kw) -> tuple[Any, str, int]:
    _, data, _ = _request_json(client, "GET", f"/api/watches/{_encode_id(args.workflow_id)}")
    return data, _format_watch_detail(data), EXIT_OK


def _cmd_watch_start(args: argparse.Namespace, client: httpx.Client, **_kw) -> tuple[Any, str, int]:
    brief = _read_text_arg(args.product_brief, args.brief_file, "product brief")
    body = {
        "account": args.account,
        "topic": args.topic,
        "query": args.query,
        "product_brief": brief,
        "product_name": args.product_name,
        "product_aliases": args.alias or [],
        "key_features": args.key_feature or [],
        "product_url": args.product_url,
        "related_links": _related_links_arg(args.related_link),
    }
    _, data, _ = _request_json(client, "POST", "/api/watch/start", json_body=body)
    return data, f"{data.get('workflow_id')}: {data.get('message')}", EXIT_OK


def _cmd_watch_stop(args: argparse.Namespace, client: httpx.Client, **_kw) -> tuple[Any, str, int]:
    _, data, _ = _request_json(client, "POST", f"/api/watches/{_encode_id(args.workflow_id)}/stop")
    return data, f"{data.get('workflow_id')}: {data.get('message')}", EXIT_OK


def _cmd_reviews_list(args: argparse.Namespace, client: httpx.Client, **_kw) -> tuple[Any, str, int]:
    params: Dict[str, Any] = {}
    if args.status:
        params["status"] = args.status
    if args.account:
        params["account"] = args.account
    if args.topic:
        params["topic"] = args.topic
    if args.min_confidence is not None:
        params["min_confidence"] = args.min_confidence
    if args.sort:
        params["sort"] = args.sort
    if args.offset:
        params["offset"] = args.offset
    if args.limit is not None:
        params["limit"] = args.limit
    if not args.full:
        params["compact"] = "true"
    _, data, headers = _request_json(client, "GET", "/api/reviews", params=params)
    total_count = headers.get("x-total-count")
    if isinstance(data, dict) and total_count is not None:
        payload = {**data, "total_count": int(total_count)}
    else:
        payload = data
    return payload, _format_reviews_list(data, total_count), EXIT_OK


def _cmd_reviews_show(args: argparse.Namespace, client: httpx.Client, **_kw) -> tuple[Any, str, int]:
    _, data, _ = _request_json(client, "GET", f"/api/reviews/{_encode_id(args.workflow_id)}")
    return data, _format_review_detail(data), EXIT_OK


def _cmd_reviews_start(args: argparse.Namespace, client: httpx.Client, **_kw) -> tuple[Any, str, int]:
    brief = _read_text_arg(args.product_brief, args.brief_file, "product brief")
    body = {
        "post_url_or_id": args.post_url_or_id,
        "account": args.account,
        "topic": args.topic,
        "product_brief": brief,
        "product_name": args.product_name,
        "product_aliases": args.alias or [],
        "key_features": args.key_feature or [],
        "product_url": args.product_url,
        "related_links": _related_links_arg(args.related_link),
    }
    _, data, _ = _request_json(client, "POST", "/api/reviews/start", json_body=body)
    suffix = " (already existed)" if data.get("already_exists") else ""
    return data, f"{data.get('workflow_id')}{suffix}: {data.get('message')}", EXIT_OK


def _cmd_search_once(args: argparse.Namespace, client: httpx.Client, **_kw) -> tuple[Any, str, int]:
    brief = _read_text_arg(args.product_brief, args.brief_file, "product brief")
    body: Dict[str, Any] = {
        "account": args.account,
        "topic": args.topic,
        "query": args.query,
        "product_brief": brief,
        "product_name": args.product_name,
        "product_aliases": args.alias or [],
        "key_features": args.key_feature or [],
        "product_url": args.product_url,
        "related_links": _related_links_arg(args.related_link),
    }
    if args.max_results is not None:
        body["max_results"] = args.max_results
    _, data, _ = _request_json(client, "POST", "/api/search/once", json_body=body)
    started = data.get("started_workflow_ids") or []
    existing = data.get("already_existing_workflow_ids") or []
    lines = [
        f"Found {data.get('found_count', 0)} post(s): started {len(started)}, already existing {len(existing)} (cost=${data.get('cost_usd', 0.0):.4f})"
    ]
    for wid in started:
        lines.append(f"  + {wid}")
    for wid in existing:
        lines.append(f"  = {wid} (existing)")
    return data, "\n".join(lines), EXIT_OK


def _cmd_reviews_edit(args: argparse.Namespace, client: httpx.Client, **_kw) -> tuple[Any, str, int]:
    new_text = _read_text_arg(args.new_text, args.text_file, "draft text")
    req_id = args.request_id or str(uuid.uuid4())
    _, data, _ = _request_json(
        client,
        "POST",
        f"/api/reviews/{_encode_id(args.workflow_id)}/edit",
        json_body={"new_text": new_text, "client_request_id": req_id},
    )
    return data, f"Edited {args.workflow_id}:\n  {data.get('new_text', '')}", EXIT_OK


def _cmd_reviews_nudge(args: argparse.Namespace, client: httpx.Client, **_kw) -> tuple[Any, str, int]:
    req_id = args.request_id or str(uuid.uuid4())
    _, data, _ = _request_json(
        client,
        "POST",
        f"/api/reviews/{_encode_id(args.workflow_id)}/nudge",
        json_body={"instruction": args.instruction, "client_request_id": req_id},
    )
    return data, f"Nudged {args.workflow_id}:\n  {data.get('new_draft', '')}", EXIT_OK


def _cmd_reviews_skip(args: argparse.Namespace, client: httpx.Client, **_kw) -> tuple[Any, str, int]:
    req_id = args.request_id or str(uuid.uuid4())
    _, data, _ = _request_json(
        client,
        "POST",
        f"/api/reviews/{_encode_id(args.workflow_id)}/skip",
        json_body={"reason": args.reason, "client_request_id": req_id},
    )
    return data, f"Skipped {args.workflow_id}: {args.reason}", EXIT_OK


def _cmd_reviews_approve(args: argparse.Namespace, client: httpx.Client, **_kw) -> tuple[Any, str, int]:
    wid = args.workflow_id
    encoded = _encode_id(wid)
    draft_text = args.draft_text
    draft_gate_state = args.draft_gate_state
    if draft_text is None:
        _, intent, _ = _request_json(client, "GET", f"/api/reviews/{encoded}/reply-intent")
        draft_text = intent["draft_text"]
        if draft_gate_state is None:
            draft_gate_state = intent.get("draft_gate_state")
    if draft_gate_state == "null":
        draft_gate_state = None

    req_id = args.request_id or str(uuid.uuid4())
    _, approve_data, _ = _request_json(
        client,
        "POST",
        f"/api/reviews/{encoded}/approve",
        json_body={
            "posted_url": args.posted_url,
            "client_request_id": req_id,
            "post_anyway": bool(args.post_anyway),
            "draft_text": draft_text,
            "draft_gate_state": draft_gate_state,
        },
    )
    if args.confirm:
        confirm_id = f"{req_id}:confirm" if args.request_id else str(uuid.uuid4())
        _, confirm_data, _ = _request_json(
            client,
            "POST",
            f"/api/reviews/{encoded}/confirm_posted",
            json_body={"reply_url": args.posted_url, "client_request_id": confirm_id},
        )
        combined = {"approve": approve_data, "confirm": confirm_data}
        return combined, f"Approved and confirmed {wid} ({args.posted_url})", EXIT_OK

    return approve_data, f"Approved {wid}: {approve_data.get('message', 'Approved')}", EXIT_OK


def _cmd_reviews_confirm(args: argparse.Namespace, client: httpx.Client, **_kw) -> tuple[Any, str, int]:
    req_id = args.request_id or str(uuid.uuid4())
    _, data, _ = _request_json(
        client,
        "POST",
        f"/api/reviews/{_encode_id(args.workflow_id)}/confirm_posted",
        json_body={"reply_url": args.reply_url, "client_request_id": req_id},
    )
    return data, f"Confirmed posted reply for {args.workflow_id}: {args.reply_url}", EXIT_OK


def _cmd_reviews_open(
    args: argparse.Namespace,
    client: httpx.Client,
    *,
    open_browser: Callable[[str], bool],
    copy_clipboard: Callable[[str], bool],
    **_kw,
) -> tuple[Any, str, int]:
    _, data, _ = _request_json(client, "GET", f"/api/reviews/{_encode_id(args.workflow_id)}/reply-intent")
    copied = False
    if args.copy and data.get("draft_text"):
        copied = bool(copy_clipboard(data["draft_text"]))
    opened = False
    if not args.no_browser and not args.json and data.get("reply_intent_url"):
        opened = bool(open_browser(data["reply_intent_url"]))

    payload = {**data, "opened_browser": opened, "copied_to_clipboard": copied}
    lines = [
        f"Workflow:   {data.get('workflow_id')}",
        f"Post URL:   {data.get('post_url') or '(none)'}",
        f"Draft:\n  {data.get('draft_text')}",
        f"Intent URL: {data.get('reply_intent_url')}",
    ]
    if copied:
        lines.append("Clipboard:  draft copied")
    if opened:
        lines.append("Browser:    opened pre-filled X reply composer")
    lines.append(
        f"Next step:  after posting by hand on X, run:\n  xcf reviews approve {data.get('workflow_id')} <your-reply-url> --confirm"
    )
    return payload, "\n".join(lines), EXIT_OK


def _cmd_skipped_list(args: argparse.Namespace, client: httpx.Client, **_kw) -> tuple[Any, str, int]:
    _, data, _ = _request_json(client, "GET", "/api/settings/skipped-accounts")
    handles = data.get("handles") or []
    text = "\n".join(f"@{h}" for h in handles) if handles else "No skipped accounts."
    return data, text, EXIT_OK


def _cmd_skipped_add(args: argparse.Namespace, client: httpx.Client, **_kw) -> tuple[Any, str, int]:
    _, data, _ = _request_json(
        client,
        "POST",
        "/api/settings/skipped-accounts",
        json_body={"handles": args.handles},
    )
    handles = data.get("handles") or []
    return data, f"Skipped accounts ({len(handles)}): " + ", ".join(f"@{h}" for h in handles), EXIT_OK


def _cmd_skipped_remove(args: argparse.Namespace, client: httpx.Client, **_kw) -> tuple[Any, str, int]:
    handle = args.handle.strip().lstrip("@")
    _, data, _ = _request_json(client, "DELETE", f"/api/settings/skipped-accounts/{_encode_id(handle)}")
    handles = data.get("handles") or []
    return data, f"Skipped accounts ({len(handles)}): " + (", ".join(f"@{h}" for h in handles) or "(none)"), EXIT_OK


def _cmd_brief_cost(args: argparse.Namespace, client: httpx.Client, **_kw) -> tuple[Any, str, int]:
    _, data, _ = _request_json(client, "GET", "/api/brief/suggestions/cost")
    return data, json.dumps(data, indent=2), EXIT_OK


def _cmd_brief_suggest(args: argparse.Namespace, client: httpx.Client, **_kw) -> tuple[Any, str, int]:
    brief = ""
    if args.product_brief is not None or args.brief_file is not None:
        brief = _read_text_arg(args.product_brief, args.brief_file, "product brief")
    body: Dict[str, Any] = {
        "product_url": args.product_url,
        "product_brief": brief,
    }
    if args.product_name:
        body["product_name"] = args.product_name
    _, data, _ = _request_json(client, "POST", "/api/brief/suggestions", json_body=body)
    suggestions = data.get("suggestions") or []
    if not suggestions:
        text = "No brief suggestions returned."
    else:
        lines = [f"Suggested brief additions ({len(suggestions)}):"]
        for item in suggestions:
            sentence = item.get("sentence") if isinstance(item, dict) else str(item)
            lines.append(f"- {sentence}")
        text = "\n".join(lines)
    return data, text, EXIT_OK


# ---------- Parser construction ----------


def _make_common_parser() -> argparse.ArgumentParser:
    """Shared options accepted both before and after subcommands."""
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--api-url",
        default=argparse.SUPPRESS,
        help=f"Base URL of the API server (default: $XCF_API_URL or {DEFAULT_API_URL})",
    )
    common.add_argument(
        "--json",
        action="store_const",
        const=True,
        default=argparse.SUPPRESS,
        help="Emit machine-readable JSON output",
    )
    return common


def build_parser() -> argparse.ArgumentParser:
    common = _make_common_parser()
    parser = argparse.ArgumentParser(
        prog="xcf",
        description="Headless CLI for x-conversation-finder.",
        parents=[common],
    )

    sub = parser.add_subparsers(dest="command", required=True)

    # single-command local headless stack (`xcf up`)
    add_up_subparser(sub, common)

    # health / budget
    p_health = sub.add_parser("health", help="Check API, Temporal, and SQLite readiness", parents=[common])
    p_health.set_defaults(handler=_cmd_health)

    p_budget = sub.add_parser("budget", help="Show today's X and inference budget usage", parents=[common])
    p_budget.set_defaults(handler=_cmd_budget)

    # watch
    p_watch = sub.add_parser("watch", help="Manage topic watches", parents=[common])
    watch_sub = p_watch.add_subparsers(dest="watch_command", required=True)

    p_w_list = watch_sub.add_parser("list", help="List running and recently failed watches", parents=[common])
    p_w_list.set_defaults(handler=_cmd_watch_list)

    p_w_show = watch_sub.add_parser("show", help="Inspect one watch by workflow ID", parents=[common])
    p_w_show.add_argument("workflow_id", help="Watch workflow ID (watch:<account>:<topic>)")
    p_w_show.set_defaults(handler=_cmd_watch_show)

    p_w_start = watch_sub.add_parser("start", help="Start a topic watch", parents=[common])
    p_w_start.add_argument("--account", required=True, help="Watched X account handle (with or without @)")
    p_w_start.add_argument("--topic", required=True, help="Topic label")
    p_w_start.add_argument("--query", required=True, help="X search query")
    p_w_start.add_argument("--product-name", required=True, help="Product name")
    p_w_start.add_argument("--product-url", required=True, help="Product https:// URL")
    p_w_start.add_argument("--product-brief", default=None, help="Product brief text (or '-' for stdin)")
    p_w_start.add_argument("--brief-file", default=None, help="Path to a file containing the product brief")
    p_w_start.add_argument("--alias", action="append", default=[], help="Product alias (repeatable)")
    p_w_start.add_argument("--key-feature", action="append", default=[], help="Key feature term (repeatable)")
    p_w_start.add_argument(
        "--related-link", action="append", default=[], metavar="URL NOTE",
        help="Related link: an https:// URL, a space, and a one-line note on what it covers (repeatable)",
    )
    p_w_start.set_defaults(handler=_cmd_watch_start)

    p_w_stop = watch_sub.add_parser("stop", help="Stop a running watch", parents=[common])
    p_w_stop.add_argument("workflow_id", help="Watch workflow ID (watch:<account>:<topic>)")
    p_w_stop.set_defaults(handler=_cmd_watch_stop)

    # reviews
    p_reviews = sub.add_parser("reviews", help="Inspect and act on review cards", parents=[common])
    rev_sub = p_reviews.add_subparsers(dest="reviews_command", required=True)

    p_r_list = rev_sub.add_parser("list", help="List review cards (compact by default)", parents=[common])
    p_r_list.add_argument("--status", default=None, help="Filter by status (pending, approved, confirmed, skipped, expired, active)")
    p_r_list.add_argument("--account", default=None, help="Filter by watched account handle")
    p_r_list.add_argument("--topic", default=None, help="Filter by matched topic substring")
    p_r_list.add_argument("--min-confidence", type=float, default=None, help="Minimum confidence score (0.0-1.0)")
    p_r_list.add_argument("--sort", choices=("priority", "newest", "confidence"), default="priority", help="Sort order (default: priority)")
    p_r_list.add_argument("--offset", type=int, default=0, help="Pagination offset")
    p_r_list.add_argument("--limit", type=int, default=None, help="Maximum number of reviews to return (1-500)")
    p_r_list.add_argument("--full", action="store_true", help="Return full card payloads instead of compact summaries")
    p_r_list.set_defaults(handler=_cmd_reviews_list)

    p_r_show = rev_sub.add_parser("show", help="Show full details for one review", parents=[common])
    p_r_show.add_argument("workflow_id", help="Review workflow ID (review:<account>:<post_id>)")
    p_r_show.set_defaults(handler=_cmd_reviews_show)

    p_r_start = rev_sub.add_parser(
        "start",
        help="Start an on-demand review for a single X post URL or numeric post ID",
        parents=[common],
    )
    p_r_start.add_argument("post_url_or_id", help="X status URL or numeric post ID")
    p_r_start.add_argument("--account", required=True, help="Watched X account handle (with or without @)")
    p_r_start.add_argument("--topic", required=True, help="Topic label")
    p_r_start.add_argument("--product-name", required=True, help="Product name")
    p_r_start.add_argument("--product-url", required=True, help="Product https:// URL")
    p_r_start.add_argument("--product-brief", default=None, help="Product brief text (or '-' for stdin)")
    p_r_start.add_argument("--brief-file", default=None, help="Path to a file containing the product brief")
    p_r_start.add_argument("--alias", action="append", default=[], help="Product alias (repeatable)")
    p_r_start.add_argument("--key-feature", action="append", default=[], help="Key feature term (repeatable)")
    p_r_start.add_argument(
        "--related-link", action="append", default=[], metavar="URL NOTE",
        help="Related link: an https:// URL, a space, and a one-line note on what it covers (repeatable)",
    )
    p_r_start.set_defaults(handler=_cmd_reviews_start)

    p_r_edit = rev_sub.add_parser("edit", help="Edit a review's draft and run the claim gate", parents=[common])
    p_r_edit.add_argument("workflow_id", help="Review workflow ID")
    p_r_edit.add_argument("new_text", nargs="?", default=None, help="New draft text (or '-' for stdin)")
    p_r_edit.add_argument("--text-file", default=None, help="Read draft text from a file")
    p_r_edit.add_argument("--request-id", default=None, help="Idempotency key (default: random UUID)")
    p_r_edit.set_defaults(handler=_cmd_reviews_edit)

    p_r_nudge = rev_sub.add_parser("nudge", help="Steer an LLM redraft of a review", parents=[common])
    p_r_nudge.add_argument("workflow_id", help="Review workflow ID")
    p_r_nudge.add_argument("instruction", help="Redraft instruction (e.g. 'make it shorter')")
    p_r_nudge.add_argument("--request-id", default=None, help="Idempotency key (default: random UUID)")
    p_r_nudge.set_defaults(handler=_cmd_reviews_nudge)

    p_r_skip = rev_sub.add_parser("skip", help="Skip a review with a reason", parents=[common])
    p_r_skip.add_argument("workflow_id", help="Review workflow ID")
    p_r_skip.add_argument("reason", help="Reason for skipping")
    p_r_skip.add_argument("--request-id", default=None, help="Idempotency key (default: random UUID)")
    p_r_skip.set_defaults(handler=_cmd_reviews_skip)

    p_r_open = rev_sub.add_parser(
        "open",
        help="Get pre-filled X Web Intent reply URL (and open in browser for 1-click manual posting)",
        parents=[common],
    )
    p_r_open.add_argument("workflow_id", help="Review workflow ID")
    p_r_open.add_argument("--no-browser", action="store_true", help="Print the intent URL without opening a browser")
    p_r_open.add_argument("--copy", action="store_true", help="Copy the draft text to the clipboard")
    p_r_open.set_defaults(handler=_cmd_reviews_open)

    p_r_approve = rev_sub.add_parser(
        "approve",
        help="Approve a review draft (founder-only per ADR-0004)",
        parents=[common],
    )
    p_r_approve.add_argument("workflow_id", help="Review workflow ID")
    p_r_approve.add_argument("posted_url", help="URL of your posted reply on X")
    p_r_approve.add_argument("--draft-text", default=None, help="Expected draft text (default: fetch current via reply-intent)")
    p_r_approve.add_argument("--draft-gate-state", default=None, help="Expected edited_text_gate_state (or 'null')")
    p_r_approve.add_argument("--post-anyway", action="store_true", help="Override a failed edited-text claim gate")
    p_r_approve.add_argument("--confirm", action="store_true", help="Also call confirm_posted with the same reply URL")
    p_r_approve.add_argument("--request-id", default=None, help="Idempotency key (default: random UUID)")
    p_r_approve.set_defaults(handler=_cmd_reviews_approve)

    p_r_confirm = rev_sub.add_parser("confirm", help="Confirm a manually posted reply URL to start follow-up tracking", parents=[common])
    p_r_confirm.add_argument("workflow_id", help="Review workflow ID")
    p_r_confirm.add_argument("reply_url", help="URL of your posted reply on X")
    p_r_confirm.add_argument("--request-id", default=None, help="Idempotency key (default: random UUID)")
    p_r_confirm.set_defaults(handler=_cmd_reviews_confirm)

    # one-shot search (no persistent watch)
    p_search = sub.add_parser("search", help="Run ad-hoc one-shot X searches without starting a watch", parents=[common])
    search_sub = p_search.add_subparsers(dest="search_command", required=True)

    p_s_once = search_sub.add_parser("once", help="Search X once and fan out Review workflows", parents=[common])
    p_s_once.add_argument("--account", required=True, help="Watched X account handle (with or without @)")
    p_s_once.add_argument("--topic", required=True, help="Topic label")
    p_s_once.add_argument("--query", required=True, help="X search query")
    p_s_once.add_argument("--product-name", required=True, help="Product name")
    p_s_once.add_argument("--product-url", required=True, help="Product https:// URL")
    p_s_once.add_argument("--product-brief", default=None, help="Product brief text (or '-' for stdin)")
    p_s_once.add_argument("--brief-file", default=None, help="Path to a file containing the product brief")
    p_s_once.add_argument("--alias", action="append", default=[], help="Product alias (repeatable)")
    p_s_once.add_argument("--key-feature", action="append", default=[], help="Key feature term (repeatable)")
    p_s_once.add_argument(
        "--related-link", action="append", default=[], metavar="URL NOTE",
        help="Related link: an https:// URL, a space, and a one-line note on what it covers (repeatable)",
    )
    p_s_once.add_argument("--max-results", type=int, default=None, help="Maximum posts to fetch (1-100)")
    p_s_once.set_defaults(handler=_cmd_search_once)

    # skipped accounts
    p_skipped = sub.add_parser("skipped", help="Manage global skipped X accounts", parents=[common])
    skip_sub = p_skipped.add_subparsers(dest="skipped_command", required=True)

    p_s_list = skip_sub.add_parser("list", help="List skipped X handles", parents=[common])
    p_s_list.set_defaults(handler=_cmd_skipped_list)

    p_s_add = skip_sub.add_parser("add", help="Add one or more X handles to skip", parents=[common])
    p_s_add.add_argument("handles", nargs="+", help="X handles (with or without @)")
    p_s_add.set_defaults(handler=_cmd_skipped_add)

    p_s_rm = skip_sub.add_parser("remove", help="Remove one X handle from the skipped list", parents=[common])
    p_s_rm.add_argument("handle", help="X handle to remove")
    p_s_rm.set_defaults(handler=_cmd_skipped_remove)

    # brief suggestions
    p_brief = sub.add_parser("brief", help="Generate checked product-brief suggestions from a URL", parents=[common])
    brief_sub = p_brief.add_subparsers(dest="brief_command", required=True)

    p_b_cost = brief_sub.add_parser("cost", help="Show worst-case cost estimate for brief suggestions", parents=[common])
    p_b_cost.set_defaults(handler=_cmd_brief_cost)

    p_b_suggest = brief_sub.add_parser("suggest", help="Fetch product URL and suggest brief additions", parents=[common])
    p_b_suggest.add_argument("product_url", help="Product https:// URL")
    p_b_suggest.add_argument("--product-brief", default=None, help="Existing product brief text")
    p_b_suggest.add_argument("--brief-file", default=None, help="Path to existing product brief file")
    p_b_suggest.add_argument("--product-name", default=None, help="Optional product name")
    p_b_suggest.set_defaults(handler=_cmd_brief_suggest)

    return parser


def run_cli(
    argv: Optional[Sequence[str]] = None,
    *,
    client: Optional[httpx.Client] = None,
    stdout: Optional[TextIO] = None,
    stderr: Optional[TextIO] = None,
    open_browser: Callable[[str], bool] = webbrowser.open,
    copy_clipboard: Callable[[str], bool] = _copy_to_clipboard,
) -> int:
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr
    parser = build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else EXIT_USAGE_OR_CONN

    if not hasattr(args, "api_url"):
        args.api_url = os.environ.get("XCF_API_URL", DEFAULT_API_URL)
    if not hasattr(args, "json"):
        args.json = False

    owns_client = client is None
    http_client = (
        httpx.Client(base_url=args.api_url.rstrip("/"), timeout=DEFAULT_TIMEOUT_SEC)
        if owns_client
        else client
    )
    try:
        payload, text, exit_code = args.handler(
            args,
            http_client,
            open_browser=open_browser,
            copy_clipboard=copy_clipboard,
        )
        if args.json:
            print(json.dumps(payload, indent=2, sort_keys=True), file=out)
        else:
            print(text, file=out)
        return exit_code
    except CliError as exc:
        if args.json:
            print(json.dumps(exc.payload, indent=2, sort_keys=True), file=err)
        else:
            print(f"Error [{exc.code}]: {exc.message}", file=err)
        return exc.exit_code
    finally:
        if owns_client:
            http_client.close()


def main() -> None:
    sys.exit(run_cli())


if __name__ == "__main__":
    main()
