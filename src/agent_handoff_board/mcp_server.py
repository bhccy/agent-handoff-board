"""MCP server (stdio + Streamable HTTP) and JSON REST API for agent-handoff-board.

Transports
----------
* **stdio** - newline-delimited JSON-RPC 2.0 on stdin/stdout
  (``agent-handoff mcp --stdio``). Use this from Claude Code, Cursor, or any
  local MCP host that launches a subprocess.
* **Streamable HTTP** - ``POST /mcp`` speaks MCP JSON-RPC 2.0 (JSON or SSE
  response), ``GET /health`` reports liveness, and ``/api/*`` exposes the same
  board as a plain JSON REST API (``agent-handoff serve``). Use this with
  remote-MCP apps such as Claude Duet, Muse, Pickle, Vooy or Bird, usually
  through a tunnel.

Zero external dependencies: stdlib only.
"""

from __future__ import annotations

import hmac
import json
import sys
import uuid
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from . import __version__
from .errors import (
    AmbiguousId,
    AuthorizationError,
    ClaimConflict,
    HandoffError,
    HandoffNotFound,
    InvalidTransition,
    ValidationError,
)
from .store import (
    DEFAULT_BOARD,
    PRIORITIES,
    STATUSES,
    HandoffStore,
    _utc_now,
)

__all__ = [
    "DEFAULT_PROTOCOL_VERSION",
    "SERVER_NAME",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "TOOLS",
    "BoardHTTPServer",
    "BoardRPC",
    "call_tool",
    "create_http_server",
    "process_payload",
    "run_stdio",
    "serve_http",
]

SERVER_NAME = "agent-handoff-board"
SUPPORTED_PROTOCOL_VERSIONS: tuple[str, ...] = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = SUPPORTED_PROTOCOL_VERSIONS[0]

# JSON-RPC 2.0 error codes
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

_MAX_BODY_BYTES = 1_000_000

INSTRUCTIONS = (
    "Shared task, handoff and approval board for multiple AI agents. "
    "Workflow: call board_brief first to see what is waiting; use list_handoffs to find claimable work; "
    "call claim_handoff BEFORE doing any work (claiming is atomic - only one agent wins, so never duplicate "
    "claimed work); call complete_handoff with a result_summary when done. "
    "Items in 'needs_approval' are gated on a human: do not start them - the human approves or rejects them "
    "with approve_handoff. If work needs a human decision, post it with requires_approval=true and a clear "
    "decision_prompt, or call request_approval on a handoff you already claimed. "
    "There is no delete: use cancel_handoff to drop a handoff (with a reason), update_handoff to fix its "
    "fields while it is still active, and reopen_handoff to put a done or canceled handoff back to work."
)

# ---------------------------------------------------------------------------
# Tool definitions
# ---------------------------------------------------------------------------

_STATUS_ENUM = list(STATUSES) + ["active", "all"]

