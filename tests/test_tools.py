"""Tool-level tests for the MCP tool implementations (call_tool)."""

from __future__ import annotations

import json

import pytest

from agent_handoff_board.mcp_server import TOOL_NAMES, TOOLS, call_tool

REQUIRED_TOOLS = {
    "post_handoff",
    "list_handoffs",
    "claim_handoff",
    "approve_handoff",
    "complete_handoff",
    "board_brief",
}


def ok(result: dict) -> dict:
    assert result["isError"] is False, result
    assert result["content"][0]["type"] == "text"
    parsed = json.loads(result["content"][0]["text"])
    assert parsed == result["structuredContent"]
    return result["structuredContent"]


def err(result: dict) -> dict:
    assert result["isError"] is True, result
    assert result["content"][0]["type"] == "text"
    error = result["structuredContent"]["error"]
    assert error["code"] in result["content"][0]["text"] or error["message"] in result["content"][0]["text"]
    return error


# ---------------------------------------------------------------------------
# schema
# ---------------------------------------------------------------------------


def test_required_tools_are_exposed():
    assert REQUIRED_TOOLS <= set(TOOL_NAMES)
    assert "request_approval" in TOOL_NAMES
    assert len(TOOL_NAMES) == len(set(TOOL_NAMES)) == len(TOOLS)


def test_tool_schemas_are_well_formed():
    for tool in TOOLS:
        assert set(tool) >= {"name", "description", "inputSchema"}
        assert tool["name"] and tool["description"]
        schema = tool["inputSchema"]
        assert schema["type"] == "object"
        assert isinstance(schema.get("properties", {}), dict)
        for required in schema.get("required", []):
            assert required in schema["properties"], (tool["name"], required)
        for prop in schema["properties"].values():
            assert "description" in prop or "enum" in prop or "default" in prop


def test_every_tool_is_callable_and_never_crashes(store):
    for tool in TOOLS:
        result = call_tool(store, tool["name"], {})
        # Missing required arguments produce a clean tool error, not an exception.
        if tool["inputSchema"].get("required"):
            assert err(result)["code"] == "validation_error", tool["name"]
        else:
            ok(result)


# ---------------------------------------------------------------------------
# happy-path workflows through tools
# ---------------------------------------------------------------------------


def test_post_list_claim_complete_via_tools(store):
    posted = ok(
        call_tool(
            store,
            "post_handoff",
            {
                "title": "Publish episode 12",
                "summary": "Upload the finished cut and schedule it for 19:00.",
                "from_agent": "muse",
                "to_agent": "pickle",
                "priority": "high",
                "payload": {"video": "ep12.mp4", "slot": "19:00"},
            },
        )
    )
    h = posted["handoff"]
    assert h["status"] == "open"
    assert h["payload"] == {"video": "ep12.mp4", "slot": "19:00"}

    listed = ok(call_tool(store, "list_handoffs", {}))
    assert listed["count"] == 1
    assert listed["handoffs"][0]["id"] == h["id"]

    # wrong agent cannot claim an addressed handoff
    conflict = err(call_tool(store, "claim_handoff", {"handoff_id": h["id"], "agent": "vooy"}))
    assert conflict["code"] == "claim_conflict"
    assert conflict["reason"] == "assigned_to_other"

    claimed = ok(call_tool(store, "claim_handoff", {"handoff_id": h["id"], "agent": "pickle"}))["handoff"]
    assert claimed["status"] == "in_progress"
    assert claimed["claimed_by"] == "pickle"

    # someone else cannot claim again
    second = err(call_tool(store, "claim_handoff", {"handoff_id": h["id"], "agent": "claude-duet"}))
    assert second["code"] == "claim_conflict"
    assert second["reason"] == "already_claimed"
    assert second["claimed_by"] == "pickle"

    done = ok(
        call_tool(
            store,
            "complete_handoff",
            {"handoff_id": h["id"], "agent": "pickle", "result_summary": "Scheduled for 19:00 KST."},
        )
    )["handoff"]
    assert done["status"] == "done"
    assert done["result_summary"] == "Scheduled for 19:00 KST."

    brief = ok(call_tool(store, "board_brief", {}))
    assert brief["counts"]["done"] == 1
    assert brief["recently_completed"][0]["id"] == h["id"]
    assert "default" in brief["text"]


