"""Live HTTP server tests: /health, /mcp (Streamable HTTP), /api/* REST, auth, origin."""

from __future__ import annotations

import json

from agent_handoff_board import __version__
from agent_handoff_board.mcp_server import TOOL_NAMES


def rpc(method: str, params=None, req_id=1):
    message = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


INIT_PARAMS = {
    "protocolVersion": "2025-06-18",
    "capabilities": {},
    "clientInfo": {"name": "pytest-http", "version": "1.0"},
}


# ---------------------------------------------------------------------------
# basics: health, index, 404/405
# ---------------------------------------------------------------------------


def test_health_endpoint(http):
    status, body, headers, raw = http.get("/health")
    assert status == 200
    assert headers["content-type"].startswith("application/json")
    assert body["status"] == "ok"
    assert body["service"] == "agent-handoff-board"
    assert body["version"] == __version__
    assert body["time"].endswith("Z")
    assert json.loads(raw.decode("utf-8")) == body


def test_index_endpoint(http):
    status, body, _headers, _raw = http.get("/")
    assert status == 200
    assert body["service"] == "agent-handoff-board"
    assert "mcp" in body["endpoints"]
    assert body["endpoints"]["health"] == "GET /health"


def test_get_mcp_is_405(http):
    status, body, headers, _raw = http.get("/mcp")
    assert status == 405
    assert headers["allow"] == "POST"
    assert body["error"]["code"] == -32601


def test_unknown_routes_404(http):
    status, body, _h, _r = http.get("/nope")
    assert status == 404
    assert body["error"]["code"] == "not_found"

    status, body, _h, _r = http.post("/nope", {"a": 1})
    assert status == 404
    assert body["error"]["code"] == "not_found"

    status, body, _h, _r = http.post("/api/unknown", {"a": 1})
    assert status == 404
    assert body["error"]["code"] == "not_found"


# ---------------------------------------------------------------------------
# MCP over Streamable HTTP
# ---------------------------------------------------------------------------


def test_mcp_initialize_over_http(http):
    status, body, headers, _raw = http.rpc(rpc("initialize", INIT_PARAMS, req_id=1))
    assert status == 200
    assert headers["content-type"].startswith("application/json")
    result = body["result"]
    assert body["jsonrpc"] == "2.0"
    assert body["id"] == 1
    assert result["protocolVersion"] == "2025-06-18"
    assert result["serverInfo"] == {"name": "agent-handoff-board", "version": __version__}
    assert result["capabilities"] == {"tools": {"listChanged": False}}
    session = headers.get("mcp-session-id")
    assert session and len(session) == 32
    assert headers.get("mcp-protocol-version") == "2025-06-18"


def test_mcp_protocol_version_echo_for_older_client(http):
    status, body, headers, _raw = http.rpc(
        rpc("initialize", {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "old", "version": "1"}})
    )
    assert status == 200
    assert body["result"]["protocolVersion"] == "2024-11-05"
    assert headers.get("mcp-protocol-version") == "2024-11-05"