TOOLS: list[dict[str, Any]] = [
    {
        "name": "post_handoff",
        "description": (
            "Post a new handoff (task) to the shared board so another agent or the human can pick it up. "
            "Use requires_approval=true together with a decision_prompt when a human must approve the work "
            "before anyone starts it (the handoff then starts in 'needs_approval' and cannot be claimed)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Short imperative title (max 200 characters)."},
                "summary": {"type": "string", "description": "Context needed to do the work: details, links, constraints."},
                "from_agent": {"type": "string", "description": "Name of the agent posting the handoff (e.g. 'claude-duet', 'muse', 'pickle')."},
                "to_agent": {"type": "string", "description": "Intended receiving agent. Leave empty or '*' to let any agent claim it."},
                "board_id": {"type": "string", "default": DEFAULT_BOARD, "description": "Board to post on (default 'default')."},
                "priority": {"type": "string", "enum": list(PRIORITIES), "default": "normal"},
                "payload": {"type": "object", "description": "Optional JSON object with machine-readable data for the handoff."},
                "requires_approval": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true the handoff starts in 'needs_approval' and waits for a human decision.",
                },
                "decision_prompt": {
                    "type": "string",
                    "description": "The exact question the human must answer. Required when requires_approval is true.",
                },
            },
            "required": ["title"],
        },
    },
    {
        "name": "list_handoffs",
        "description": (
            "List handoffs on a board, ordered as a queue: open first, then in_progress, needs_approval, "
            "done, canceled; inside each status by priority (high first) then oldest first."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "board_id": {"type": "string", "default": DEFAULT_BOARD, "description": "Board id, or '*' for all boards."},
                "status": {
                    "description": "Filter by status: one of open, in_progress, needs_approval, done, canceled, active, all - or a list of them.",
                    "oneOf": [
                        {"type": "string", "enum": _STATUS_ENUM},
                        {"type": "array", "items": {"type": "string", "enum": _STATUS_ENUM}},
                    ],
                },
                "agent": {"type": "string", "description": "Only handoffs where this agent is the sender, the addressee or the claimer."},
                "priority": {"type": "string", "enum": list(PRIORITIES)},
                "search": {"type": "string", "description": "Case-insensitive text match on title and summary."},
                "limit": {"type": "integer", "default": 50, "minimum": 1, "maximum": 500},
            },
        },
    },
    {
        "name": "claim_handoff",
        "description": (
            "Atomically claim an 'open' handoff for an agent. Only one agent can win: if another agent "
            "already claimed it, or it is waiting for approval, or it is closed, the call fails with an "
            "error result explaining why. Claim before acting so work is never duplicated."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "handoff_id": {"type": "string", "description": "Handoff id (or unambiguous id prefix)."},
                "agent": {"type": "string", "description": "Name of the agent claiming the handoff."},
            },
            "required": ["handoff_id", "agent"],
        },
    },
    {
        "name": "request_approval",
        "description": (
            "Put an open or in_progress handoff on hold and ask the human a decision question. "
            "The handoff moves to 'needs_approval' until approve_handoff is called. If it was already "
            "claimed, approval returns it to 'in_progress' with the claim intact; rejection cancels it."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "handoff_id": {"type": "string", "description": "Handoff id (or unambiguous id prefix)."},
                "agent": {"type": "string", "description": "Agent asking (must be the claimer if in_progress)."},
                "decision_prompt": {"type": "string", "description": "The exact question the human must answer."},
            },
            "required": ["handoff_id", "agent", "decision_prompt"],
        },
    },
    {
        "name": "approve_handoff",
        "description": (
            "Record a human decision on a handoff in 'needs_approval'. 'approved' returns it to 'open' "
            "(or 'in_progress' if it was already claimed); 'rejected' cancels it ('canceled')."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "handoff_id": {"type": "string", "description": "Handoff id (or unambiguous id prefix)."},
                "decision": {"type": "string", "enum": ["approved", "rejected"], "description": "Human decision."},
                "decided_by": {"type": "string", "default": "human", "description": "Who made the decision."},
                "note": {"type": "string", "description": "Optional note explaining the decision."},
            },
            "required": ["handoff_id", "decision"],
        },
    },
    {
        "name": "complete_handoff",
        "description": (
            "Mark an in_progress handoff (claimed by this agent) as done and record what was achieved. "
            "Other agents will read result_summary from the board, so make it self-contained."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "handoff_id": {"type": "string", "description": "Handoff id (or unambiguous id prefix)."},
                "agent": {"type": "string", "description": "Agent that claimed the handoff."},
                "result_summary": {"type": "string", "description": "What was done, where the output is, anything still open."},
            },
            "required": ["handoff_id", "agent"],
        },
    },
    {
        "name": "board_brief",
        "description": (
            "Compact briefing of a board: counts by status, pending human approvals (with decision_prompt), "
            "open items ready to claim, in-progress items, recently completed items and per-agent counts. "
            "Call this first when you start or resume work."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "board_id": {"type": "string", "default": DEFAULT_BOARD, "description": "Board id (default 'default')."},
                "recent_limit": {
                    "type": "integer",
                    "default": 5,
                    "minimum": 0,
                    "maximum": 100,
                    "description": "How many recently completed handoffs to include (0-100, default 5).",
                },
            },
        },
    },
    {
        "name": "update_handoff",
        "description": (
            "Edit the fields of an open, in_progress or needs_approval handoff (title, summary, priority, "
            "to_agent, payload, decision_prompt). At least one field is required. A claimed handoff can only "
            "be edited by its claiming agent (pass agent). Closed (done/canceled) handoffs cannot be edited; "
            "reopen them first."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "handoff_id": {"type": "string", "description": "Handoff id (or unambiguous id prefix)."},
                "agent": {"type": "string", "description": "Agent making the edit (required for in_progress handoffs; must be the claimer)."},
                "title": {"type": "string", "description": "New title (max 200 characters)."},
                "summary": {"type": "string", "description": "New context text (empty string clears it)."},
                "priority": {"type": "string", "enum": list(PRIORITIES), "description": "New priority."},
                "to_agent": {"type": "string", "description": "New addressee (empty or '*' means anyone)."},
                "payload": {"type": "object", "description": "Replacement JSON object payload ({ } clears it)."},
                "decision_prompt": {"type": "string", "description": "New question for the human (required when the handoff needs approval)."},
            },
            "required": ["handoff_id"],
        },
    },
    {
        "name": "cancel_handoff",
        "description": (
            "Cancel an open, in_progress or needs_approval handoff -> 'canceled'. Use this instead of deleting "
            "work that is no longer needed; the optional note is kept as the cancel reason. A claimed handoff "
            "can only be canceled by its claiming agent."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "handoff_id": {"type": "string", "description": "Handoff id (or unambiguous id prefix)."},
                "agent": {"type": "string", "description": "Agent canceling (must be the claimer if in_progress)."},
                "note": {"type": "string", "description": "Why it was canceled (stored as cancel_reason)."},
            },
            "required": ["handoff_id"],
        },
    },
    {
        "name": "reopen_handoff",
        "description": (
            "Reopen a done or canceled handoff. The claim and result summary are cleared. If the handoff "
            "requires approval and was never approved, it returns to 'needs_approval' so a human decides "
            "again; otherwise it returns to 'open' and is ready to claim."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "handoff_id": {"type": "string", "description": "Handoff id (or unambiguous id prefix)."},
                "agent": {"type": "string", "description": "Agent or person reopening it."},
                "note": {"type": "string", "description": "Optional note explaining why it was reopened."},
            },
            "required": ["handoff_id"],
        },
    },
]