def test_approval_gate_via_tools(store):
    posted = ok(
        call_tool(
            store,
            "post_handoff",
            {
                "title": "Buy a domain",
                "from_agent": "muse",
                "requires_approval": True,
                "decision_prompt": "Buy example.com for 12 USD?",
            },
        )
    )["handoff"]
    assert posted["status"] == "needs_approval"

    brief = ok(call_tool(store, "board_brief", {}))
    assert brief["counts"]["needs_approval"] == 1
    assert brief["pending_approvals"][0]["decision_prompt"] == "Buy example.com for 12 USD?"
    assert "Buy example.com for 12 USD?" in brief["text"]

    blocked = err(call_tool(store, "claim_handoff", {"handoff_id": posted["id"], "agent": "pickle"}))
    assert blocked["reason"] == "approval_required"
    assert blocked["current_status"] == "needs_approval"

    approved = ok(
        call_tool(
            store,
            "approve_handoff",
            {"handoff_id": posted["id"], "decision": "approved", "decided_by": "owner", "note": "worth it"},
        )
    )["handoff"]
    assert approved["status"] == "open"
    assert approved["decision_result"]["decision"] == "approved"
    assert approved["decision_result"]["note"] == "worth it"

    claimed = ok(call_tool(store, "claim_handoff", {"handoff_id": posted["id"], "agent": "pickle"}))["handoff"]
    assert claimed["status"] == "in_progress"


def test_rejection_via_tools(store):
    posted = ok(
        call_tool(
            store,
            "post_handoff",
            {"title": "Mass email", "requires_approval": True, "decision_prompt": "Email everyone?"},
        )
    )["handoff"]
    rejected = ok(
        call_tool(store, "approve_handoff", {"handoff_id": posted["id"], "decision": "rejected", "note": "no"})
    )["handoff"]
    assert rejected["status"] == "canceled"
    blocked = err(call_tool(store, "claim_handoff", {"handoff_id": posted["id"], "agent": "pickle"}))
    assert blocked["reason"] == "not_open"
    assert blocked["current_status"] == "canceled"


def test_request_approval_via_tools(store):
    posted = ok(call_tool(store, "post_handoff", {"title": "Renew hosting", "from_agent": "muse"}))["handoff"]
    claimed = ok(call_tool(store, "claim_handoff", {"handoff_id": posted["id"], "agent": "pickle"}))["handoff"]
    assert claimed["status"] == "in_progress"

    other = err(
        call_tool(
            store,
            "request_approval",
            {"handoff_id": posted["id"], "agent": "muse", "decision_prompt": "Renew for 60 USD?"},
        )
    )
    assert other["code"] == "forbidden"

    held = ok(
        call_tool(
            store,
            "request_approval",
            {"handoff_id": posted["id"], "agent": "pickle", "decision_prompt": "Renew for 60 USD?"},
        )
    )["handoff"]
    assert held["status"] == "needs_approval"
    assert held["claimed_by"] == "pickle"
    assert held["decision_prompt"] == "Renew for 60 USD?"

    resumed = ok(
        call_tool(store, "approve_handoff", {"handoff_id": posted["id"], "decision": "approved"})
    )["handoff"]
    assert resumed["status"] == "in_progress"
    done = ok(
        call_tool(
            store,
            "complete_handoff",
            {"handoff_id": posted["id"], "agent": "pickle", "result_summary": "Renewed until 2027."},
        )
    )["handoff"]
    assert done["status"] == "done"
    assert [e["event"] for e in store.get_events(posted["id"])] == [
        "created",
        "claimed",
        "approval_requested",
        "approved",
        "completed",
    ]


def test_list_handoffs_filters_through_tools(store):
    a = ok(call_tool(store, "post_handoff", {"title": "alpha", "board_id": "b1", "priority": "low"}))["handoff"]
    b = ok(call_tool(store, "post_handoff", {"title": "beta", "board_id": "b1", "priority": "high"}))["handoff"]
    c = ok(call_tool(store, "post_handoff", {"title": "gamma", "board_id": "b2"}))["handoff"]

    default_board = ok(call_tool(store, "list_handoffs", {}))
    assert default_board["count"] == 0

    b1 = ok(call_tool(store, "list_handoffs", {"board_id": "b1"}))
    assert [h["id"] for h in b1["handoffs"]] == [b["id"], a["id"]]

    everything = ok(call_tool(store, "list_handoffs", {"board_id": "*"}))
    assert {h["id"] for h in everything["handoffs"]} == {a["id"], b["id"], c["id"]}

    limited = ok(call_tool(store, "list_handoffs", {"board_id": "*", "limit": 1}))
    assert limited["count"] == 1

    by_status = ok(call_tool(store, "list_handoffs", {"board_id": "b2", "status": ["open", "done"]}))
    assert [h["id"] for h in by_status["handoffs"]] == [c["id"]]

    high = ok(call_tool(store, "list_handoffs", {"board_id": "b1", "priority": "high"}))
    assert [h["id"] for h in high["handoffs"]] == [b["id"]]