def test_mcp_notification_returns_202_empty(http):
    status, body, headers, raw = http.rpc({"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert status == 202
    assert raw == b""
    assert body is None
    assert headers["content-length"] == "0"


def test_mcp_tools_list_over_http(http):
    status, body, _headers, _raw = http.rpc(rpc("tools/list", req_id=2))
    assert status == 200
    names = [t["name"] for t in body["result"]["tools"]]
    assert names == list(TOOL_NAMES)


def test_mcp_full_workflow_over_http(http):
    # initialize + initialized notification
    assert http.rpc(rpc("initialize", INIT_PARAMS, req_id=1))[0] == 200
    assert http.rpc({"jsonrpc": "2.0", "method": "notifications/initialized"})[0] == 202

    status, body, _h, _r = http.rpc(
        rpc(
            "tools/call",
            {
                "name": "post_handoff",
                "arguments": {
                    "title": "HTTP task",
                    "from_agent": "muse",
                    "priority": "high",
                    "payload": {"n": 1},
                },
            },
            req_id=2,
        )
    )
    assert status == 200
    result = body["result"]
    assert result["isError"] is False
    hid = result["structuredContent"]["handoff"]["id"]
    assert json.loads(result["content"][0]["text"])["handoff"]["id"] == hid

    status, body, _h, _r = http.rpc(
        rpc("tools/call", {"name": "claim_handoff", "arguments": {"handoff_id": hid, "agent": "pickle"}}, req_id=3)
    )
    assert body["result"]["structuredContent"]["handoff"]["status"] == "in_progress"

    # conflicting claim comes back as an MCP tool error result (isError), HTTP 200
    status, body, _h, _r = http.rpc(
        rpc("tools/call", {"name": "claim_handoff", "arguments": {"handoff_id": hid, "agent": "muse"}}, req_id=4)
    )
    assert status == 200
    assert body["result"]["isError"] is True
    assert body["result"]["structuredContent"]["error"]["reason"] == "already_claimed"

    status, body, _h, _r = http.rpc(
        rpc(
            "tools/call",
            {"name": "complete_handoff", "arguments": {"handoff_id": hid, "agent": "pickle", "result_summary": "done"}},
            req_id=5,
        )
    )
    assert body["result"]["structuredContent"]["handoff"]["status"] == "done"

    status, body, _h, _r = http.rpc(
        rpc("tools/call", {"name": "board_brief", "arguments": {}}, req_id=6)
    )
    brief = body["result"]["structuredContent"]
    assert brief["counts"]["done"] == 1
    assert brief["recently_completed"][0]["id"] == hid

    status, body, _h, _r = http.rpc(
        rpc("tools/call", {"name": "list_handoffs", "arguments": {"status": "done"}}, req_id=7)
    )
    assert body["result"]["structuredContent"]["count"] == 1


def test_mcp_approval_flow_over_http(http):
    _, body, _, _ = http.rpc(
        rpc(
            "tools/call",
            {
                "name": "post_handoff",
                "arguments": {
                    "title": "Gated over HTTP",
                    "requires_approval": True,
                    "decision_prompt": "Go?",
                },
            },
        )
    )
    hid = body["result"]["structuredContent"]["handoff"]["id"]

    _, body, _, _ = http.rpc(
        rpc("tools/call", {"name": "claim_handoff", "arguments": {"handoff_id": hid, "agent": "a"}})
    )
    assert body["result"]["isError"] is True
    assert body["result"]["structuredContent"]["error"]["reason"] == "approval_required"

    _, body, _, _ = http.rpc(
        rpc("tools/call", {"name": "approve_handoff", "arguments": {"handoff_id": hid, "decision": "approved"}})
    )
    assert body["result"]["structuredContent"]["handoff"]["status"] == "open"

    _, body, _, _ = http.rpc(
        rpc("tools/call", {"name": "claim_handoff", "arguments": {"handoff_id": hid, "agent": "a"}})
    )
    assert body["result"]["structuredContent"]["handoff"]["status"] == "in_progress"

    _, body, _, _ = http.rpc(
        rpc(
            "tools/call",
            {"name": "request_approval", "arguments": {"handoff_id": hid, "agent": "a", "decision_prompt": "Extra step?"}},
        )
    )
    assert body["result"]["structuredContent"]["handoff"]["status"] == "needs_approval"
    _, body, _, _ = http.rpc(
        rpc("tools/call", {"name": "approve_handoff", "arguments": {"handoff_id": hid, "decision": "rejected"}})
    )
    assert body["result"]["structuredContent"]["handoff"]["status"] == "canceled"


def test_mcp_jsonrpc_errors_over_http(http):
    status, body, _h, _r = http.rpc(rpc("unknown/method", req_id=1))
    assert status == 200
    assert body["error"]["code"] == -32601

    status, body, _h, _r = http.rpc(rpc("tools/call", {"name": "not-a-tool", "arguments": {}}, req_id=2))
    assert status == 200
    assert body["error"]["code"] == -32602

    status, body, _h, _r = http.rpc(rpc("ping", req_id=3))
    assert status == 200
    assert body == {"jsonrpc": "2.0", "id": 3, "result": {}}


def test_mcp_parse_error_returns_400(http):
    status, body, headers, _raw = http.post("/mcp", body="{this is not json", headers={"Content-Type": "application/json"})
    assert status == 400
    assert headers["content-type"].startswith("application/json")
    assert body["jsonrpc"] == "2.0"
    assert body["id"] is None
    assert body["error"]["code"] == -32700


def test_mcp_batch_over_http(http):
    status, body, _h, _r = http.rpc([rpc("ping", req_id=1), rpc("tools/list", req_id=2)])
    assert status == 200
    assert isinstance(body, list) and len(body) == 2
    assert body[0]["result"] == {}
    assert len(body[1]["result"]["tools"]) == len(TOOL_NAMES)

    status, body, _headers, raw = http.rpc([{"jsonrpc": "2.0", "method": "notifications/initialized"}])
    assert status == 202
    assert raw == b""


def test_mcp_sse_response_when_client_accepts_only_event_stream(http):
    status, body, headers, raw = http.post(
        "/mcp",
        body=rpc("ping", req_id=7),
        headers={"Accept": "text/event-stream"},
    )
    assert status == 200
    assert headers["content-type"].startswith("text/event-stream")
    text = raw.decode("utf-8")
    assert text.startswith("event: message\ndata: ")
    payload = json.loads(text.split("data: ", 1)[1].strip())
    assert payload == {"jsonrpc": "2.0", "id": 7, "result": {}}
    assert headers.get("cache-control") == "no-cache"


# ---------------------------------------------------------------------------
# REST API
# ---------------------------------------------------------------------------


def test_rest_handoffs_crud_flow(http):
    # create
    status, body, _h, _r = http.post(
        "/api/handoffs",
        {
            "title": "REST task",
            "summary": "created over REST",
            "from_agent": "muse",
            "priority": "high",
            "payload": {"source": "rest"},
        },
    )
    assert status == 201
    handoff = body["handoff"]
    hid = handoff["id"]
    assert handoff["status"] == "open"
    assert handoff["payload"] == {"source": "rest"}

    # list
    status, body, _h, _r = http.get("/api/handoffs")
    assert status == 200
    assert body["board_id"] == "default"
    assert body["count"] == 1
    assert body["handoffs"][0]["id"] == hid

    # get one with events
    status, body, _h, _r = http.get(f"/api/handoffs/{hid}")
    assert status == 200
    assert body["handoff"]["id"] == hid
    assert [e["event"] for e in body["events"]] == ["created"]

    # events endpoint
    status, body, _h, _r = http.get(f"/api/handoffs/{hid}/events")
    assert status == 200
    assert body["handoff_id"] == hid
    assert len(body["events"]) == 1

    # claim
    status, body, _h, _r = http.post(f"/api/handoffs/{hid}/claim", {"agent": "pickle"})
    assert status == 200
    assert body["handoff"]["status"] == "in_progress"
    assert body["handoff"]["claimed_by"] == "pickle"

    # conflicting claim -> 409
    status, body, _h, _r = http.post(f"/api/handoffs/{hid}/claim", {"agent": "muse"})
    assert status == 409
    assert body["error"]["code"] == "claim_conflict"
    assert body["error"]["reason"] == "already_claimed"
    assert body["error"]["claimed_by"] == "pickle"

    # complete
    status, body, _h, _r = http.post(
        f"/api/handoffs/{hid}/complete", {"agent": "pickle", "result_summary": "finished over REST"}
    )
    assert status == 200
    assert body["handoff"]["status"] == "done"
    assert body["handoff"]["result_summary"] == "finished over REST"

    # brief
    status, body, _h, _r = http.get("/api/brief")
    assert status == 200
    assert body["counts"]["done"] == 1
    assert "Recently completed" in body["text"]

    # events after the flow
    status, body, _h, _r = http.get(f"/api/handoffs/{hid}/events")
    assert [e["event"] for e in body["events"]] == ["created", "claimed", "completed"]

    # boards
    status, body, _h, _r = http.get("/api/boards")
    assert status == 200
    assert body["boards"][0]["board_id"] == "default"
    assert body["boards"][0]["counts"]["done"] == 1


def test_rest_approval_flow(http):
    status, body, _h, _r = http.post(
        "/api/handoffs",
        {"title": "REST gated", "requires_approval": True, "decision_prompt": "Approve?", "from_agent": "muse"},
    )
    assert status == 201
    hid = body["handoff"]["id"]
    assert body["handoff"]["status"] == "needs_approval"

    # claim blocked -> 409 approval_required
    status, body, _h, _r = http.post(f"/api/handoffs/{hid}/claim", {"agent": "pickle"})
    assert status == 409
    assert body["error"]["reason"] == "approval_required"

    # approving an open handoff is invalid -> 404 for unknown, 409 for wrong state
    status, body, _h, _r = http.post("/api/handoffs/deadbeefcafe/approve", {"decision": "approved"})
    assert status == 404

    # request-approval on a needs_approval handoff -> invalid transition
    status, body, _h, _r = http.post(
        f"/api/handoffs/{hid}/request-approval", {"agent": "muse", "decision_prompt": "again?"}
    )
    assert status == 409
    assert body["error"]["code"] == "invalid_transition"

    # approve
    status, body, _h, _r = http.post(
        f"/api/handoffs/{hid}/approve", {"decision": "approved", "decided_by": "owner", "note": "ship it"}
    )
    assert status == 200
    assert body["handoff"]["status"] == "open"
    assert body["handoff"]["decision_result"]["decision"] == "approved"
    assert body["handoff"]["decision_result"]["note"] == "ship it"

    # claim now works
    status, body, _h, _r = http.post(f"/api/handoffs/{hid}/claim", {"agent": "pickle"})
    assert status == 200

    # request approval mid-flight then reject -> canceled
    status, body, _h, _r = http.post(
        f"/api/handoffs/{hid}/request-approval", {"agent": "pickle", "decision_prompt": "Really?"}
    )
    assert status == 200
    assert body["handoff"]["status"] == "needs_approval"
    status, body, _h, _r = http.post(f"/api/handoffs/{hid}/approve", {"decision": "rejected", "note": "no"})
    assert status == 200
    assert body["handoff"]["status"] == "canceled"

    # completing a canceled handoff -> 409
    status, body, _h, _r = http.post(f"/api/handoffs/{hid}/complete", {"agent": "pickle"})
    assert status == 409
    assert body["error"]["code"] == "invalid_transition"

    # approving an open (non-gated) handoff -> 409 invalid_transition
    status, body, _h, _r = http.post("/api/handoffs", {"title": "plain"})
    plain_id = body["handoff"]["id"]
    status, body, _h, _r = http.post(f"/api/handoffs/{plain_id}/approve", {"decision": "approved"})
    assert status == 409
    assert body["error"]["code"] == "invalid_transition"


def test_rest_filters_and_pagination(http):
    http.post("/api/handoffs", {"title": "a", "priority": "low"})
    _, body, _, _ = http.post("/api/handoffs", {"title": "b", "priority": "high", "board_id": "work"})
    work_id = body["handoff"]["id"]
    http.post("/api/handoffs", {"title": "c", "board_id": "work"})
    _, body, _, _ = http.post(
        "/api/handoffs", {"title": "gated", "board_id": "work", "requires_approval": True, "decision_prompt": "?"}
    )
    gated_id = body["handoff"]["id"]

    _, body, _, _ = http.get("/api/handoffs")
    assert body["count"] == 1

    _, body, _, _ = http.get("/api/handoffs?board_id=work")
    assert body["count"] == 3
    assert body["handoffs"][0]["id"] == work_id  # high priority first

    _, body, _, _ = http.get("/api/handoffs?board_id=work&status=needs_approval")
    assert body["count"] == 1
    assert body["handoffs"][0]["id"] == gated_id

    _, body, _, _ = http.get("/api/handoffs?board_id=*&limit=2")
    assert body["count"] == 2

    _, body, _, _ = http.get("/api/handoffs?board_id=work&status=open&status=needs_approval")
    assert body["count"] == 3

    _, body, _, _ = http.get("/api/handoffs?board_id=work&priority=high")
    assert body["count"] == 1
    assert body["handoffs"][0]["id"] == work_id

    _, body, _, _ = http.get("/api/handoffs?board_id=work&agent=missing-agent")
    assert body["count"] == 0

    _, body, _, _ = http.get("/api/brief?board_id=work")
    assert body["board_id"] == "work"
    assert body["counts"]["total"] == 3


def test_rest_validation_errors(http):
    status, body, _h, _r = http.post("/api/handoffs", {"title": ""})
    assert status == 400
    assert body["error"]["code"] == "validation_error"

    status, body, _h, _r = http.post("/api/handoffs", {"title": "x", "unknown_field": 1})
    assert status == 400
    assert body["error"]["code"] == "validation_error"

    status, body, _h, _r = http.post("/api/handoffs", {"title": "x", "priority": "urgent"})
    assert status == 400

    status, body, _h, _r = http.post("/api/handoffs", body="[1,2,3]")
    assert status == 400
    assert body["error"]["code"] == "validation_error"

    status, body, _h, _r = http.post("/api/handoffs", body="not json")
    assert status == 400

    _, body, _, _ = http.post("/api/handoffs", {"title": "ok"})
    hid = body["handoff"]["id"]

    status, body, _h, _r = http.post(f"/api/handoffs/{hid}/claim", {})
    assert status == 400
    assert body["error"]["code"] == "validation_error"

    status, body, _h, _r = http.post(f"/api/handoffs/{hid}/claim", {"agent": "a", "extra": 1})
    assert status == 400

    status, body, _h, _r = http.post("/api/handoffs/nope/claim", {"agent": "a"})
    assert status == 404
    assert body["error"]["code"] == "not_found"

    status, body, _h, _r = http.get("/api/handoffs/nope")
    assert status == 404

    status, body, _h, _r = http.get("/api/handoffs?limit=abc")
    assert status == 400
    assert body["error"]["code"] == "validation_error"

    status, body, _h, _r = http.get("/api/handoffs?status=bogus")
    assert status == 400

    status, body, _h, _r = http.get("/api/brief?board_id=bad%20board")
    assert status == 400


def test_rest_and_mcp_share_the_same_board(http):
    _, body, _, _ = http.post("/api/handoffs", {"title": "posted via REST", "from_agent": "muse"})
    hid = body["handoff"]["id"]

    _, body, _, _ = http.rpc(rpc("tools/call", {"name": "board_brief", "arguments": {}}))
    assert body["result"]["structuredContent"]["open"][0]["id"] == hid

    _, body, _, _ = http.rpc(
        rpc("tools/call", {"name": "claim_handoff", "arguments": {"handoff_id": hid, "agent": "pickle"}})
    )
    assert body["result"]["structuredContent"]["handoff"]["status"] == "in_progress"

    _, body, _, _ = http.get(f"/api/handoffs/{hid}")
    assert body["handoff"]["claimed_by"] == "pickle"
    assert [e["event"] for e in body["events"]] == ["created", "claimed"]


# ---------------------------------------------------------------------------
# auth
# ---------------------------------------------------------------------------


def test_token_auth(http_server_factory):
    http, _server = http_server_factory(token="s3cr3t-token")

    # /health stays open
    assert http.get("/health")[0] == 200

    # /mcp requires the token
    status, body, headers, _raw = http.rpc(rpc("ping", req_id=1))
    assert status == 401
    assert body["error"]["code"] == "unauthorized"
    assert "bearer" in headers["www-authenticate"].lower()

    status, body, _h, _r = http.rpc(rpc("ping", req_id=2), headers={"Authorization": "Bearer wrong"})
    assert status == 401

    status, body, _h, _r = http.rpc(rpc("ping", req_id=3), headers={"Authorization": "Bearer s3cr3t-token"})
    assert status == 200
    assert body["result"] == {}

    status, body, _h, _r = http.rpc(rpc("ping", req_id=4), headers={"X-API-Key": "s3cr3t-token"})
    assert status == 200

    # REST requires the token too
    status, body, _h, _r = http.get("/api/handoffs")
    assert status == 401
    assert body["error"]["code"] == "unauthorized"

    status, body, _h, _r = http.get("/api/handoffs", headers={"Authorization": "Bearer s3cr3t-token"})
    assert status == 200

    status, body, _h, _r = http.post(
        "/api/handoffs", {"title": "authed"}, headers={"Authorization": "Bearer s3cr3t-token"}
    )
    assert status == 201


# ---------------------------------------------------------------------------
# origin checks
# ---------------------------------------------------------------------------


def test_origin_check_rejects_foreign_browser_origins(http):
    status, body, _h, _r = http.rpc(rpc("ping", req_id=1), headers={"Origin": "https://evil.example"})
    assert status == 403
    assert body["error"]["code"] == "forbidden_origin"

    # localhost origins are always allowed
    for origin in ("http://localhost:3000", "http://127.0.0.1:8080", "https://localhost"):
        status, body, _h, _r = http.rpc(rpc("ping", req_id=2), headers={"Origin": origin})
        assert status == 200, origin

    # REST is protected by the same check
    status, body, _h, _r = http.get("/api/handoffs", headers={"Origin": "https://evil.example"})
    assert status == 403

    # requests without an Origin header (normal MCP clients / curl) are allowed
    assert http.rpc(rpc("ping", req_id=3))[0] == 200


def test_allowed_origins_option(http_server_factory):
    http, _server = http_server_factory(allowed_origins=["https://app.example"])
    assert http.rpc(rpc("ping", req_id=1), headers={"Origin": "https://app.example"})[0] == 200
    assert http.rpc(rpc("ping", req_id=2), headers={"Origin": "https://other.example"})[0] == 403

    http_wild, _server2 = http_server_factory(allowed_origins=["*"])
    assert http_wild.rpc(rpc("ping", req_id=3), headers={"Origin": "https://anything.example"})[0] == 200


def test_options_request_allowed(http):
    status, _body, headers, _raw = http.request("OPTIONS", "/mcp")
    assert status == 204
    assert "POST" in headers["allow"]


# ---------------------------------------------------------------------------
# v0.2.0: update / cancel / reopen via REST, search, recent_limit, HTTP fixes
# ---------------------------------------------------------------------------


def test_rest_update_cancel_reopen_flow(http):
    status, body, _h, _r = http.post(
        "/api/handoffs", {"title": "Old title", "from_agent": "muse", "priority": "low"}
    )
    assert status == 201
    hid = body["handoff"]["id"]

    status, body, _h, _r = http.post(
        f"/api/handoffs/{hid}/update",
        {"agent": "muse", "title": "New title", "priority": "high", "payload": {"n": 1}},
    )
    assert status == 200
    assert body["handoff"]["title"] == "New title"
    assert body["handoff"]["priority"] == "high"
    assert body["handoff"]["payload"] == {"n": 1}

    status, body, _h, _r = http.post(
        f"/api/handoffs/{hid}/claim", {"agent": "pickle"}
    )
    assert status == 200
    status, body, _h, _r = http.post(
        f"/api/handoffs/{hid}/update", {"agent": "muse", "summary": "nope"}
    )
    assert status == 403
    assert body["error"]["code"] == "forbidden"
    status, body, _h, _r = http.post(
        f"/api/handoffs/{hid}/update", {"agent": "pickle", "summary": "working"}
    )
    assert status == 200 and body["handoff"]["summary"] == "working"

    status, body, _h, _r = http.post(f"/api/handoffs/{hid}/cancel", {"agent": "muse"})
    assert status == 403
    status, body, _h, _r = http.post(
        f"/api/handoffs/{hid}/cancel", {"agent": "pickle", "note": "dropped"}
    )
    assert status == 200
    assert body["handoff"]["status"] == "canceled"
    assert body["handoff"]["cancel_reason"] == "dropped"

    status, body, _h, _r = http.post(f"/api/handoffs/{hid}/reopen", {"agent": "owner"})
    assert status == 200
    assert body["handoff"]["status"] == "open"
    assert body["handoff"]["claimed_by"] is None

    status, body, _h, _r = http.get(f"/api/handoffs/{hid}/events")
    assert [e["event"] for e in body["events"]] == [
        "created",
        "updated",
        "claimed",
        "updated",
        "canceled",
        "reopened",
    ]


def test_rest_reopen_rejected_gate_returns_needs_approval(http):
    _, body, _, _ = http.post(
        "/api/handoffs",
        {"title": "Spend", "requires_approval": True, "decision_prompt": "Pay 30 USD?"},
    )
    hid = body["handoff"]["id"]
    assert http.post(f"/api/handoffs/{hid}/approve", {"decision": "rejected"})[0] == 200
    status, body, _h, _r = http.post(f"/api/handoffs/{hid}/reopen", {})
    assert status == 200
    assert body["handoff"]["status"] == "needs_approval"
    assert body["handoff"]["decision_result"] is None
    assert body["handoff"]["decision_prompt"] == "Pay 30 USD?"

    blocked = http.post(f"/api/handoffs/{hid}/claim", {"agent": "pickle"})
    assert blocked[0] == 409
    assert blocked[1]["error"]["reason"] == "approval_required"


def test_rest_new_action_error_statuses(http):
    _, body, _, _ = http.post("/api/handoffs", {"title": "plain"})
    hid = body["handoff"]["id"]

    # update with no fields -> 400
    status, body, _h, _r = http.post(f"/api/handoffs/{hid}/update", {})
    assert status == 400
    assert body["error"]["code"] == "validation_error"

    # reopen an active handoff -> 409
    status, body, _h, _r = http.post(f"/api/handoffs/{hid}/reopen", {})
    assert status == 409
    assert body["error"]["code"] == "invalid_transition"

    # cancel, then edit -> 409
    assert http.post(f"/api/handoffs/{hid}/cancel", {})[0] == 200
    status, body, _h, _r = http.post(f"/api/handoffs/{hid}/update", {"title": "x"})
    assert status == 409

    # cancel again -> 409
    status, body, _h, _r = http.post(f"/api/handoffs/{hid}/cancel", {})
    assert status == 409



def test_rest_search_and_brief_recent_limit(http):
    for title in ("Release notes", "릴리스 노트", "Other"):
        http.post("/api/handoffs", {"title": title})

    status, body, _h, _r = http.get("/api/handoffs?search=release")
    assert status == 200
    assert [h["title"] for h in body["handoffs"]] == ["Release notes"]

    status, body, _h, _r = http.get("/api/handoffs?search=%EB%A6%B4%EB%A6%AC%EC%8A%A4")
    assert status == 200
    assert [h["title"] for h in body["handoffs"]] == ["릴리스 노트"]

    status, body, _h, _r = http.get("/api/handoffs?search=missing")
    assert status == 200 and body["count"] == 0

    status, body, _h, _r = http.get("/api/handoffs?search=" + "x" * 201)
    assert status == 400

    # complete one so the brief has a recently-completed item
    hid = body_id = http.get("/api/handoffs?search=Other")[1]["handoffs"][0]["id"]
    http.post(f"/api/handoffs/{hid}/claim", {"agent": "pickle"})
    http.post(f"/api/handoffs/{hid}/complete", {"agent": "pickle", "result_summary": "ok"})

    status, body, _h, _r = http.get("/api/brief?recent_limit=0")
    assert status == 200 and body["recently_completed"] == []
    status, body, _h, _r = http.get("/api/brief?recent_limit=1")
    assert status == 200 and len(body["recently_completed"]) == 1
    status, body, _h, _r = http.get("/api/brief?recent_limit=abc")
    assert status == 400 and body["error"]["code"] == "validation_error"
    status, body, _h, _r = http.get("/api/brief?recent_limit=-1")
    assert status == 400
    assert body_id == hid


def test_head_returns_headers_without_body(http):
    status, body, headers, raw = http.request("HEAD", "/health")
    assert status == 200
    assert body is None and raw == b""
    assert headers["content-type"].startswith("application/json")
    assert int(headers["content-length"]) > 0

    http.post("/api/handoffs", {"title": "head check"})
    status, body, headers, raw = http.request("HEAD", "/api/handoffs")
    assert status == 200
    assert body is None and raw == b""
    assert int(headers["content-length"]) > 0


def test_unsupported_methods_return_json_405(http):
    for method in ("PUT", "PATCH", "DELETE"):
        status, body, headers, _raw = http.request(method, "/api/handoffs", {"title": "x"})
        assert status == 405, method
        assert headers["allow"] == "GET, POST, OPTIONS"
        assert headers["content-type"].startswith("application/json")
        assert body["error"]["code"] == "method_not_allowed"
        assert method in body["error"]["message"]


def test_cors_headers_for_allowed_origin(http_server_factory):
    http, _server = http_server_factory(allowed_origins=["https://app.example"])

    status, _body, headers, _raw = http.request(
        "OPTIONS", "/mcp", headers={"Origin": "https://app.example"}
    )
    assert status == 204
    assert headers["access-control-allow-origin"] == "https://app.example"
    assert "authorization" in headers["access-control-allow-headers"].lower()
    assert headers["vary"] == "Origin"

    status, _body, headers, _raw = http.get("/api/handoffs", headers={"Origin": "https://app.example"})
    assert status == 200
    assert headers["access-control-allow-origin"] == "https://app.example"

    # foreign origins are still rejected and get no CORS grant
    status, body, headers, _raw = http.request(
        "OPTIONS", "/mcp", headers={"Origin": "https://evil.example"}
    )
    assert status == 204
    assert "access-control-allow-origin" not in headers
    status, body, headers, _raw = http.get("/api/handoffs", headers={"Origin": "https://evil.example"})
    assert status == 403
    assert "access-control-allow-origin" not in headers

    http_wild, _server2 = http_server_factory(allowed_origins=["*"])
    _s, _b, headers, _raw = http_wild.get("/api/handoffs", headers={"Origin": "https://anything.example"})
    assert headers["access-control-allow-origin"] == "*"


def test_index_lists_v020_endpoints(http):
    status, body, _h, _r = http.get("/")
    assert status == 200
    for key in ("update", "cancel", "reopen"):
        assert key in body["endpoints"]
    assert "recent_limit" in body["endpoints"]["brief"]


def test_mcp_v020_tools_over_http(http):
    status, body, _h, _r = http.rpc(rpc("tools/list", req_id=1))
    assert status == 200
    names = [t["name"] for t in body["result"]["tools"]]
    for name in ("update_handoff", "cancel_handoff", "reopen_handoff"):
        assert name in names

    _, body, _, _ = http.rpc(
        rpc("tools/call", {"name": "post_handoff", "arguments": {"title": "http edit"}})
    )
    hid = body["result"]["structuredContent"]["handoff"]["id"]
    _, body, _, _ = http.rpc(
        rpc(
            "tools/call",
            {"name": "update_handoff", "arguments": {"handoff_id": hid, "title": "http edited"}},
        )
    )
    assert body["result"]["structuredContent"]["handoff"]["title"] == "http edited"
    _, body, _, _ = http.rpc(
        rpc("tools/call", {"name": "cancel_handoff", "arguments": {"handoff_id": hid}})
    )
    assert body["result"]["structuredContent"]["handoff"]["status"] == "canceled"
    _, body, _, _ = http.rpc(
        rpc("tools/call", {"name": "reopen_handoff", "arguments": {"handoff_id": hid}})
    )
    assert body["result"]["structuredContent"]["handoff"]["status"] == "open"