TOOL_NAMES = tuple(t["name"] for t in TOOLS)
_TOOL_SET = frozenset(TOOL_NAMES)


# ---------------------------------------------------------------------------
# Argument helpers
# ---------------------------------------------------------------------------


def _reject_unknown(args: Mapping[str, Any], allowed: set[str] | frozenset[str]) -> None:
    unknown = sorted(set(args) - set(allowed))
    if unknown:
        raise ValidationError(
            f"unknown argument(s): {', '.join(unknown)}; allowed: {', '.join(sorted(allowed))}",
            unknown=unknown,
        )


def _get_str(
    args: Mapping[str, Any], key: str, *, required: bool = False, default: str | None = None
) -> str | None:
    if key not in args or args[key] is None:
        if required:
            raise ValidationError(f"missing required argument: '{key}'", argument=key)
        return default
    value = args[key]
    if not isinstance(value, str):
        raise ValidationError(f"argument '{key}' must be a string", argument=key)
    return value


def _get_bool(args: Mapping[str, Any], key: str, default: bool = False) -> bool:
    if key not in args or args[key] is None:
        return default
    value = args[key]
    if not isinstance(value, bool):
        raise ValidationError(f"argument '{key}' must be a boolean", argument=key)
    return value


def _get_int(args: Mapping[str, Any], key: str, default: int) -> int:
    if key not in args or args[key] is None:
        return default
    value = args[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(f"argument '{key}' must be an integer", argument=key)
    return value


def _get_mapping(args: Mapping[str, Any], key: str) -> dict[str, Any] | None:
    if key not in args or args[key] is None:
        return None
    value = args[key]
    if not isinstance(value, Mapping):
        raise ValidationError(f"argument '{key}' must be a JSON object", argument=key)
    return dict(value)


def _get_status(args: Mapping[str, Any]) -> Any:
    if "status" not in args or args["status"] is None:
        return None
    value = args["status"]
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)) and all(isinstance(v, str) for v in value):
        return list(value)
    raise ValidationError("argument 'status' must be a string or a list of strings", argument="status")


# ---------------------------------------------------------------------------
# Tool dispatch
# ---------------------------------------------------------------------------

_POST_FIELDS = {
    "title",
    "summary",
    "from_agent",
    "to_agent",
    "board_id",
    "priority",
    "payload",
    "requires_approval",
    "decision_prompt",
}
_LIST_FIELDS = {"board_id", "status", "agent", "priority", "search", "limit"}
_UPDATE_FIELDS = {"handoff_id", "agent", "title", "summary", "priority", "to_agent", "payload", "decision_prompt"}
_CANCEL_FIELDS = {"handoff_id", "agent", "note"}
_REOPEN_FIELDS = {"handoff_id", "agent", "note"}