# ---------------------------------------------------------------------------
# error handling
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "tool_name,arguments,expected_code",
    [
        ("post_handoff", {}, "validation_error"),
        ("post_handoff", {"title": 123}, "validation_error"),
        ("post_handoff", {"title": "x", "priority": "urgent"}, "validation_error"),
        ("post_handoff", {"title": "x", "bogus": True}, "validation_error"),
        ("post_handoff", {"title": "x", "requires_approval": "yes"}, "validation_error"),
        ("post_handoff", {"title": "x", "requires_approval": True}, "validation_error"),
        ("post_handoff", {"title": "x", "payload": [1, 2]}, "validation_error"),
        ("claim_handoff", {"handoff_id": "deadbeefcafe", "agent": "a"}, "not_found"),
        ("claim_handoff", {"handoff_id": "", "agent": "a"}, "validation_error"),
        ("claim_handoff", {"handoff_id": "x"}, "validation_error"),
        ("approve_handoff", {"handoff_id": "deadbeefcafe", "decision": "approved"}, "not_found"),
        ("approve_handoff", {"handoff_id": "missing", "decision": "maybe"}, "validation_error"),
        ("approve_handoff", {"handoff_id": "missing", "decision": "approved"}, "not_found"),
        ("complete_handoff", {"agent": "a"}, "validation_error"),
        ("request_approval", {"handoff_id": "x", "agent": "a"}, "validation_error"),
        ("list_handoffs", {"limit": "many"}, "validation_error"),
        ("list_handoffs", {"limit": 0}, "validation_error"),
        ("list_handoffs", {"status": "nope"}, "validation_error"),
        ("list_handoffs", {"status": 7}, "validation_error"),
        ("list_handoffs", {"board_id": "bad board"}, "validation_error"),
        ("board_brief", {"board_id": "bad board"}, "validation_error"),
        ("board_brief", {"nope": 1}, "validation_error"),
    ],
)
def test_tool_errors_are_clean(store, tool_name, arguments, expected_code):
    error = err(call_tool(store, tool_name, arguments))
    assert error["code"] == expected_code


def test_approve_on_non_gated_handoff_is_invalid_transition(store):
    posted = ok(call_tool(store, "post_handoff", {"title": "plain"}))["handoff"]
    error = err(call_tool(store, "approve_handoff", {"handoff_id": posted["id"], "decision": "approved"}))
    assert error["code"] == "invalid_transition"
    assert error["current_status"] == "open"


def test_complete_on_open_handoff_is_invalid_transition(store):
    posted = ok(call_tool(store, "post_handoff", {"title": "plain"}))["handoff"]
    error = err(call_tool(store, "complete_handoff", {"handoff_id": posted["id"], "agent": "a"}))
    assert error["code"] == "invalid_transition"
    assert error["current_status"] == "open"


def test_complete_by_wrong_agent_is_forbidden(store):
    posted = ok(call_tool(store, "post_handoff", {"title": "plain"}))["handoff"]
    ok(call_tool(store, "claim_handoff", {"handoff_id": posted["id"], "agent": "winner"}))
    error = err(call_tool(store, "complete_handoff", {"handoff_id": posted["id"], "agent": "loser"}))
    assert error["code"] == "forbidden"
    assert error["claimed_by"] == "winner"


def test_unknown_tool_name_in_call_tool(store):
    error = err(call_tool(store, "not_a_tool", {}))
    assert error["code"] == "validation_error"


def test_non_mapping_arguments(store):
    error = err(call_tool(store, "board_brief", ["not", "a", "mapping"]))  # type: ignore[arg-type]
    assert error["code"] == "validation_error"


