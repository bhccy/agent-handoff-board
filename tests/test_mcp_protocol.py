"""In-process MCP JSON-RPC protocol tests (BoardRPC, process_payload, run_stdio)."""

from __future__ import annotations

import io
import json

from agent_handoff_board import __version__
from agent_handoff_board.mcp_server import (
    DEFAULT_PROTOCOL_VERSION,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    SERVER_NAME,
    SUPPORTED_PROTOCOL_VERSIONS,
    TOOL_NAMES,
    BoardRPC,
    process_payload,
    run_stdio,
)


def rpc_for(store) -> BoardRPC:
    return BoardRPC(store)


def req(req_id, method, params=None):
    message = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


# ---------------------------------------------------------------------------
# initialize / lifecycle
# ---------------------------------------------------------------------------


def test_initialize_negotiates_protocol_version(store):
    rpc = rpc_for(store)
    for version in SUPPORTED_PROTOCOL_VERSIONS:
        response = rpc.handle(
            req(
                1,
                "initialize",
                {
                    "protocolVersion": version,
                    "capabilities": {},
                    "clientInfo": {"name": "pytest", "version": "0.0"},
                },
            )
        )
        result = response["result"]
        assert response["id"] == 1
        assert result["protocolVersion"] == version
        assert result["serverInfo"] == {"name": SERVER_NAME, "version": __version__}
        assert result["capabilities"] == {"tools": {"listChanged": False}}
        assert "board_brief" in result["instructions"]


def test_initialize_unknown_version_falls_back_to_default(store):
    rpc = rpc_for(store)
    response = rpc.handle(req(1, "initialize", {"protocolVersion": "1999-01-01"}))
    assert response["result"]["protocolVersion"] == DEFAULT_PROTOCOL_VERSION


def test_initialize_without_params(store):
    rpc = rpc_for(store)
    response = rpc.handle(req("abc", "initialize"))
    assert response["id"] == "abc"
    assert response["result"]["protocolVersion"] == DEFAULT_PROTOCOL_VERSION


def test_notifications_get_no_response(store):
    rpc = rpc_for(store)
    assert rpc.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert rpc.handle({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}}) is None
    assert rpc.handle({"jsonrpc": "2.0", "method": "notifications/whatever"}) is None
    # a client response to a (hypothetical) server request is also ignored
    assert rpc.handle({"jsonrpc": "2.0", "id": 5, "result": {}}) is None
    assert rpc.handle({"jsonrpc": "2.0", "id": 5, "error": {"code": -1, "message": "x"}}) is None


def test_ping(store):
    response = rpc_for(store).handle(req(9, "ping"))
    assert response == {"jsonrpc": "2.0", "id": 9, "result": {}}


# ---------------------------------------------------------------------------
# tools/list
# ---------------------------------------------------------------------------


def test_tools_list(store):
    response = rpc_for(store).handle(req(2, "tools/list"))
    tools = response["result"]["tools"]
    names = [t["name"] for t in tools]
    assert names == list(TOOL_NAMES)
    for required in (
        "post_handoff",
        "list_handoffs",
        "claim_handoff",
        "approve_handoff",
        "complete_handoff",
        "board_brief",
    ):
        assert required in names
    for tool in tools:
        assert tool["inputSchema"]["type"] == "object"
        json.dumps(tool)  # must be JSON-serialisable


# ---------------------------------------------------------------------------
# tools/call
# ---------------------------------------------------------------------------


def test_tools_call_roundtrip(store):
    rpc = rpc_for(store)

    posted = rpc.handle(
        req(3, "tools/call", {"name": "post_handoff", "arguments": {"title": "RPC task", "from_agent": "muse"}})
    )["result"]
    assert posted["isError"] is False
    handoff = posted["structuredContent"]["handoff"]
    assert json.loads(posted["content"][0]["text"])["handoff"]["id"] == handoff["id"]

    claimed = rpc.handle(
        req(
            4,
            "tools/call",
            {"name": "claim_handoff", "arguments": {"handoff_id": handoff["id"], "agent": "pickle"}},
        )
    )["result"]
    assert claimed["structuredContent"]["handoff"]["status"] == "in_progress"

    brief = rpc.handle(req(5, "tools/call", {"name": "board_brief", "arguments": {}}))["result"]
    assert brief["structuredContent"]["counts"]["in_progress"] == 1


def test_tools_call_unknown_tool_is_jsonrpc_error(store):
    response = rpc_for(store).handle(req(6, "tools/call", {"name": "nope", "arguments": {}}))
    assert response["error"]["code"] == INVALID_PARAMS
    assert "nope" in response["error"]["message"]
    assert "id" in response and response["id"] == 6


def test_tools_call_missing_name_and_bad_arguments(store):
    rpc = rpc_for(store)
    missing = rpc.handle(req(1, "tools/call", {"arguments": {}}))
    assert missing["error"]["code"] == INVALID_PARAMS
    bad_args = rpc.handle(req(2, "tools/call", {"name": "board_brief", "arguments": ["x"]}))
    assert bad_args["error"]["code"] == INVALID_PARAMS