def _dispatch_tool(store: HandoffStore, name: str, args: Mapping[str, Any]) -> dict[str, Any]:
    """Run a tool and return the plain JSON-serialisable result object."""

    if name == "post_handoff":
        _reject_unknown(args, _POST_FIELDS)
        handoff = store.post_handoff(
            title=_get_str(args, "title", required=True) or "",
            summary=_get_str(args, "summary", default="") or "",
            from_agent=_get_str(args, "from_agent", default="") or "",
            to_agent=_get_str(args, "to_agent", default="") or "",
            board_id=_get_str(args, "board_id", default=DEFAULT_BOARD) or DEFAULT_BOARD,
            priority=_get_str(args, "priority", default="normal") or "normal",
            payload=_get_mapping(args, "payload"),
            requires_approval=_get_bool(args, "requires_approval", False),
            decision_prompt=_get_str(args, "decision_prompt"),
        )
        return {"handoff": handoff}

    if name == "list_handoffs":
        _reject_unknown(args, _LIST_FIELDS)
        board_id = _get_str(args, "board_id", default=DEFAULT_BOARD) or DEFAULT_BOARD
        priority = _get_str(args, "priority")
        agent = _get_str(args, "agent")
        limit = _get_int(args, "limit", 50)
        handoffs = store.list_handoffs(
            board_id,
            status=_get_status(args),
            agent=agent or None,
            priority=priority or None,
            search=_get_str(args, "search"),
            limit=limit,
        )
        return {"board_id": board_id, "count": len(handoffs), "handoffs": handoffs}

    if name == "claim_handoff":
        _reject_unknown(args, {"handoff_id", "agent"})
        handoff = store.claim_handoff(
            _get_str(args, "handoff_id", required=True) or "",
            _get_str(args, "agent", required=True) or "",
        )
        return {"handoff": handoff}

    if name == "request_approval":
        _reject_unknown(args, {"handoff_id", "agent", "decision_prompt"})
        handoff = store.request_approval(
            _get_str(args, "handoff_id", required=True) or "",
            _get_str(args, "agent", required=True) or "",
            _get_str(args, "decision_prompt", required=True) or "",
        )
        return {"handoff": handoff}

    if name == "approve_handoff":
        _reject_unknown(args, {"handoff_id", "decision", "decided_by", "note"})
        handoff = store.approve_handoff(
            _get_str(args, "handoff_id", required=True) or "",
            _get_str(args, "decision", required=True) or "",
            decided_by=_get_str(args, "decided_by", default="human") or "human",
            note=_get_str(args, "note"),
        )
        return {"handoff": handoff}

    if name == "complete_handoff":
        _reject_unknown(args, {"handoff_id", "agent", "result_summary"})
        handoff = store.complete_handoff(
            _get_str(args, "handoff_id", required=True) or "",
            _get_str(args, "agent", required=True) or "",
            _get_str(args, "result_summary", default="") or "",
        )
        return {"handoff": handoff}

    if name == "board_brief":
        _reject_unknown(args, {"board_id", "recent_limit"})
        board_id = _get_str(args, "board_id", default=DEFAULT_BOARD) or DEFAULT_BOARD
        recent_limit = _get_int(args, "recent_limit", 5)
        return store.board_brief(board_id, recent_limit=recent_limit)

    if name == "update_handoff":
        _reject_unknown(args, _UPDATE_FIELDS)
        handoff = store.update_handoff(
            _get_str(args, "handoff_id", required=True) or "",
            agent=_get_str(args, "agent"),
            title=_get_str(args, "title"),
            summary=_get_str(args, "summary"),
            priority=_get_str(args, "priority"),
            to_agent=_get_str(args, "to_agent"),
            payload=_get_mapping(args, "payload"),
            decision_prompt=_get_str(args, "decision_prompt"),
        )
        return {"handoff": handoff}

    if name == "cancel_handoff":
        _reject_unknown(args, _CANCEL_FIELDS)
        handoff = store.cancel_handoff(
            _get_str(args, "handoff_id", required=True) or "",
            _get_str(args, "agent", default="") or "",
            note=_get_str(args, "note"),
        )
        return {"handoff": handoff}

    if name == "reopen_handoff":
        _reject_unknown(args, _REOPEN_FIELDS)
        handoff = store.reopen_handoff(
            _get_str(args, "handoff_id", required=True) or "",
            _get_str(args, "agent", default="") or "",
            note=_get_str(args, "note"),
        )
        return {"handoff": handoff}

    raise ValidationError(f"unknown tool: {name}")  # pragma: no cover - guarded by caller