# ---------------------------------------------------------------------------
# v0.2.0: update / cancel / reopen, search, recent_limit
# ---------------------------------------------------------------------------


def test_edit_cancel_reopen_tools_are_exposed():
    for name in ("update_handoff", "cancel_handoff", "reopen_handoff"):
        assert name in TOOL_NAMES
    schema = {t["name"]: t["inputSchema"] for t in TOOLS}
    assert schema["update_handoff"]["required"] == ["handoff_id"]
    assert "payload" in schema["update_handoff"]["properties"]
    assert schema["cancel_handoff"]["required"] == ["handoff_id"]
    assert schema["reopen_handoff"]["required"] == ["handoff_id"]
    assert "search" in schema["list_handoffs"]["properties"]
    assert "recent_limit" in schema["board_brief"]["properties"]


def test_update_cancel_reopen_via_tools(store):
    posted = ok(
        call_tool(
            store,
            "post_handoff",
            {"title": "Draft episode 13", "summary": "old notes", "from_agent": "muse", "priority": "low"},
        )
    )["handoff"]

    updated = ok(
        call_tool(
            store,
            "update_handoff",
            {
                "handoff_id": posted["id"],
                "agent": "muse",
                "title": "Publish episode 13",
                "priority": "high",
                "to_agent": "pickle",
                "payload": {"slot": "19:00"},
            },
        )
    )["handoff"]
    assert updated["title"] == "Publish episode 13"
    assert updated["priority"] == "high"
    assert updated["to_agent"] == "pickle"
    assert updated["payload"] == {"slot": "19:00"}

    # the updated priority shows up in the brief
    brief = ok(call_tool(store, "board_brief", {"recent_limit": 0}))
    assert brief["open"][0]["title"] == "Publish episode 13"
    assert brief["recently_completed"] == []

    canceled = ok(call_tool(store, "cancel_handoff", {"handoff_id": posted["id"], "agent": "muse", "note": "rescheduled"}))[
        "handoff"
    ]
    assert canceled["status"] == "canceled"
    assert canceled["cancel_reason"] == "rescheduled"
    assert ok(call_tool(store, "board_brief", {}))["counts"]["canceled"] == 1

    reopened = ok(call_tool(store, "reopen_handoff", {"handoff_id": posted["id"], "agent": "owner", "note": "back on"}))[
        "handoff"
    ]
    assert reopened["status"] == "open"
    assert reopened["cancel_reason"] is None
    assert ok(call_tool(store, "claim_handoff", {"handoff_id": posted["id"], "agent": "pickle"}))["handoff"]["status"] == "in_progress"

    # a claimed handoff can be edited only by its claimer
    forbidden = err(
        call_tool(store, "update_handoff", {"handoff_id": posted["id"], "agent": "muse", "summary": "x"})
    )
    assert forbidden["code"] == "forbidden"
    ok_edit = ok(
        call_tool(store, "update_handoff", {"handoff_id": posted["id"], "agent": "pickle", "summary": "working"})
    )
    assert ok_edit["handoff"]["summary"] == "working"

    completed = ok(
        call_tool(
            store,
            "complete_handoff",
            {"handoff_id": posted["id"], "agent": "pickle", "result_summary": "published"},
        )
    )["handoff"]
    assert completed["status"] == "done"
    again = ok(call_tool(store, "reopen_handoff", {"handoff_id": posted["id"]}))["handoff"]
    assert again["status"] == "open"
    assert again["claimed_by"] is None
    assert again["result_summary"] is None
    assert [e["event"] for e in store.get_events(posted["id"])] == [
        "created",
        "updated",
        "canceled",
        "reopened",
        "claimed",
        "updated",
        "completed",
        "reopened",
    ]


def test_reopen_rejected_gate_via_tools_goes_back_to_needs_approval(store):
    posted = ok(
        call_tool(
            store,
            "post_handoff",
            {"title": "Buy ads", "requires_approval": True, "decision_prompt": "Spend 50 USD?"},
        )
    )["handoff"]
    ok(call_tool(store, "approve_handoff", {"handoff_id": posted["id"], "decision": "rejected", "note": "no"}))
    reopened = ok(call_tool(store, "reopen_handoff", {"handoff_id": posted["id"]}))["handoff"]
    assert reopened["status"] == "needs_approval"
    assert reopened["decision_result"] is None
    assert reopened["decision_prompt"] == "Spend 50 USD?"
    blocked = err(call_tool(store, "claim_handoff", {"handoff_id": posted["id"], "agent": "pickle"}))
    assert blocked["reason"] == "approval_required"