def test_tools_call_arguments_none_treated_as_empty(store):
    rpc = rpc_for(store)
    response = rpc.handle(req(1, "tools/call", {"name": "board_brief", "arguments": None}))
    assert "result" in response
    assert response["result"]["isError"] is False


def test_tools_call_domain_error_is_tool_error_result(store):
    rpc = rpc_for(store)
    response = rpc.handle(
        req(1, "tools/call", {"name": "post_handoff", "arguments": {"title": "", "priority": "normal"}})
    )
    assert "result" in response
    result = response["result"]
    assert result["isError"] is True
    assert result["structuredContent"]["error"]["code"] == "validation_error"


# ---------------------------------------------------------------------------
# JSON-RPC error handling
# ---------------------------------------------------------------------------


def test_unknown_method(store):
    response = rpc_for(store).handle(req(1, "does/not/exist"))
    assert response["error"]["code"] == METHOD_NOT_FOUND
    assert response["id"] == 1
    for method in ("resources/list", "prompts/list"):
        assert rpc_for(store).handle(req(2, method))["error"]["code"] == METHOD_NOT_FOUND


def test_invalid_requests(store):
    rpc = rpc_for(store)
    assert rpc.handle("not a dict")["error"]["code"] == INVALID_REQUEST
    assert rpc.handle(["batch handled elsewhere"])["error"]["code"] == INVALID_REQUEST
    no_version = rpc.handle({"id": 1, "method": "ping"})
    assert no_version["error"]["code"] == INVALID_REQUEST
    wrong_version = rpc.handle({"jsonrpc": "1.0", "id": 1, "method": "ping"})
    assert wrong_version["error"]["code"] == INVALID_REQUEST
    no_method = rpc.handle({"jsonrpc": "2.0", "id": 1})
    assert no_method["error"]["code"] == INVALID_REQUEST
    bad_id = rpc.handle({"jsonrpc": "2.0", "id": True, "method": "ping"})
    assert bad_id["error"]["code"] == INVALID_REQUEST
    bad_params = rpc.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": [1, 2]})
    assert bad_params["error"]["code"] == INVALID_PARAMS


# ---------------------------------------------------------------------------
# batches
# ---------------------------------------------------------------------------


def test_process_payload_batch(store):
    rpc = rpc_for(store)
    payload = [
        req(1, "ping"),
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        req(2, "tools/list"),
    ]
    responses = process_payload(rpc, payload)
    assert isinstance(responses, list) and len(responses) == 2
    assert responses[0] == {"jsonrpc": "2.0", "id": 1, "result": {}}
    assert responses[1]["id"] == 2
    assert len(responses[1]["result"]["tools"]) == len(TOOL_NAMES)


def test_process_payload_empty_batch():
    error = process_payload(rpc_for(None), [])
    assert error["error"]["code"] == INVALID_REQUEST


def test_process_payload_notification_only_batch_returns_none(store):
    rpc = rpc_for(store)
    assert process_payload(rpc, [{"jsonrpc": "2.0", "method": "notifications/initialized"}]) is None


# ---------------------------------------------------------------------------
# run_stdio in-process
# ---------------------------------------------------------------------------


def test_run_stdio_in_process(store):
    lines = [
        json.dumps(
            req(
                1,
                "initialize",
                {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
            )
        ),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
        "",  # blank line is ignored
        json.dumps(req(2, "tools/list")),
        "{not valid json",
        json.dumps(
            req(3, "tools/call", {"name": "post_handoff", "arguments": {"title": "stdio in-process"}})
        ),
        json.dumps(req(4, "tools/call", {"name": "board_brief", "arguments": {}})),
    ]
    stdin = io.StringIO("\n".join(lines) + "\n")
    stdout = io.StringIO()
    code = run_stdio(store, stdin, stdout)
    assert code == 0

    out_lines = [line for line in stdout.getvalue().splitlines() if line.strip()]
    responses = [json.loads(line) for line in out_lines]
    assert len(responses) == 5  # notification produced no line

    assert responses[0]["id"] == 1
    assert responses[0]["result"]["protocolVersion"] == "2025-03-26"
    assert responses[1]["id"] == 2
    assert "tools" in responses[1]["result"]
    assert responses[2]["id"] is None
    assert responses[2]["error"]["code"] == PARSE_ERROR
    assert responses[3]["id"] == 3
    assert responses[3]["result"]["structuredContent"]["handoff"]["title"] == "stdio in-process"
    assert responses[4]["result"]["structuredContent"]["counts"]["open"] == 1


def test_run_stdio_empty_input(store):
    stdout = io.StringIO()
    assert run_stdio(store, io.StringIO(""), stdout) == 0
    assert stdout.getvalue() == ""
