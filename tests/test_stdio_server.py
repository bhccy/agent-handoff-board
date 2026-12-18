"""End-to-end tests against the real ``agent-handoff mcp --stdio`` subprocess."""

from __future__ import annotations

from agent_handoff_board.mcp_server import TOOL_NAMES
from agent_handoff_board.store import HandoffStore


def test_stdio_initialize_and_tools_list(stdio_client):
    init = stdio_client.initialize()
    assert init["jsonrpc"] == "2.0"
    result = init["result"]
    assert result["protocolVersion"] == "2025-03-26"
    assert result["serverInfo"]["name"] == "agent-handoff-board"
    assert result["capabilities"]["tools"]["listChanged"] is False

    # The initialized notification produces no output; the next line must be the tools/list response.
    tools_response = stdio_client.request("tools/list")
    assert tools_response["id"] is not None
    names = [t["name"] for t in tools_response["result"]["tools"]]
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


def test_stdio_full_workflow(stdio_client):
    stdio_client.initialize()

    post = stdio_client.call_tool(
        "post_handoff",
        {
            "title": "Publish the newsletter",
            "summary": "Use the December draft.",
            "from_agent": "muse",
            "priority": "high",
        },
    )
    assert post["isError"] is False
    handoff = post["structuredContent"]["handoff"]
    hid = handoff["id"]
    assert handoff["status"] == "open"

    listed = stdio_client.call_tool("list_handoffs", {"status": "open"})
    assert listed["structuredContent"]["count"] == 1

    claim = stdio_client.call_tool("claim_handoff", {"handoff_id": hid, "agent": "claude-duet"})
    assert claim["structuredContent"]["handoff"]["claimed_by"] == "claude-duet"

    conflict = stdio_client.call_tool("claim_handoff", {"handoff_id": hid, "agent": "pickle"})
    assert conflict["isError"] is True
    assert conflict["structuredContent"]["error"]["code"] == "claim_conflict"
    assert conflict["structuredContent"]["error"]["reason"] == "already_claimed"
    assert "claude-duet" in conflict["content"][0]["text"]

    done = stdio_client.call_tool(
        "complete_handoff",
        {"handoff_id": hid, "agent": "claude-duet", "result_summary": "Newsletter sent to 120 people."},
    )
    assert done["structuredContent"]["handoff"]["status"] == "done"
    assert done["structuredContent"]["handoff"]["result_summary"] == "Newsletter sent to 120 people."

    brief = stdio_client.call_tool("board_brief")
    assert brief["structuredContent"]["counts"]["done"] == 1
    assert "Recently completed (1):" in brief["structuredContent"]["text"]


def test_stdio_approval_gate(stdio_client):
    stdio_client.initialize()
    posted = stdio_client.call_tool(
        "post_handoff",
        {
            "title": "Send invoice",
            "requires_approval": True,
            "decision_prompt": "Send invoice #12 for 300 USD?",
            "from_agent": "pickle",
        },
    )
    hid = posted["structuredContent"]["handoff"]["id"]
    assert posted["structuredContent"]["handoff"]["status"] == "needs_approval"

    blocked = stdio_client.call_tool("claim_handoff", {"handoff_id": hid, "agent": "muse"})
    assert blocked["isError"] is True
    assert blocked["structuredContent"]["error"]["reason"] == "approval_required"

    brief = stdio_client.call_tool("board_brief")
    assert brief["structuredContent"]["counts"]["needs_approval"] == 1
    assert brief["structuredContent"]["pending_approvals"][0]["decision_prompt"] == "Send invoice #12 for 300 USD?"

    approved = stdio_client.call_tool(
        "approve_handoff", {"handoff_id": hid, "decision": "approved", "decided_by": "owner"}
    )
    assert approved["structuredContent"]["handoff"]["status"] == "open"

    claimed = stdio_client.call_tool("claim_handoff", {"handoff_id": hid, "agent": "muse"})
    assert claimed["structuredContent"]["handoff"]["status"] == "in_progress"


def test_stdio_jsonrpc_errors_are_reported(stdio_client):
    stdio_client.initialize()

    unknown_method = stdio_client.request("totally/unknown", {}, req_id="m-1")
    assert unknown_method["id"] == "m-1"
    assert unknown_method["error"]["code"] == -32601

    unknown_tool = stdio_client.request("tools/call", {"name": "nope", "arguments": {}}, req_id="t-1")
    assert unknown_tool["error"]["code"] == -32602

    stdio_client.send_raw("{broken json")
    parse_error = stdio_client.recv()
    assert parse_error["id"] is None
    assert parse_error["error"]["code"] == -32700

    # the connection still works after a parse error
    pong = stdio_client.request("ping", req_id="p-1")
    assert pong == {"jsonrpc": "2.0", "id": "p-1", "result": {}}


def test_stdio_notification_gets_no_reply(stdio_client):
    stdio_client.initialize()
    stdio_client.notify("notifications/initialized")
    stdio_client.notify("notifications/cancelled", {"requestId": 99})
    pong = stdio_client.request("ping", req_id="after-noise")
    assert pong["id"] == "after-noise"


def test_stdio_batch_and_notification_only_batch(stdio_client):
    stdio_client.initialize()

    stdio_client.send(
        [
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ]
    )
    batch = stdio_client.recv()
    assert isinstance(batch, list) and len(batch) == 2
    assert batch[0]["result"] == {}
    assert [t["name"] for t in batch[1]["result"]["tools"]] == list(TOOL_NAMES)

    # a batch containing only notifications gets no response at all
    stdio_client.send([{"jsonrpc": "2.0", "method": "notifications/initialized"}])
    pong = stdio_client.request("ping", req_id="sync")
    assert pong["id"] == "sync"


def test_stdio_writes_are_durable_in_sqlite(stdio_client, db_path):
    stdio_client.initialize()
    posted = stdio_client.call_tool("post_handoff", {"title": "durable", "from_agent": "muse"})
    hid = posted["structuredContent"]["handoff"]["id"]

    # read the same SQLite file from another connection while the server is still running
    check = HandoffStore(db_path)
    try:
        handoff = check.get_handoff(hid)
        assert handoff["title"] == "durable"
        assert handoff["from_agent"] == "muse"
    finally:
        check.close()


def test_stdio_exits_cleanly_on_eof(stdio_client):
    stdio_client.initialize()
    stdio_client.proc.stdin.close()
    assert stdio_client.proc.wait(timeout=10) == 0