def test_list_handoffs_search_through_tools(store):
    ok(call_tool(store, "post_handoff", {"title": "Release notes", "summary": "v0.2 draft", "board_id": "b1"}))
    ok(call_tool(store, "post_handoff", {"title": "릴리스 노트", "summary": "초안", "board_id": "b1"}))
    ok(call_tool(store, "post_handoff", {"title": "Other", "board_id": "b1"}))

    found = ok(call_tool(store, "list_handoffs", {"board_id": "b1", "search": "RELEASE"}))
    assert found["count"] == 1
    assert found["handoffs"][0]["title"] == "Release notes"

    korean = ok(call_tool(store, "list_handoffs", {"board_id": "b1", "search": "초안"}))
    assert [h["title"] for h in korean["handoffs"]] == ["릴리스 노트"]

    none = ok(call_tool(store, "list_handoffs", {"board_id": "b1", "search": "missing"}))
    assert none["count"] == 0
    assert none["handoffs"] == []


def test_board_brief_recent_limit_through_tools(store):
    for i in range(3):
        h = ok(call_tool(store, "post_handoff", {"title": f"job-{i}"}))["handoff"]
        ok(call_tool(store, "claim_handoff", {"handoff_id": h["id"], "agent": "pickle"}))
        ok(call_tool(store, "complete_handoff", {"handoff_id": h["id"], "agent": "pickle", "result_summary": "ok"}))
    assert len(ok(call_tool(store, "board_brief", {"recent_limit": 1}))["recently_completed"]) == 1
    assert ok(call_tool(store, "board_brief", {"recent_limit": 0}))["recently_completed"] == []


@pytest.mark.parametrize(
    "tool_name,arguments,expected_code",
    [
        ("update_handoff", {}, "validation_error"),
        ("update_handoff", {"handoff_id": "x"}, "validation_error"),
        ("update_handoff", {"handoff_id": "x", "bogus": 1, "title": "t"}, "validation_error"),
        ("update_handoff", {"handoff_id": "deadbeefcafe", "title": "t"}, "not_found"),
        ("update_handoff", {"handoff_id": "x", "title": "t", "payload": [1]}, "validation_error"),
        ("cancel_handoff", {}, "validation_error"),
        ("cancel_handoff", {"handoff_id": "x", "bogus": 1}, "validation_error"),
        ("cancel_handoff", {"handoff_id": "deadbeefcafe"}, "not_found"),
        ("reopen_handoff", {}, "validation_error"),
        ("reopen_handoff", {"handoff_id": "x", "bogus": 1}, "validation_error"),
        ("reopen_handoff", {"handoff_id": "deadbeefcafe"}, "not_found"),
        ("list_handoffs", {"search": 5}, "validation_error"),
        ("list_handoffs", {"search": "x" * 201}, "validation_error"),
        ("board_brief", {"recent_limit": -1}, "validation_error"),
        ("board_brief", {"recent_limit": 101}, "validation_error"),
        ("board_brief", {"recent_limit": "5"}, "validation_error"),
    ],
)
def test_v020_tool_errors_are_clean(store, tool_name, arguments, expected_code):
    error = err(call_tool(store, tool_name, arguments))
    assert error["code"] == expected_code


def test_reopen_open_handoff_via_tool_is_invalid_transition(store):
    posted = ok(call_tool(store, "post_handoff", {"title": "plain"}))["handoff"]
    error = err(call_tool(store, "reopen_handoff", {"handoff_id": posted["id"]}))
    assert error["code"] == "invalid_transition"
    assert error["current_status"] == "open"


def test_cancel_claimed_handoff_by_wrong_agent_via_tool_is_forbidden(store):
    posted = ok(call_tool(store, "post_handoff", {"title": "plain"}))["handoff"]
    ok(call_tool(store, "claim_handoff", {"handoff_id": posted["id"], "agent": "winner"}))
    error = err(call_tool(store, "cancel_handoff", {"handoff_id": posted["id"], "agent": "loser"}))
    assert error["code"] == "forbidden"
    assert error["claimed_by"] == "winner"