def call_tool(store: HandoffStore, name: str, arguments: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Execute an MCP tool and return an MCP ``CallToolResult`` dictionary."""

    args: Mapping[str, Any] = arguments if arguments is not None else {}
    try:
        if not isinstance(args, Mapping):
            raise ValidationError("arguments must be a JSON object")
        result = _dispatch_tool(store, name, args)
    except HandoffError as exc:
        err = exc.to_dict()
        return {
            "content": [{"type": "text", "text": f"Error [{err['code']}]: {err['message']}"}],
            "structuredContent": {"error": err},
            "isError": True,
        }
    return {
        "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}],
        "structuredContent": result,
        "isError": False,
    }


# ---------------------------------------------------------------------------
# JSON-RPC 2.0 / MCP dispatcher
# ---------------------------------------------------------------------------


def _error_response(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": error}


def _result_response(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


class BoardRPC:
    """Stateless JSON-RPC 2.0 handler implementing the MCP server methods."""

    def __init__(
        self,
        store: HandoffStore,
        *,
        server_name: str = SERVER_NAME,
        server_version: str = __version__,
    ) -> None:
        self.store = store
        self.server_name = server_name
        self.server_version = server_version

    # -- public ---------------------------------------------------------------

    def handle(self, message: Any) -> dict[str, Any] | None:
        """Handle one JSON-RPC message. Returns ``None`` for notifications/responses."""

        if not isinstance(message, dict):
            return _error_response(None, INVALID_REQUEST, "Invalid Request: message must be an object")

        if message.get("jsonrpc") != "2.0":
            return _error_response(
                message.get("id"), INVALID_REQUEST, "Invalid Request: jsonrpc must be '2.0'"
            )

        has_id = "id" in message
        req_id = message.get("id")
        if has_id and not (
            req_id is None or isinstance(req_id, (str, int, float)) and not isinstance(req_id, bool)
        ):
            return _error_response(None, INVALID_REQUEST, "Invalid Request: id must be a string or number")

        method = message.get("method")

        # A message without a method is a response to a server->client request
        # (or a notification); there is nothing to answer.
        if method is None and not has_id:
            return None
        if method is None and ("result" in message or "error" in message):
            return None

        if not isinstance(method, str) or not method:
            return _error_response(req_id, INVALID_REQUEST, "Invalid Request: method must be a string")

        params = message.get("params", {})
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return _error_response(req_id, INVALID_PARAMS, "Invalid params: params must be an object")

        # Notifications never receive a response.
        if not has_id:
            return None

        try:
            if method == "initialize":
                return _result_response(req_id, self._initialize(params))
            if method == "ping":
                return _result_response(req_id, {})
            if method == "tools/list":
                return _result_response(req_id, {"tools": TOOLS})
            if method == "tools/call":
                return self._tools_call(req_id, params)
            if method in ("resources/list", "resources/templates/list", "prompts/list"):
                return _error_response(
                    req_id, METHOD_NOT_FOUND, f"Method not found: {method} (this server exposes tools only)"
                )
            return _error_response(req_id, METHOD_NOT_FOUND, f"Method not found: {method}")
        except HandoffError as exc:  # pragma: no cover - call_tool catches its own errors
            return _error_response(req_id, INTERNAL_ERROR, exc.message)
        except Exception as exc:  # pragma: no cover - defensive
            return _error_response(req_id, INTERNAL_ERROR, f"Internal error: {exc}")

    def handle_payload(self, payload: Any) -> Any:
        """Handle a decoded JSON value (single message or batch)."""

        return process_payload(self, payload)

    # -- methods --------------------------------------------------------------

    def _initialize(self, params: Mapping[str, Any]) -> dict[str, Any]:
        requested = params.get("protocolVersion")
        if isinstance(requested, str) and requested in SUPPORTED_PROTOCOL_VERSIONS:
            version = requested
        else:
            version = DEFAULT_PROTOCOL_VERSION
        return {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": self.server_name, "version": self.server_version},
            "instructions": INSTRUCTIONS,
        }

    def _tools_call(self, req_id: Any, params: Mapping[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str) or name not in _TOOL_SET:
            return _error_response(
                req_id,
                INVALID_PARAMS,
                f"Invalid params: unknown tool {name!r}; available tools: {', '.join(TOOL_NAMES)}",
            )
        arguments = params.get("arguments", {})
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return _error_response(req_id, INVALID_PARAMS, "Invalid params: arguments must be an object")
        result = call_tool(self.store, name, arguments)
        return _result_response(req_id, result)


def process_payload(rpc: BoardRPC, payload: Any) -> Any:
    """Process a decoded JSON-RPC payload.

    Returns a response dict, a list of response dicts for batches, or ``None``
    when the payload contained only notifications/responses.
    """

    if isinstance(payload, list):
        if not payload:
            return _error_response(None, INVALID_REQUEST, "Invalid Request: empty batch")
        responses = []
        for item in payload:
            response = rpc.handle(item)
            if response is not None:
                responses.append(response)
        return responses or None
    return rpc.handle(payload)


# ---------------------------------------------------------------------------
# stdio transport
# ---------------------------------------------------------------------------


def run_stdio(
    store: HandoffStore,
    stdin: Any = None,
    stdout: Any = None,
    *,
    rpc: BoardRPC | None = None,
) -> int:
    """Serve MCP over newline-delimited JSON-RPC on stdin/stdout until EOF."""

    in_stream = stdin if stdin is not None else sys.stdin
    out_stream = stdout if stdout is not None else sys.stdout
    handler = rpc or BoardRPC(store)

    while True:
        try:
            line = in_stream.readline()
        except KeyboardInterrupt:  # pragma: no cover - interactive only
            break
        if not line:
            break
        text = line.strip()
        if not text:
            continue
        try:
            payload = json.loads(text)
        except (ValueError, TypeError) as exc:
            response: Any = _error_response(None, PARSE_ERROR, f"Parse error: {exc}")
        else:
            response = process_payload(handler, payload)
        if response is None:
            continue
        try:
            out_stream.write(json.dumps(response, ensure_ascii=False) + "\n")
            out_stream.flush()
        except BrokenPipeError:  # pragma: no cover - client went away
            break
    return 0


# ---------------------------------------------------------------------------
# Streamable HTTP transport + JSON REST API
# ---------------------------------------------------------------------------

_ERROR_STATUS: tuple[tuple[type[HandoffError], int], ...] = (
    (ValidationError, 400),
    (AmbiguousId, 400),
    (HandoffNotFound, 404),
    (AuthorizationError, 403),
    (InvalidTransition, 409),
    (ClaimConflict, 409),
)


def _status_for_error(exc: HandoffError) -> int:
    for cls, status in _ERROR_STATUS:
        if isinstance(exc, cls):
            return status
    return 500


class BoardHTTPServer(ThreadingHTTPServer):
    """Threading HTTP server hosting ``/mcp``, ``/health`` and ``/api/*``."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        store: HandoffStore,
        *,
        token: str | None = None,
        allowed_origins: tuple[str, ...] | list[str] = (),
        quiet: bool = False,
        rpc: BoardRPC | None = None,
    ) -> None:
        self.store = store
        self.token = token or None
        self.allowed_origins = tuple(allowed_origins or ())
        self.quiet = quiet
        self.rpc = rpc or BoardRPC(store)
        super().__init__(server_address, BoardRequestHandler)


class _PayloadTooLarge(Exception):
    pass


class BoardRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = f"agent-handoff-board/{__version__}"
    sys_version = ""

    # -- plumbing -------------------------------------------------------------

    @property
    def srv(self) -> BoardHTTPServer:
        return self.server  # type: ignore[return-value]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib signature
        if not getattr(self.server, "quiet", False):
            sys.stderr.write("%s - %s\n" % (self.address_string(), format % args))

    def _send_bytes(
        self, status: int, body: bytes, content_type: str, extra_headers: Mapping[str, str] | None = None
    ) -> None:
        self.send_response(status)
        if content_type:
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        extra = dict(extra_headers or {})
        cors = self._cors_origin()
        if cors is not None and "Access-Control-Allow-Origin" not in extra:
            extra["Access-Control-Allow-Origin"] = cors
            extra["Vary"] = "Origin"
        for key, value in extra.items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD" and body:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):  # pragma: no cover
                pass

    def _cors_origin(self) -> str | None:
        """Return the Access-Control-Allow-Origin value for this request, or None."""

        headers = getattr(self, "headers", None)
        origin = headers.get("Origin") if headers is not None else None
        if not origin:
            return None
        allowed = self.srv.allowed_origins
        if "*" in allowed:
            return "*"
        if origin in allowed:
            return origin
        host = (urlparse(origin).hostname or "").lower()
        if host in ("localhost", "127.0.0.1", "::1"):
            return origin
        return None

    def _send_json(
        self, status: int, payload: Any, extra_headers: Mapping[str, str] | None = None
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8", extra_headers)

    def _send_empty(self, status: int, extra_headers: Mapping[str, str] | None = None) -> None:
        self._send_bytes(status, b"", "", extra_headers)

    def _send_error(self, exc: HandoffError) -> None:
        self._send_json(_status_for_error(exc), {"error": exc.to_dict()})

    def _send_simple_error(self, status: int, code: str, message: str, extra_headers: Mapping[str, str] | None = None) -> None:
        self._send_json(status, {"error": {"code": code, "message": message}}, extra_headers)

    def _read_body(self) -> bytes:
        length_header = self.headers.get("Content-Length")
        if length_header is None:
            return b""
        try:
            length = int(length_header)
        except ValueError as exc:
            raise ValidationError("invalid Content-Length header") from exc
        if length < 0:
            raise ValidationError("invalid Content-Length header")
        if length > _MAX_BODY_BYTES:
            raise _PayloadTooLarge()
        return self.rfile.read(length) if length else b""

    def _check_auth(self) -> bool:
        token = self.srv.token
        if not token:
            return True
        supplied: str | None = None
        auth = self.headers.get("Authorization")
        if auth and auth.lower().startswith("bearer "):
            supplied = auth[7:].strip()
        if supplied is None:
            supplied = self.headers.get("X-API-Key")
        if supplied is not None and hmac.compare_digest(
            supplied.encode("utf-8"), token.encode("utf-8")
        ):
            return True
        self._send_simple_error(
            401,
            "unauthorized",
            "missing or invalid bearer token",
            {"WWW-Authenticate": 'Bearer realm="agent-handoff-board"'},
        )
        return False

    def _check_origin(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True
        allowed = self.srv.allowed_origins
        if "*" in allowed or origin in allowed:
            return True
        host = (urlparse(origin).hostname or "").lower()
        if host in ("localhost", "127.0.0.1", "::1"):
            return True
        self._send_simple_error(
            403,
            "forbidden_origin",
            f"origin '{origin}' is not allowed; start the server with --allow-origin {origin}",
        )
        return False

    @staticmethod
    def _path_and_query(raw_path: str) -> tuple[str, dict[str, list[str]]]:
        parsed = urlparse(raw_path)
        path = parsed.path or "/"
        if path != "/":
            path = path.rstrip("/") or "/"
        return path, parse_qs(parsed.query)

    # -- GET ------------------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802 - stdlib naming
        path, query = self._path_and_query(self.path)
        try:
            if path == "/health":
                self._send_json(
                    200,
                    {
                        "status": "ok",
                        "service": SERVER_NAME,
                        "version": __version__,
                        "time": _utc_now(),
                    },
                )
                return
            if path == "/":
                self._send_json(
                    200,
                    {
                        "service": SERVER_NAME,
                        "version": __version__,
                        "endpoints": {
                            "mcp": "POST /mcp (MCP JSON-RPC 2.0, Streamable HTTP)",
                            "health": "GET /health",
                            "handoffs": "GET|POST /api/handoffs",
                            "handoff": "GET /api/handoffs/{id}",
                            "claim": "POST /api/handoffs/{id}/claim",
                            "request-approval": "POST /api/handoffs/{id}/request-approval",
                            "approve": "POST /api/handoffs/{id}/approve",
                            "complete": "POST /api/handoffs/{id}/complete",
                            "update": "POST /api/handoffs/{id}/update",
                            "cancel": "POST /api/handoffs/{id}/cancel",
                            "reopen": "POST /api/handoffs/{id}/reopen",
                            "brief": "GET /api/brief?board_id=default&recent_limit=5",
                            "boards": "GET /api/boards",
                        },
                    },
                )
                return
            if path == "/mcp":
                self._send_json(
                    405,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {
                            "code": METHOD_NOT_FOUND,
                            "message": "GET /mcp streaming is not offered; POST JSON-RPC 2.0 messages to /mcp",
                        },
                    },
                    {"Allow": "POST"},
                )
                return
            if path.startswith("/api/"):
                if not self._check_origin():
                    return
                if not self._check_auth():
                    return
                self._handle_api_get(path, query)
                return
            self._send_simple_error(404, "not_found", f"no route for GET {path}")
        except HandoffError as exc:
            self._send_error(exc)
        except Exception as exc:  # pragma: no cover - defensive
            self._send_simple_error(500, "internal_error", str(exc))

    def _handle_api_get(self, path: str, query: Mapping[str, list[str]]) -> None:
        store = self.srv.store

        def q(key: str, default: str | None = None) -> str | None:
            values = query.get(key)
            if not values:
                return default
            return values[0]

        if path == "/api/handoffs":
            board_id = q("board_id", q("board", DEFAULT_BOARD)) or DEFAULT_BOARD
            status_values = query.get("status")
            status_arg: Any = None
            if status_values:
                status_arg = status_values if len(status_values) > 1 else status_values[0]
            handoffs = store.list_handoffs(
                board_id,
                status=status_arg,
                agent=q("agent"),
                priority=q("priority"),
                search=q("search"),
                limit=self._query_int(q, "limit", 50),
            )
            self._send_json(200, {"board_id": board_id, "count": len(handoffs), "handoffs": handoffs})
            return

        if path == "/api/brief":
            board_id = q("board_id", q("board", DEFAULT_BOARD)) or DEFAULT_BOARD
            recent_limit = self._query_int(q, "recent_limit", 5)
            self._send_json(200, store.board_brief(board_id, recent_limit=recent_limit))
            return

        if path == "/api/boards":
            self._send_json(200, {"boards": store.list_boards()})
            return

        parts = path.split("/")
        if len(parts) >= 4 and parts[1] == "api" and parts[2] == "handoffs":
            handoff_id = unquote(parts[3])
            if len(parts) == 4:
                handoff = store.get_handoff(handoff_id, include_events=True)
                events = handoff.pop("events", [])
                self._send_json(200, {"handoff": handoff, "events": events})
                return
            if len(parts) == 5 and parts[4] == "events":
                handoff = store.get_handoff(handoff_id)
                self._send_json(
                    200, {"handoff_id": handoff["id"], "events": store.get_events(handoff_id)}
                )
                return

        self._send_simple_error(404, "not_found", f"no route for GET {path}")

    @staticmethod
    def _query_int(q: Any, key: str, default: int) -> int:
        raw = q(key)
        if raw in (None, ""):
            return default
        try:
            return int(raw)
        except ValueError as exc:
            raise ValidationError(f"query parameter '{key}' must be an integer") from exc

    # -- POST -----------------------------------------------------------------

    def do_POST(self) -> None:  # noqa: N802 - stdlib naming
        path, _query = self._path_and_query(self.path)
        try:
            body = self._read_body()
        except _PayloadTooLarge:
            self.close_connection = True
            self._send_simple_error(413, "payload_too_large", "request body exceeds 1 MB")
            return
        except HandoffError as exc:
            self._send_error(exc)
            return

        try:
            if path == "/mcp":
                if not self._check_origin():
                    return
                if not self._check_auth():
                    return
                self._handle_mcp_post(body)
                return

            if path.startswith("/api/"):
                if not self._check_origin():
                    return
                if not self._check_auth():
                    return
                try:
                    data = json.loads(body.decode("utf-8")) if body else {}
                except (UnicodeDecodeError, ValueError) as exc:
                    raise ValidationError(f"request body must be valid JSON: {exc}") from exc
                if not isinstance(data, dict):
                    raise ValidationError("request body must be a JSON object")
                self._handle_api_post(path, data)
                return

            self._send_simple_error(404, "not_found", f"no route for POST {path}")
        except HandoffError as exc:
            self._send_error(exc)
        except Exception as exc:  # pragma: no cover - defensive
            self._send_simple_error(500, "internal_error", str(exc))

    def _handle_mcp_post(self, body: bytes) -> None:
        try:
            text = body.decode("utf-8")
            payload = json.loads(text)
        except (UnicodeDecodeError, ValueError) as exc:
            self._send_json(400, _error_response(None, PARSE_ERROR, f"Parse error: {exc}"))
            return

        response = process_payload(self.srv.rpc, payload)
        if response is None:
            self._send_empty(202)
            return

        headers: dict[str, str] = {}
        if isinstance(response, dict):
            result = response.get("result")
            if isinstance(result, dict) and "protocolVersion" in result:
                headers["Mcp-Session-Id"] = uuid.uuid4().hex
                headers["MCP-Protocol-Version"] = result["protocolVersion"]

        accept = (self.headers.get("Accept") or "").lower()
        if "text/event-stream" in accept and "application/json" not in accept:
            items = response if isinstance(response, list) else [response]
            chunks = [
                "event: message\ndata: " + json.dumps(item, ensure_ascii=False) + "\n\n"
                for item in items
            ]
            self._send_bytes(
                200,
                "".join(chunks).encode("utf-8"),
                "text/event-stream; charset=utf-8",
                {"Cache-Control": "no-cache", **headers},
            )
            return

        self._send_json(200, response, headers)

    def _handle_api_post(self, path: str, data: Mapping[str, Any]) -> None:
        store = self.srv.store

        if path == "/api/handoffs":
            result = _dispatch_tool(store, "post_handoff", data)
            self._send_json(201, result)
            return

        parts = path.split("/")
        if len(parts) == 5 and parts[1] == "api" and parts[2] == "handoffs":
            hid = unquote(parts[3])
            action = parts[4]
            tool = {
                "claim": "claim_handoff",
                "request-approval": "request_approval",
                "approve": "approve_handoff",
                "complete": "complete_handoff",
                "update": "update_handoff",
                "cancel": "cancel_handoff",
                "reopen": "reopen_handoff",
            }.get(action)
            if tool is not None:
                args = dict(data)
                args["handoff_id"] = hid
                if tool == "complete_handoff" and "result_summary" not in args:
                    args["result_summary"] = ""
                result = _dispatch_tool(store, tool, args)
                self._send_json(200, result)
                return

        self._send_simple_error(404, "not_found", f"no route for POST {path}")

    # -- OPTIONS / HEAD / other methods ---------------------------------------

    def do_OPTIONS(self) -> None:  # noqa: N802 - stdlib naming
        headers = {
            "Allow": "GET, POST, OPTIONS",
            "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        }
        cors = self._cors_origin()
        if cors is not None:
            headers["Access-Control-Allow-Origin"] = cors
            headers["Vary"] = "Origin"
            headers["Access-Control-Allow-Headers"] = (
                "Authorization, Content-Type, X-API-Key, MCP-Protocol-Version, Accept"
            )
            headers["Access-Control-Max-Age"] = "600"
        self._send_empty(204, headers)

    def do_HEAD(self) -> None:  # noqa: N802 - stdlib naming
        # Same headers as GET; _send_bytes skips the body for HEAD.
        self.do_GET()

    def _method_not_allowed(self) -> None:
        self._send_json(
            405,
            {
                "error": {
                    "code": "method_not_allowed",
                    "message": f"{self.command} is not supported; use GET, POST or OPTIONS",
                }
            },
            {"Allow": "GET, POST, OPTIONS"},
        )

    def do_PUT(self) -> None:  # noqa: N802 - stdlib naming
        self._method_not_allowed()

    def do_PATCH(self) -> None:  # noqa: N802 - stdlib naming
        self._method_not_allowed()

    def do_DELETE(self) -> None:  # noqa: N802 - stdlib naming
        self._method_not_allowed()


# ---------------------------------------------------------------------------
# Server helpers
# ---------------------------------------------------------------------------


def create_http_server(
    store: HandoffStore,
    host: str = "127.0.0.1",
    port: int = 8765,
    *,
    token: str | None = None,
    allowed_origins: tuple[str, ...] | list[str] = (),
    quiet: bool = False,
    rpc: BoardRPC | None = None,
) -> BoardHTTPServer:
    """Create (but do not start) a :class:`BoardHTTPServer`."""

    return BoardHTTPServer(
        (host, port),
        store,
        token=token,
        allowed_origins=allowed_origins,
        quiet=quiet,
        rpc=rpc,
    )


def serve_http(
    store: HandoffStore,
    host: str = "127.0.0.1",
    port: int = 8765,
    *,
    token: str | None = None,
    allowed_origins: tuple[str, ...] | list[str] = (),
    quiet: bool = False,
    on_ready: Any = None,
) -> None:
    """Serve until interrupted (KeyboardInterrupt)."""

    server = create_http_server(
        store, host, port, token=token, allowed_origins=allowed_origins, quiet=quiet
    )
    try:
        if on_ready is not None:
            on_ready(server)
        server.serve_forever()
    except KeyboardInterrupt:  # pragma: no cover - interactive only
        pass
    finally:
        server.server_close()
