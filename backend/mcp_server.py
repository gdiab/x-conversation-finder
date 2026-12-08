"""Zero-extra-dependency stdio MCP (Model Context Protocol) server for x-conversation-finder.

Implements newline-delimited JSON-RPC 2.0 over stdin/stdout using only the Python
standard library and `httpx`, wrapping the local FastAPI API (`backend/api.py`).

Design invariants:
- Never writes logs or diagnostics to stdout (stderr only).
- URL-encodes all workflow IDs and handles with `quote(value, safe="")`.
- Auto-generates UUID4 `client_request_id` on mutating requests when omitted.
- Preserves ADR-0004 by default: `xcf_approve_review` and `xcf_confirm_posted`
  are NOT registered unless `--allow-approve` or `XCF_MCP_ALLOW_APPROVE=true` is set.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import logging
import os
import sys
import uuid
from typing import Any, Callable, Dict, List, Optional, Sequence, TextIO
from urllib.parse import quote

import httpx

DEFAULT_API_URL = "http://127.0.0.1:8000"
DEFAULT_TIMEOUT_SEC = 60.0
DEFAULT_PROTOCOL_VERSION = "2025-03-26"
SERVER_NAME = "x-conversation-finder"
SERVER_VERSION = "0.1.0"

# Standard JSON-RPC 2.0 error codes
ERR_PARSE = -32700
ERR_INVALID_REQUEST = -32600
ERR_METHOD_NOT_FOUND = -32601
ERR_INVALID_PARAMS = -32602
ERR_INTERNAL = -32603

APPROVE_GATED_TOOLS = frozenset({"xcf_approve_review", "xcf_confirm_posted"})
VALID_REVIEW_SORTS = frozenset({"priority", "newest", "confidence"})
TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on"})

logger = logging.getLogger(__name__)


class InvalidParamsError(Exception):
    """Raised when MCP tool call parameters are missing or invalid (-32602)."""


@dataclass(frozen=True)
class _ApiCallResult:
    status_code: Optional[int]
    data: Any
    headers: Optional[httpx.Headers]
    is_error: bool

    def to_mcp_result(self) -> Dict[str, Any]:
        return _mcp_tool_result(self.data, is_error=self.is_error)


@dataclass(frozen=True)
class _ToolSpec:
    name: str
    description: str
    input_schema: Dict[str, Any]
    handler: Callable[[Dict[str, Any]], Dict[str, Any]]

    def to_descriptor(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
        }


def _encode_id(value: str) -> str:
    return quote(value, safe="")


def _env_flag(name: str) -> bool:
    raw = os.environ.get(name)
    return raw is not None and raw.strip().lower() in TRUTHY_ENV_VALUES


def _mcp_tool_result(payload: Any, *, is_error: bool = False) -> Dict[str, Any]:
    text = json.dumps(payload, indent=2, sort_keys=True)
    return {
        "content": [{"type": "text", "text": text}],
        "isError": bool(is_error),
    }


def _jsonrpc_result(req_id: Any, result: Dict[str, Any]) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str, data: Any = None) -> Dict[str, Any]:
    err: Dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _valid_request_id(value: Any) -> Any:
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    return None


# ---------- Argument validation helpers ----------


def _require_str(args: Dict[str, Any], key: str, *, allow_empty: bool = False) -> str:
    if key not in args or args[key] is None:
        raise InvalidParamsError(f"Missing required parameter '{key}'")
    value = args[key]
    if not isinstance(value, str):
        raise InvalidParamsError(f"Parameter '{key}' must be a string")
    if not allow_empty and not value.strip():
        raise InvalidParamsError(f"Parameter '{key}' must not be empty")
    return value


def _optional_str(args: Dict[str, Any], key: str) -> Optional[str]:
    if key not in args or args[key] is None:
        return None
    value = args[key]
    if not isinstance(value, str):
        raise InvalidParamsError(f"Parameter '{key}' must be a string")
    return value


def _optional_bool(args: Dict[str, Any], key: str, *, default: bool = False) -> bool:
    if key not in args or args[key] is None:
        return default
    value = args[key]
    if not isinstance(value, bool):
        raise InvalidParamsError(f"Parameter '{key}' must be a boolean")
    return value


def _optional_int(args: Dict[str, Any], key: str) -> Optional[int]:
    if key not in args or args[key] is None:
        return None
    value = args[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidParamsError(f"Parameter '{key}' must be an integer")
    return value


def _optional_float(args: Dict[str, Any], key: str) -> Optional[float]:
    if key not in args or args[key] is None:
        return None
    value = args[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidParamsError(f"Parameter '{key}' must be a number")
    return float(value)


def _require_str_list(args: Dict[str, Any], key: str, *, allow_empty: bool = False) -> List[str]:
    if key not in args or args[key] is None:
        raise InvalidParamsError(f"Missing required parameter '{key}'")
    value = args[key]
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise InvalidParamsError(f"Parameter '{key}' must be a list of strings")
    if not allow_empty and not value:
        raise InvalidParamsError(f"Parameter '{key}' must not be empty")
    return value


def _optional_str_list(args: Dict[str, Any], key: str) -> List[str]:
    if key not in args or args[key] is None:
        return []
    value = args[key]
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise InvalidParamsError(f"Parameter '{key}' must be a list of strings")
    return value


def _optional_related_links(args: Dict[str, Any]) -> List[Dict[str, str]]:
    """The related_links parameter (issue #65): a list of {url, about}
    objects with string values; the API validates the values."""
    value = args.get("related_links")
    if value is None:
        return []
    if not isinstance(value, list) or not all(
        isinstance(item, dict) and set(item) == {"url", "about"}
        and all(isinstance(v, str) for v in item.values())
        for item in value
    ):
        raise InvalidParamsError("Parameter 'related_links' must be a list of {url, about} string objects")
    return [{"url": item["url"], "about": item["about"]} for item in value]


def _empty_schema() -> Dict[str, Any]:
    return {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    }


# ---------- MCP Server ----------


class McpServer:
    """Stateless JSON-RPC 2.0 MCP server delegating tool calls to the local FastAPI API."""

    def __init__(
        self,
        client: Optional[httpx.Client] = None,
        *,
        api_url: str = DEFAULT_API_URL,
        allow_approve: bool = False,
        timeout_sec: float = DEFAULT_TIMEOUT_SEC,
    ) -> None:
        self._owns_client = client is None
        self._client = (
            httpx.Client(base_url=api_url.rstrip("/"), timeout=timeout_sec)
            if client is None
            else client
        )
        self.allow_approve = bool(allow_approve)
        self._tools: Dict[str, _ToolSpec] = {}
        self._register_tools()

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "McpServer":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # ---------- HTTP helper ----------

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
        ok_statuses: Sequence[int] = (200,),
        passthrough_error_statuses: Sequence[int] = (),
    ) -> _ApiCallResult:
        try:
            response = self._client.request(method, path, params=params, json=json_body)
        except httpx.HTTPError as exc:
            return _ApiCallResult(
                status_code=None,
                data={
                    "code": "connection_error",
                    "detail": f"Could not reach API at {self._client.base_url}: {exc}",
                },
                headers=None,
                is_error=True,
            )

        try:
            data = response.json()
        except ValueError:
            data = {
                "code": "invalid_response",
                "detail": response.text or f"HTTP {response.status_code}",
            }

        if response.status_code in ok_statuses:
            return _ApiCallResult(
                status_code=response.status_code,
                data=data,
                headers=response.headers,
                is_error=False,
            )

        if response.status_code in passthrough_error_statuses and isinstance(data, dict):
            return _ApiCallResult(
                status_code=response.status_code,
                data=data,
                headers=response.headers,
                is_error=True,
            )

        if isinstance(data, dict):
            payload: Dict[str, Any] = {"status_code": response.status_code, **data}
            payload.setdefault("code", f"http_{response.status_code}")
            payload.setdefault("detail", str(data.get("message") or f"HTTP {response.status_code}"))
        else:
            payload = {
                "status_code": response.status_code,
                "code": f"http_{response.status_code}",
                "detail": str(data),
            }

        return _ApiCallResult(
            status_code=response.status_code,
            data=payload,
            headers=response.headers,
            is_error=True,
        )

    # ---------- Tool catalog ----------

    def _add_tool(
        self,
        name: str,
        description: str,
        input_schema: Dict[str, Any],
        handler: Callable[[Dict[str, Any]], Dict[str, Any]],
    ) -> None:
        self._tools[name] = _ToolSpec(
            name=name,
            description=description,
            input_schema=input_schema,
            handler=handler,
        )

    def _register_tools(self) -> None:
        self._add_tool(
            "xcf_health",
            "Check readiness of the local FastAPI API, Temporal connection, SQLite database, and configured adapters.",
            _empty_schema(),
            self._tool_health,
        )
        self._add_tool(
            "xcf_budget",
            "Get today's X read spend, inference spend, daily caps, and kill switch status.",
            _empty_schema(),
            self._tool_budget,
        )
        self._add_tool(
            "xcf_list_watches",
            "List running topic watches with search health flags and recently failed watches.",
            _empty_schema(),
            self._tool_list_watches,
        )
        self._add_tool(
            "xcf_get_watch",
            "Inspect one topic watch by workflow ID (watch:<account>:<topic>).",
            {
                "type": "object",
                "properties": {
                    "workflow_id": {
                        "type": "string",
                        "description": "Watch workflow ID (watch:<account>:<topic>).",
                    },
                },
                "required": ["workflow_id"],
                "additionalProperties": False,
            },
            self._tool_get_watch,
        )
        self._add_tool(
            "xcf_start_watch",
            "Start a topic watch workflow to continuously find relevant X conversations.",
            {
                "type": "object",
                "properties": {
                    "account": {
                        "type": "string",
                        "description": "Watched X account handle (with or without leading @).",
                    },
                    "topic": {
                        "type": "string",
                        "description": "Topic label (max 100 chars).",
                    },
                    "query": {
                        "type": "string",
                        "description": "X search query (max 512 chars).",
                    },
                    "product_brief": {
                        "type": "string",
                        "description": "Product brief describing grounded product facts.",
                    },
                    "product_name": {
                        "type": "string",
                        "description": "Primary product name (required).",
                    },
                    "product_url": {
                        "type": "string",
                        "description": "Product https:// URL.",
                    },
                    "product_aliases": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional alternative product names.",
                    },
                    "key_features": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional short key feature terms.",
                    },
                    "related_links": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "url": {"type": "string", "description": "https:// URL."},
                                "about": {"type": "string", "description": "One-line note on what it covers."},
                            },
                            "required": ["url", "about"],
                            "additionalProperties": False,
                        },
                        "description": (
                            "Optional related links (at most 8). A draft that names the product ends with "
                            "the one whose note fits the post, instead of the product URL."
                        ),
                    },
                },
                "required": [
                    "account",
                    "topic",
                    "query",
                    "product_brief",
                    "product_name",
                    "product_url",
                ],
                "additionalProperties": False,
            },
            self._tool_start_watch,
        )
        self._add_tool(
            "xcf_stop_watch",
            "Send a stop signal to a running topic watch workflow.",
            {
                "type": "object",
                "properties": {
                    "workflow_id": {
                        "type": "string",
                        "description": "Watch workflow ID (watch:<account>:<topic>).",
                    },
                },
                "required": ["workflow_id"],
                "additionalProperties": False,
            },
            self._tool_stop_watch,
        )
        self._add_tool(
            "xcf_start_review",
            "Start an on-demand review workflow for a single X post URL or numeric post ID (metered and text-free).",
            {
                "type": "object",
                "properties": {
                    "post_url_or_id": {
                        "type": "string",
                        "description": "X status URL (https://x.com/.../status/<id>) or numeric post ID.",
                    },
                    "account": {
                        "type": "string",
                        "description": "Watched X account handle (with or without leading @).",
                    },
                    "topic": {
                        "type": "string",
                        "description": "Topic label (max 100 chars).",
                    },
                    "product_brief": {
                        "type": "string",
                        "description": "Product brief describing grounded product facts.",
                    },
                    "product_name": {
                        "type": "string",
                        "description": "Primary product name (required).",
                    },
                    "product_url": {
                        "type": "string",
                        "description": "Product https:// URL.",
                    },
                    "product_aliases": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional alternative product names.",
                    },
                    "key_features": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional short key feature terms.",
                    },
                    "related_links": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "url": {"type": "string", "description": "https:// URL."},
                                "about": {"type": "string", "description": "One-line note on what it covers."},
                            },
                            "required": ["url", "about"],
                            "additionalProperties": False,
                        },
                        "description": (
                            "Optional related links (at most 8). A draft that names the product ends with "
                            "the one whose note fits the post, instead of the product URL."
                        ),
                    },
                },
                "required": [
                    "post_url_or_id",
                    "account",
                    "topic",
                    "product_brief",
                    "product_name",
                    "product_url",
                ],
                "additionalProperties": False,
            },
            self._tool_start_review,
        )
        self._add_tool(
            "xcf_search_once",
            "Run a one-shot X search and fan out deduplicated review workflows without starting a persistent watch.",
            {
                "type": "object",
                "properties": {
                    "account": {
                        "type": "string",
                        "description": "Watched X account handle (with or without leading @).",
                    },
                    "topic": {
                        "type": "string",
                        "description": "Topic label (max 100 chars).",
                    },
                    "query": {
                        "type": "string",
                        "description": "X search query (max 512 chars).",
                    },
                    "product_brief": {
                        "type": "string",
                        "description": "Product brief describing grounded product facts.",
                    },
                    "product_name": {
                        "type": "string",
                        "description": "Primary product name (required).",
                    },
                    "product_url": {
                        "type": "string",
                        "description": "Product https:// URL.",
                    },
                    "product_aliases": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional alternative product names.",
                    },
                    "key_features": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional short key feature terms.",
                    },
                    "related_links": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "url": {"type": "string", "description": "https:// URL."},
                                "about": {"type": "string", "description": "One-line note on what it covers."},
                            },
                            "required": ["url", "about"],
                            "additionalProperties": False,
                        },
                        "description": (
                            "Optional related links (at most 8). A draft that names the product ends with "
                            "the one whose note fits the post, instead of the product URL."
                        ),
                    },
                    "max_results": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 100,
                        "description": "Optional maximum number of posts to fetch (1-100).",
                    },
                },
                "required": [
                    "account",
                    "topic",
                    "query",
                    "product_brief",
                    "product_name",
                    "product_url",
                ],
                "additionalProperties": False,
            },
            self._tool_search_once,
        )
        self._add_tool(
            "xcf_list_reviews",
            "List review cards (compact summaries sorted by priority by default) with optional filtering and pagination.",
            {
                "type": "object",
                "properties": {
                    "status": {
                        "type": "string",
                        "description": "Filter by status (pending, approved, confirmed, skipped, expired, active).",
                    },
                    "account": {
                        "type": "string",
                        "description": "Filter by watched account handle.",
                    },
                    "topic": {
                        "type": "string",
                        "description": "Filter by matched topic substring.",
                    },
                    "min_confidence": {
                        "type": "number",
                        "minimum": 0.0,
                        "maximum": 1.0,
                        "description": "Minimum confidence score (0.0 to 1.0).",
                    },
                    "sort": {
                        "type": "string",
                        "enum": ["priority", "newest", "confidence"],
                        "default": "priority",
                        "description": "Sort order (default: priority).",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 500,
                        "description": "Maximum number of review cards to return.",
                    },
                    "offset": {
                        "type": "integer",
                        "minimum": 0,
                        "description": "Pagination offset.",
                    },
                    "full": {
                        "type": "boolean",
                        "default": False,
                        "description": "When true, return full card payloads instead of compact summaries.",
                    },
                },
                "additionalProperties": False,
            },
            self._tool_list_reviews,
        )
        self._add_tool(
            "xcf_get_review",
            "Get full details for a single review card by workflow ID.",
            {
                "type": "object",
                "properties": {
                    "workflow_id": {
                        "type": "string",
                        "description": "Review workflow ID (review:<account>:<post_id>).",
                    },
                },
                "required": ["workflow_id"],
                "additionalProperties": False,
            },
            self._tool_get_review,
        )
        self._add_tool(
            "xcf_edit_review",
            "Edit a review's draft text and run the evidence claim gate on the edited draft.",
            {
                "type": "object",
                "properties": {
                    "workflow_id": {
                        "type": "string",
                        "description": "Review workflow ID.",
                    },
                    "new_text": {
                        "type": "string",
                        "description": "Replacement draft text.",
                    },
                    "client_request_id": {
                        "type": "string",
                        "description": "Optional idempotency key (auto-generated UUID4 if omitted).",
                    },
                },
                "required": ["workflow_id", "new_text"],
                "additionalProperties": False,
            },
            self._tool_edit_review,
        )
        self._add_tool(
            "xcf_nudge_review",
            "Request an evidence-gated LLM redraft of a review with a steering instruction.",
            {
                "type": "object",
                "properties": {
                    "workflow_id": {
                        "type": "string",
                        "description": "Review workflow ID.",
                    },
                    "instruction": {
                        "type": "string",
                        "description": "Redraft instruction (e.g. 'make it shorter').",
                    },
                    "client_request_id": {
                        "type": "string",
                        "description": "Optional idempotency key (auto-generated UUID4 if omitted).",
                    },
                },
                "required": ["workflow_id", "instruction"],
                "additionalProperties": False,
            },
            self._tool_nudge_review,
        )
        self._add_tool(
            "xcf_skip_review",
            "Skip a review with a reason.",
            {
                "type": "object",
                "properties": {
                    "workflow_id": {
                        "type": "string",
                        "description": "Review workflow ID.",
                    },
                    "reason": {
                        "type": "string",
                        "description": "Reason for skipping this review.",
                    },
                    "client_request_id": {
                        "type": "string",
                        "description": "Optional idempotency key (auto-generated UUID4 if omitted).",
                    },
                },
                "required": ["workflow_id", "reason"],
                "additionalProperties": False,
            },
            self._tool_skip_review,
        )
        self._add_tool(
            "xcf_get_reply_intent",
            "Get the current draft and pre-filled X Web Intent reply URL for manual posting by the founder (ADR-0004).",
            {
                "type": "object",
                "properties": {
                    "workflow_id": {
                        "type": "string",
                        "description": "Review workflow ID.",
                    },
                },
                "required": ["workflow_id"],
                "additionalProperties": False,
            },
            self._tool_get_reply_intent,
        )
        self._add_tool(
            "xcf_list_skipped_accounts",
            "List X handles globally excluded from topic watch searches.",
            _empty_schema(),
            self._tool_list_skipped_accounts,
        )
        self._add_tool(
            "xcf_add_skipped_accounts",
            "Add one or more X handles to the global skipped-accounts list.",
            {
                "type": "object",
                "properties": {
                    "handles": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                        "description": "X handles to skip (with or without leading @).",
                    },
                },
                "required": ["handles"],
                "additionalProperties": False,
            },
            self._tool_add_skipped_accounts,
        )
        self._add_tool(
            "xcf_remove_skipped_account",
            "Remove one X handle from the global skipped-accounts list.",
            {
                "type": "object",
                "properties": {
                    "handle": {
                        "type": "string",
                        "description": "X handle to remove (with or without leading @).",
                    },
                },
                "required": ["handle"],
                "additionalProperties": False,
            },
            self._tool_remove_skipped_account,
        )
        self._add_tool(
            "xcf_suggest_brief",
            "Fetch a product URL and generate checked product-brief addition suggestions.",
            {
                "type": "object",
                "properties": {
                    "product_url": {
                        "type": "string",
                        "description": "Product https:// URL to fetch.",
                    },
                    "product_brief": {
                        "type": "string",
                        "description": "Optional existing product brief text.",
                    },
                    "product_name": {
                        "type": "string",
                        "description": "Optional product name.",
                    },
                },
                "required": ["product_url"],
                "additionalProperties": False,
            },
            self._tool_suggest_brief,
        )
        self._add_tool(
            "xcf_brief_suggestion_cost",
            "Get the worst-case cost estimate for one brief suggestion call.",
            _empty_schema(),
            self._tool_brief_suggestion_cost,
        )

        if self.allow_approve:
            self._add_tool(
                "xcf_approve_review",
                "Approve a review draft (founder-only per ADR-0004; enabled via --allow-approve / XCF_MCP_ALLOW_APPROVE=true).",
                {
                    "type": "object",
                    "properties": {
                        "workflow_id": {
                            "type": "string",
                            "description": "Review workflow ID.",
                        },
                        "posted_url": {
                            "type": "string",
                            "description": "URL of the manually posted reply on X.",
                        },
                        "draft_text": {
                            "type": "string",
                            "description": "Expected draft text (auto-fetched via /reply-intent if omitted).",
                        },
                        "draft_gate_state": {
                            "type": ["string", "null"],
                            "description": "Expected edited_text_gate_state (auto-fetched when draft_text is omitted).",
                        },
                        "post_anyway": {
                            "type": "boolean",
                            "default": False,
                            "description": "Override a failed edited-text claim gate.",
                        },
                        "confirm": {
                            "type": "boolean",
                            "default": False,
                            "description": "When true, also call confirm_posted with posted_url.",
                        },
                        "client_request_id": {
                            "type": "string",
                            "description": "Optional idempotency key (auto-generated UUID4 if omitted).",
                        },
                    },
                    "required": ["workflow_id", "posted_url"],
                    "additionalProperties": False,
                },
                self._tool_approve_review,
            )
            self._add_tool(
                "xcf_confirm_posted",
                "Confirm a manually posted reply URL to start follow-up tracking (ADR-0004).",
                {
                    "type": "object",
                    "properties": {
                        "workflow_id": {
                            "type": "string",
                            "description": "Review workflow ID.",
                        },
                        "reply_url": {
                            "type": "string",
                            "description": "URL of the manually posted reply on X.",
                        },
                        "client_request_id": {
                            "type": "string",
                            "description": "Optional idempotency key (auto-generated UUID4 if omitted).",
                        },
                    },
                    "required": ["workflow_id", "reply_url"],
                    "additionalProperties": False,
                },
                self._tool_confirm_posted,
            )

    # ---------- Tool implementations ----------

    def _tool_health(self, args: Dict[str, Any]) -> Dict[str, Any]:
        res = self._request_json(
            "GET",
            "/api/health",
            ok_statuses=(200,),
            passthrough_error_statuses=(503,),
        )
        return res.to_mcp_result()

    def _tool_budget(self, args: Dict[str, Any]) -> Dict[str, Any]:
        return self._request_json("GET", "/api/budget").to_mcp_result()

    def _tool_list_watches(self, args: Dict[str, Any]) -> Dict[str, Any]:
        return self._request_json("GET", "/api/watches").to_mcp_result()

    def _tool_get_watch(self, args: Dict[str, Any]) -> Dict[str, Any]:
        workflow_id = _require_str(args, "workflow_id")
        return self._request_json("GET", f"/api/watches/{_encode_id(workflow_id)}").to_mcp_result()

    def _tool_start_watch(self, args: Dict[str, Any]) -> Dict[str, Any]:
        body = {
            "account": _require_str(args, "account"),
            "topic": _require_str(args, "topic"),
            "query": _require_str(args, "query"),
            "product_brief": _require_str(args, "product_brief"),
            "product_name": _require_str(args, "product_name"),
            "product_aliases": _optional_str_list(args, "product_aliases"),
            "key_features": _optional_str_list(args, "key_features"),
            "product_url": _require_str(args, "product_url"),
            "related_links": _optional_related_links(args),
        }
        return self._request_json("POST", "/api/watch/start", json_body=body).to_mcp_result()

    def _tool_stop_watch(self, args: Dict[str, Any]) -> Dict[str, Any]:
        workflow_id = _require_str(args, "workflow_id")
        return self._request_json(
            "POST", f"/api/watches/{_encode_id(workflow_id)}/stop"
        ).to_mcp_result()

    def _tool_start_review(self, args: Dict[str, Any]) -> Dict[str, Any]:
        body = {
            "post_url_or_id": _require_str(args, "post_url_or_id"),
            "account": _require_str(args, "account"),
            "topic": _require_str(args, "topic"),
            "product_brief": _require_str(args, "product_brief"),
            "product_name": _require_str(args, "product_name"),
            "product_aliases": _optional_str_list(args, "product_aliases"),
            "key_features": _optional_str_list(args, "key_features"),
            "product_url": _require_str(args, "product_url"),
            "related_links": _optional_related_links(args),
        }
        return self._request_json("POST", "/api/reviews/start", json_body=body).to_mcp_result()

    def _tool_search_once(self, args: Dict[str, Any]) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "account": _require_str(args, "account"),
            "topic": _require_str(args, "topic"),
            "query": _require_str(args, "query"),
            "product_brief": _require_str(args, "product_brief"),
            "product_name": _require_str(args, "product_name"),
            "product_aliases": _optional_str_list(args, "product_aliases"),
            "key_features": _optional_str_list(args, "key_features"),
            "product_url": _require_str(args, "product_url"),
            "related_links": _optional_related_links(args),
        }
        max_results = _optional_int(args, "max_results")
        if max_results is not None:
            body["max_results"] = max_results
        return self._request_json("POST", "/api/search/once", json_body=body).to_mcp_result()

    def _tool_list_reviews(self, args: Dict[str, Any]) -> Dict[str, Any]:
        params: Dict[str, Any] = {}
        status_val = _optional_str(args, "status")
        if status_val:
            params["status"] = status_val
        account = _optional_str(args, "account")
        if account:
            params["account"] = account
        topic = _optional_str(args, "topic")
        if topic:
            params["topic"] = topic
        min_confidence = _optional_float(args, "min_confidence")
        if min_confidence is not None:
            params["min_confidence"] = min_confidence
        sort = _optional_str(args, "sort")
        if sort is None:
            sort = "priority"
        elif sort not in VALID_REVIEW_SORTS:
            raise InvalidParamsError(
                f"Parameter 'sort' must be one of: {', '.join(sorted(VALID_REVIEW_SORTS))}"
            )
        params["sort"] = sort
        offset = _optional_int(args, "offset")
        if offset is not None:
            params["offset"] = offset
        limit = _optional_int(args, "limit")
        if limit is not None:
            params["limit"] = limit
        full = _optional_bool(args, "full", default=False)
        if not full:
            params["compact"] = "true"

        res = self._request_json("GET", "/api/reviews", params=params)
        if not res.is_error and isinstance(res.data, dict) and res.headers is not None:
            total_count = res.headers.get("x-total-count")
            if total_count is not None:
                try:
                    payload = {**res.data, "total_count": int(total_count)}
                    return _mcp_tool_result(payload, is_error=False)
                except ValueError:
                    pass
        return res.to_mcp_result()

    def _tool_get_review(self, args: Dict[str, Any]) -> Dict[str, Any]:
        workflow_id = _require_str(args, "workflow_id")
        return self._request_json("GET", f"/api/reviews/{_encode_id(workflow_id)}").to_mcp_result()

    def _tool_edit_review(self, args: Dict[str, Any]) -> Dict[str, Any]:
        workflow_id = _require_str(args, "workflow_id")
        new_text = _require_str(args, "new_text", allow_empty=True)
        req_id = _optional_str(args, "client_request_id") or str(uuid.uuid4())
        return self._request_json(
            "POST",
            f"/api/reviews/{_encode_id(workflow_id)}/edit",
            json_body={"new_text": new_text, "client_request_id": req_id},
        ).to_mcp_result()

    def _tool_nudge_review(self, args: Dict[str, Any]) -> Dict[str, Any]:
        workflow_id = _require_str(args, "workflow_id")
        instruction = _require_str(args, "instruction")
        req_id = _optional_str(args, "client_request_id") or str(uuid.uuid4())
        return self._request_json(
            "POST",
            f"/api/reviews/{_encode_id(workflow_id)}/nudge",
            json_body={"instruction": instruction, "client_request_id": req_id},
        ).to_mcp_result()

    def _tool_skip_review(self, args: Dict[str, Any]) -> Dict[str, Any]:
        workflow_id = _require_str(args, "workflow_id")
        reason = _require_str(args, "reason")
        req_id = _optional_str(args, "client_request_id") or str(uuid.uuid4())
        return self._request_json(
            "POST",
            f"/api/reviews/{_encode_id(workflow_id)}/skip",
            json_body={"reason": reason, "client_request_id": req_id},
        ).to_mcp_result()

    def _tool_get_reply_intent(self, args: Dict[str, Any]) -> Dict[str, Any]:
        workflow_id = _require_str(args, "workflow_id")
        return self._request_json(
            "GET", f"/api/reviews/{_encode_id(workflow_id)}/reply-intent"
        ).to_mcp_result()

    def _tool_list_skipped_accounts(self, args: Dict[str, Any]) -> Dict[str, Any]:
        return self._request_json("GET", "/api/settings/skipped-accounts").to_mcp_result()

    def _tool_add_skipped_accounts(self, args: Dict[str, Any]) -> Dict[str, Any]:
        handles = _require_str_list(args, "handles")
        return self._request_json(
            "POST",
            "/api/settings/skipped-accounts",
            json_body={"handles": handles},
        ).to_mcp_result()

    def _tool_remove_skipped_account(self, args: Dict[str, Any]) -> Dict[str, Any]:
        raw_handle = _require_str(args, "handle")
        handle = raw_handle.strip().lstrip("@")
        if not handle:
            raise InvalidParamsError("Parameter 'handle' must not be empty")
        return self._request_json(
            "DELETE", f"/api/settings/skipped-accounts/{_encode_id(handle)}"
        ).to_mcp_result()

    def _tool_suggest_brief(self, args: Dict[str, Any]) -> Dict[str, Any]:
        product_url = _require_str(args, "product_url")
        product_brief = _optional_str(args, "product_brief") or ""
        product_name = _optional_str(args, "product_name")
        body: Dict[str, Any] = {
            "product_url": product_url,
            "product_brief": product_brief,
        }
        if product_name:
            body["product_name"] = product_name
        return self._request_json(
            "POST", "/api/brief/suggestions", json_body=body
        ).to_mcp_result()

    def _tool_brief_suggestion_cost(self, args: Dict[str, Any]) -> Dict[str, Any]:
        return self._request_json("GET", "/api/brief/suggestions/cost").to_mcp_result()

    def _tool_approve_review(self, args: Dict[str, Any]) -> Dict[str, Any]:
        workflow_id = _require_str(args, "workflow_id")
        posted_url = _require_str(args, "posted_url")
        draft_text = _optional_str(args, "draft_text")
        draft_gate_state = _optional_str(args, "draft_gate_state")
        post_anyway = _optional_bool(args, "post_anyway", default=False)
        confirm = _optional_bool(args, "confirm", default=False)
        explicit_req_id = _optional_str(args, "client_request_id")
        req_id = explicit_req_id or str(uuid.uuid4())

        encoded = _encode_id(workflow_id)
        if draft_text is None:
            intent_res = self._request_json("GET", f"/api/reviews/{encoded}/reply-intent")
            if intent_res.is_error:
                return intent_res.to_mcp_result()
            if not isinstance(intent_res.data, dict) or "draft_text" not in intent_res.data:
                return _mcp_tool_result(
                    {"code": "invalid_response", "detail": "reply-intent response missing draft_text"},
                    is_error=True,
                )
            draft_text = intent_res.data["draft_text"]
            if draft_gate_state is None:
                draft_gate_state = intent_res.data.get("draft_gate_state")

        if draft_gate_state == "null":
            draft_gate_state = None

        approve_res = self._request_json(
            "POST",
            f"/api/reviews/{encoded}/approve",
            json_body={
                "posted_url": posted_url,
                "client_request_id": req_id,
                "post_anyway": post_anyway,
                "draft_text": draft_text,
                "draft_gate_state": draft_gate_state,
            },
        )
        if approve_res.is_error or not confirm:
            return approve_res.to_mcp_result()

        confirm_id = f"{explicit_req_id}:confirm" if explicit_req_id else str(uuid.uuid4())
        confirm_res = self._request_json(
            "POST",
            f"/api/reviews/{encoded}/confirm_posted",
            json_body={"reply_url": posted_url, "client_request_id": confirm_id},
        )
        if confirm_res.is_error:
            err_payload = (
                {**confirm_res.data, "approve": approve_res.data}
                if isinstance(confirm_res.data, dict)
                else {"detail": str(confirm_res.data), "approve": approve_res.data}
            )
            return _mcp_tool_result(err_payload, is_error=True)

        return _mcp_tool_result(
            {"approve": approve_res.data, "confirm": confirm_res.data},
            is_error=False,
        )

    def _tool_confirm_posted(self, args: Dict[str, Any]) -> Dict[str, Any]:
        workflow_id = _require_str(args, "workflow_id")
        reply_url = _require_str(args, "reply_url")
        req_id = _optional_str(args, "client_request_id") or str(uuid.uuid4())
        return self._request_json(
            "POST",
            f"/api/reviews/{_encode_id(workflow_id)}/confirm_posted",
            json_body={"reply_url": reply_url, "client_request_id": req_id},
        ).to_mcp_result()

    # ---------- MCP / JSON-RPC dispatch ----------

    def list_tools(self) -> List[Dict[str, Any]]:
        return [spec.to_descriptor() for spec in self._tools.values()]

    def call_tool(self, name: str, arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if not isinstance(name, str) or not name:
            raise InvalidParamsError("Tool 'name' must be a non-empty string")
        if arguments is None:
            args: Dict[str, Any] = {}
        elif isinstance(arguments, dict):
            args = arguments
        else:
            raise InvalidParamsError("Tool 'arguments' must be an object")

        spec = self._tools.get(name)
        if spec is None:
            if name in APPROVE_GATED_TOOLS and not self.allow_approve:
                raise InvalidParamsError(
                    f"Tool '{name}' is disabled by default (ADR-0004: founder posts by hand). "
                    "Pass --allow-approve or set XCF_MCP_ALLOW_APPROVE=true to enable it."
                )
            raise InvalidParamsError(f"Unknown tool: {name}")

        return spec.handler(args)

    def handle_message(self, message: Any) -> Optional[Dict[str, Any]]:
        if not isinstance(message, dict):
            return _jsonrpc_error(None, ERR_INVALID_REQUEST, "Invalid Request: expected JSON object")

        is_notification = "id" not in message
        req_id = _valid_request_id(message.get("id")) if not is_notification else None

        if message.get("jsonrpc") != "2.0":
            return _jsonrpc_error(req_id, ERR_INVALID_REQUEST, "Invalid Request: 'jsonrpc' must be '2.0'")

        method = message.get("method")
        if not isinstance(method, str) or not method:
            return _jsonrpc_error(req_id, ERR_INVALID_REQUEST, "Invalid Request: 'method' must be a string")

        params = message.get("params")
        if params is not None and not isinstance(params, dict):
            if is_notification:
                return None
            return _jsonrpc_error(req_id, ERR_INVALID_PARAMS, "Invalid params: 'params' must be an object")
        params_dict: Dict[str, Any] = params if params is not None else {}

        if method == "notifications/initialized":
            return None

        if is_notification:
            return None

        try:
            if method == "initialize":
                requested_version = params_dict.get("protocolVersion")
                protocol_version = (
                    requested_version
                    if isinstance(requested_version, str) and requested_version.strip()
                    else DEFAULT_PROTOCOL_VERSION
                )
                return _jsonrpc_result(
                    req_id,
                    {
                        "protocolVersion": protocol_version,
                        "capabilities": {"tools": {}},
                        "serverInfo": {
                            "name": SERVER_NAME,
                            "version": SERVER_VERSION,
                        },
                    },
                )

            if method == "ping":
                return _jsonrpc_result(req_id, {})

            if method == "tools/list":
                return _jsonrpc_result(req_id, {"tools": self.list_tools()})

            if method == "tools/call":
                if "name" not in params_dict or not isinstance(params_dict.get("name"), str):
                    raise InvalidParamsError("Missing or invalid 'name' in tools/call params")
                tool_name = params_dict["name"]
                tool_args = params_dict.get("arguments")
                result = self.call_tool(tool_name, tool_args)
                return _jsonrpc_result(req_id, result)

            return _jsonrpc_error(req_id, ERR_METHOD_NOT_FOUND, f"Method not found: {method}")

        except InvalidParamsError as exc:
            return _jsonrpc_error(req_id, ERR_INVALID_PARAMS, str(exc))
        except Exception as exc:
            logger.exception("Unhandled error handling JSON-RPC method %s", method)
            return _jsonrpc_error(req_id, ERR_INTERNAL, f"Internal error: {exc}")

    def handle_line(self, line: str) -> Optional[Dict[str, Any]]:
        stripped = line.strip()
        if not stripped:
            return None
        try:
            payload = json.loads(stripped)
        except json.JSONDecodeError as exc:
            return _jsonrpc_error(None, ERR_PARSE, f"Parse error: {exc.msg}")
        return self.handle_message(payload)


def serve_stdio(
    server: McpServer,
    stdin: Optional[TextIO] = None,
    stdout: Optional[TextIO] = None,
) -> None:
    """Serve newline-delimited JSON-RPC 2.0 MCP messages from stdin to stdout."""
    in_stream = stdin if stdin is not None else sys.stdin
    out_stream = stdout if stdout is not None else sys.stdout

    for line in in_stream:
        if not line.strip():
            continue
        response = server.handle_line(line)
        if response is not None:
            out_stream.write(json.dumps(response, separators=(",", ":")) + "\n")
            out_stream.flush()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="xcf-mcp",
        description="Stdio MCP server for x-conversation-finder.",
    )
    parser.add_argument(
        "--api-url",
        default=None,
        help=f"Base URL of the local FastAPI API (default: $XCF_API_URL or {DEFAULT_API_URL})",
    )
    parser.add_argument(
        "--allow-approve",
        action="store_true",
        default=False,
        help="Expose xcf_approve_review and xcf_confirm_posted (disabled by default per ADR-0004; also controllable via XCF_MCP_ALLOW_APPROVE=true).",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> None:
    logging.basicConfig(
        level=logging.WARNING,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        stream=sys.stderr,
    )
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    api_url = args.api_url or os.environ.get("XCF_API_URL") or DEFAULT_API_URL
    allow_approve = bool(args.allow_approve) or _env_flag("XCF_MCP_ALLOW_APPROVE")

    try:
        with McpServer(api_url=api_url, allow_approve=allow_approve) as server:
            serve_stdio(server)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
