"""Store-level tests: CRUD, atomic claim, approval gate, audit events, brief."""

from __future__ import annotations

import sqlite3
import threading

import pytest

from agent_handoff_board.errors import (
    AmbiguousId,
    AuthorizationError,
    ClaimConflict,
    HandoffNotFound,
    InvalidTransition,
    ValidationError,
)
from agent_handoff_board.store import STATUSES, HandoffStore


def post(store: HandoffStore, **overrides):
    kwargs = {"title": "Default task", "from_agent": "muse"}
    kwargs.update(overrides)
    return store.post_handoff(**kwargs)


# ---------------------------------------------------------------------------
# create / read
# ---------------------------------------------------------------------------


def test_post_handoff_defaults(store: HandoffStore):
    h = store.post_handoff(title="Write release notes")
    assert len(h["id"]) == 12
    assert all(c in "0123456789abcdef" for c in h["id"])
    assert h["board_id"] == "default"
    assert h["title"] == "Write release notes"
    assert h["summary"] == ""
    assert h["from_agent"] == ""
    assert h["to_agent"] == ""
    assert h["status"] == "open"
    assert h["priority"] == "normal"
    assert h["payload"] == {}
    assert h["decision_prompt"] is None
    assert h["decision_result"] is None
    assert h["result_summary"] is None
    assert h["claimed_by"] is None
    assert h["claimed_at"] is None
    assert h["requires_approval"] is False
    assert h["decided_by"] is None
    assert h["created_at"].endswith("Z")
    assert h["updated_at"] == h["created_at"]


def test_post_handoff_roundtrip_all_fields(store: HandoffStore):
    payload = {"url": "https://example.com", "steps": [1, 2, 3], "메모": "한글 값"}
    h = post(
        store,
        title="한글 제목 — publish",
        summary="Detailed context\nwith two lines",
        from_agent="muse",
        to_agent="claude-duet",
        board_id="work",
        priority="high",
        payload=payload,
    )
    got = store.get_handoff(h["id"])
    assert got == h
    assert got["board_id"] == "work"
    assert got["priority"] == "high"
    assert got["payload"] == payload
    assert got["summary"] == "Detailed context\nwith two lines"


def test_get_handoff_not_found(store: HandoffStore):
    with pytest.raises(HandoffNotFound) as excinfo:
        store.get_handoff("deadbeefcafe")
    assert excinfo.value.code == "not_found"


def test_get_handoff_empty_id_is_validation_error(store: HandoffStore):
    with pytest.raises(ValidationError):
        store.get_handoff("   ")


def test_short_id_prefix_resolves(store: HandoffStore):
    h = post(store)
    assert store.get_handoff(h["id"][:6])["id"] == h["id"]
    assert store.get_handoff(h["id"][:3].upper())["id"] == h["id"]


def test_ambiguous_prefix_raises(store: HandoffStore):
    # Insert two handoffs that share a prefix directly (bypassing the random id generator).
    conn = sqlite3.connect(store.path)
    try:
        for hid in ("abc111111111", "abc222222222"):
            conn.execute(
                "INSERT INTO handoffs (id, board_id, title, status, priority, payload, created_at, updated_at) "
                "VALUES (?, 'default', 'raw', 'open', 'normal', '{}', '2026-01-01T00:00:00.000Z', "
                "'2026-01-01T00:00:00.000Z')",
                (hid,),
            )
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(AmbiguousId) as excinfo:
        store.get_handoff("abc")
    assert set(excinfo.value.details["matches"]) == {"abc111111111", "abc222222222"}
    assert store.get_handoff("abc1")["id"] == "abc111111111"


def test_unknown_prefix_is_not_found(store: HandoffStore):
    with pytest.raises(HandoffNotFound):
        store.get_handoff("fffffff")


@pytest.mark.parametrize(
    "overrides",
    [
        {"title": ""},
        {"title": "   "},
        {"title": "x" * 201},
        {"priority": "urgent"},
        {"priority": 3},
        {"board_id": "bad board!"},
        {"board_id": "x" * 65},
        {"payload": ["not", "a", "dict"]},
        {"payload": {"bad": object()}},
        {"requires_approval": "yes"},
    ],
)
def test_post_handoff_validation_errors(store: HandoffStore, overrides):
    kwargs = {"title": "ok"}
    kwargs.update(overrides)
    with pytest.raises(ValidationError):
        store.post_handoff(**kwargs)
    assert store.list_handoffs() == []


def test_requires_approval_needs_decision_prompt(store: HandoffStore):
    with pytest.raises(ValidationError, match="decision_prompt"):
        store.post_handoff(title="x", requires_approval=True)
    with pytest.raises(ValidationError):
        store.post_handoff(title="x", requires_approval=True, decision_prompt="   ")


def test_post_handoff_requires_approval_starts_in_needs_approval(store: HandoffStore):
    h = store.post_handoff(
        title="Spend budget on ads",
        requires_approval=True,
        decision_prompt="Approve spending 50 USD on ads?",
    )
    assert h["status"] == "needs_approval"
    assert h["requires_approval"] is True
    assert h["decision_prompt"] == "Approve spending 50 USD on ads?"


# ---------------------------------------------------------------------------
# boards
# ---------------------------------------------------------------------------


def test_boards_auto_register_and_count(store: HandoffStore):
    post(store)
    post(store, board_id="work")
    post(store, board_id="work")
    store.create_board("ideas", title="Ideas")
    boards = {b["board_id"]: b for b in store.list_boards()}
    assert set(boards) == {"default", "work", "ideas"}
    assert boards["default"]["counts"]["open"] == 1
    assert boards["work"]["counts"]["total"] == 2
    assert boards["ideas"]["title"] == "Ideas"
    assert boards["ideas"]["counts"]["total"] == 0


def test_board_isolation(store: HandoffStore):
    a = post(store, title="default item")
    b = post(store, title="work item", board_id="work")
    assert [h["id"] for h in store.list_handoffs()] == [a["id"]]
    assert [h["id"] for h in store.list_handoffs("work")] == [b["id"]]
    assert {h["id"] for h in store.list_handoffs("*")} == {a["id"], b["id"]}
    brief = store.board_brief("default")
    assert brief["counts"]["total"] == 1
    assert brief["open"][0]["id"] == a["id"]


# ---------------------------------------------------------------------------
# claim
# ---------------------------------------------------------------------------


def test_claim_success(store: HandoffStore):
    h = post(store)
    claimed = store.claim_handoff(h["id"], "claude-code")
    assert claimed["id"] == h["id"]
    assert claimed["status"] == "in_progress"
    assert claimed["claimed_by"] == "claude-code"
    assert claimed["claimed_at"] is not None
    assert claimed["updated_at"] >= h["updated_at"]
    events = store.get_events(h["id"])
    assert [e["event"] for e in events] == ["created", "claimed"]
    assert events[1]["from_status"] == "open"
    assert events[1]["to_status"] == "in_progress"
    assert events[1]["agent"] == "claude-code"


def test_second_claim_is_rejected(store: HandoffStore):
    h = post(store)
    store.claim_handoff(h["id"], "agent-a")
    with pytest.raises(ClaimConflict) as excinfo:
        store.claim_handoff(h["id"], "agent-b")
    err = excinfo.value
    assert err.details["reason"] == "already_claimed"
    assert err.details["current_status"] == "in_progress"
    assert err.details["claimed_by"] == "agent-a"
    assert err.details["handoff_id"] == h["id"]
    assert store.get_handoff(h["id"])["claimed_by"] == "agent-a"
    assert [e["event"] for e in store.get_events(h["id"])].count("claimed") == 1


def test_claim_needs_approval_is_blocked(store: HandoffStore):
    h = store.post_handoff(title="gated", requires_approval=True, decision_prompt="ok?")
    with pytest.raises(ClaimConflict) as excinfo:
        store.claim_handoff(h["id"], "agent-a")
    assert excinfo.value.details["reason"] == "approval_required"
    assert excinfo.value.details["decision_prompt"] == "ok?"
    assert store.get_handoff(h["id"])["status"] == "needs_approval"


def test_claim_done_and_canceled_are_blocked(store: HandoffStore):
    h = post(store)
    store.claim_handoff(h["id"], "agent-a")
    store.complete_handoff(h["id"], "agent-a", "done")
    with pytest.raises(ClaimConflict) as excinfo:
        store.claim_handoff(h["id"], "agent-b")
    assert excinfo.value.details["reason"] == "not_open"
    assert excinfo.value.details["current_status"] == "done"

    h2 = store.post_handoff(title="gated", requires_approval=True, decision_prompt="ok?")
    store.approve_handoff(h2["id"], "rejected")
    with pytest.raises(ClaimConflict) as excinfo2:
        store.claim_handoff(h2["id"], "agent-b")
    assert excinfo2.value.details["reason"] == "not_open"
    assert excinfo2.value.details["current_status"] == "canceled"


def test_claim_assigned_to_other_agent_is_rejected(store: HandoffStore):
    h = post(store, to_agent="claude-code")
    with pytest.raises(ClaimConflict) as excinfo:
        store.claim_handoff(h["id"], "pickle")
    assert excinfo.value.details["reason"] == "assigned_to_other"
    assert excinfo.value.details["assigned_to"] == "claude-code"
    # the intended agent can claim (case-insensitive)
    claimed = store.claim_handoff(h["id"], "Claude-Code")
    assert claimed["claimed_by"] == "Claude-Code"


@pytest.mark.parametrize("to_agent", ["", "*", "any", "ANY"])
def test_claim_broadcast_to_agent_is_open_to_all(store: HandoffStore, to_agent: str):
    h = post(store, to_agent=to_agent)
    assert store.claim_handoff(h["id"], "pickle")["claimed_by"] == "pickle"


def test_claim_requires_agent(store: HandoffStore):
    h = post(store)
    with pytest.raises(ValidationError):
        store.claim_handoff(h["id"], "   ")


def test_claim_by_prefix(store: HandoffStore):
    h = post(store)
    claimed = store.claim_handoff(h["id"][:5], "agent-a")
    assert claimed["id"] == h["id"]
    assert claimed["status"] == "in_progress"


def test_concurrent_claim_has_exactly_one_winner(db_path):
    seed = HandoffStore(db_path)
    h = seed.post_handoff(title="race me")
    seed.close()

    n = 8
    barrier = threading.Barrier(n)
    results: list[tuple[str, str]] = []
    lock = threading.Lock()

    def worker(i: int) -> None:
        s = HandoffStore(db_path, timeout=10.0)
        try:
            barrier.wait(timeout=10)
            try:
                claimed = s.claim_handoff(h["id"], f"agent-{i}")
                outcome = ("won", claimed["claimed_by"])
            except ClaimConflict as exc:
                outcome = ("conflict", exc.details["reason"])
            with lock:
                results.append(outcome)
        finally:
            s.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)

    assert len(results) == n
    winners = [r for r in results if r[0] == "won"]
    conflicts = [r for r in results if r[0] == "conflict"]
    assert len(winners) == 1, results
    assert len(conflicts) == n - 1
    assert all(r[1] == "already_claimed" for r in conflicts), results

    check = HandoffStore(db_path)
    try:
        final = check.get_handoff(h["id"])
        assert final["status"] == "in_progress"
        assert final["claimed_by"] == winners[0][1]
        claimed_events = [e for e in check.get_events(h["id"]) if e["event"] == "claimed"]
        assert len(claimed_events) == 1
    finally:
        check.close()


# ---------------------------------------------------------------------------
# approval gate
# ---------------------------------------------------------------------------


def test_approval_unlocks_claim(store: HandoffStore):
    h = store.post_handoff(
        title="Send newsletter", requires_approval=True, decision_prompt="Send to 500 subscribers?"
    )
    approved = store.approve_handoff(h["id"], "approved", decided_by="owner", note="go ahead")
    assert approved["status"] == "open"
    assert approved["decided_by"] == "owner"
    assert approved["decision_result"]["decision"] == "approved"
    assert approved["decision_result"]["decided_by"] == "owner"
    assert approved["decision_result"]["note"] == "go ahead"
    assert approved["decision_result"]["decided_at"].endswith("Z")

    events = store.get_events(h["id"])
    assert [e["event"] for e in events] == ["created", "approved"]
    assert events[1]["from_status"] == "needs_approval"
    assert events[1]["to_status"] == "open"
    assert events[1]["agent"] == "owner"

    claimed = store.claim_handoff(h["id"], "agent-a")
    assert claimed["status"] == "in_progress"
    done = store.complete_handoff(h["id"], "agent-a", "sent")
    assert done["status"] == "done"


def test_rejection_cancels_handoff(store: HandoffStore):
    h = store.post_handoff(title="Delete repo", requires_approval=True, decision_prompt="Delete it?")
    rejected = store.approve_handoff(h["id"], "rejected", note="no")
    assert rejected["status"] == "canceled"
    assert rejected["decision_result"]["decision"] == "rejected"
    assert [e["event"] for e in store.get_events(h["id"])] == ["created", "rejected"]


@pytest.mark.parametrize("word", ["approve", "APPROVED", "yes", "true"])
def test_decision_synonyms_approved(store: HandoffStore, word: str):
    h = store.post_handoff(title="x", requires_approval=True, decision_prompt="ok?")
    assert store.approve_handoff(h["id"], word)["status"] == "open"


@pytest.mark.parametrize("word", ["reject", "REJECTED", "no", "false"])
def test_decision_synonyms_rejected(store: HandoffStore, word: str):
    h = store.post_handoff(title="x", requires_approval=True, decision_prompt="ok?")
    assert store.approve_handoff(h["id"], word)["status"] == "canceled"


def test_approve_invalid_decision(store: HandoffStore):
    h = store.post_handoff(title="x", requires_approval=True, decision_prompt="ok?")
    with pytest.raises(ValidationError):
        store.approve_handoff(h["id"], "maybe")
    with pytest.raises(ValidationError):
        store.approve_handoff(h["id"], "")
    assert store.get_handoff(h["id"])["status"] == "needs_approval"


def test_approve_requires_needs_approval_status(store: HandoffStore):
    h = post(store)  # open, not gated
    with pytest.raises(InvalidTransition) as excinfo:
        store.approve_handoff(h["id"], "approved")
    assert excinfo.value.details["current_status"] == "open"
    assert store.get_handoff(h["id"])["status"] == "open"


def test_approve_twice_is_invalid(store: HandoffStore):
    h = store.post_handoff(title="x", requires_approval=True, decision_prompt="ok?")
    store.approve_handoff(h["id"], "approved")
    with pytest.raises(InvalidTransition):
        store.approve_handoff(h["id"], "approved")


# ---------------------------------------------------------------------------
# request_approval mid-flight
# ---------------------------------------------------------------------------


def test_request_approval_from_open_returns_to_open(store: HandoffStore):
    h = post(store)
    req = store.request_approval(h["id"], "muse", "Should I publish this?")
    assert req["status"] == "needs_approval"
    assert req["decision_prompt"] == "Should I publish this?"

    with pytest.raises(ClaimConflict) as excinfo:
        store.claim_handoff(h["id"], "agent-a")
    assert excinfo.value.details["reason"] == "approval_required"

    approved = store.approve_handoff(h["id"], "approved")
    assert approved["status"] == "open"
    assert approved["claimed_by"] is None
    assert store.claim_handoff(h["id"], "agent-a")["status"] == "in_progress"
    assert [e["event"] for e in store.get_events(h["id"])] == [
        "created",
        "approval_requested",
        "approved",
        "claimed",
    ]


def test_request_approval_from_in_progress_keeps_claim(store: HandoffStore):
    h = post(store)
    store.claim_handoff(h["id"], "agent-a")
    req = store.request_approval(h["id"], "agent-a", "Pay the invoice now?")
    assert req["status"] == "needs_approval"
    assert req["claimed_by"] == "agent-a"

    with pytest.raises(ClaimConflict) as excinfo:
        store.claim_handoff(h["id"], "agent-b")
    assert excinfo.value.details["reason"] == "approval_required"

    approved = store.approve_handoff(h["id"], "approved")
    assert approved["status"] == "in_progress"
    assert approved["claimed_by"] == "agent-a"
    done = store.complete_handoff(h["id"], "agent-a", "paid")
    assert done["status"] == "done"


def test_request_approval_rejected_cancels_even_if_claimed(store: HandoffStore):
    h = post(store)
    store.claim_handoff(h["id"], "agent-a")
    store.request_approval(h["id"], "agent-a", "Pay?")
    rejected = store.approve_handoff(h["id"], "rejected", note="too expensive")
    assert rejected["status"] == "canceled"
    with pytest.raises(InvalidTransition):
        store.complete_handoff(h["id"], "agent-a", "should fail")


def test_request_approval_by_non_claimer_is_forbidden(store: HandoffStore):
    h = post(store)
    store.claim_handoff(h["id"], "agent-a")
    with pytest.raises(AuthorizationError):
        store.request_approval(h["id"], "agent-b", "question?")
    assert store.get_handoff(h["id"])["status"] == "in_progress"


def test_request_approval_invalid_states(store: HandoffStore):
    gated = store.post_handoff(title="x", requires_approval=True, decision_prompt="ok?")
    with pytest.raises(InvalidTransition):
        store.request_approval(gated["id"], "agent-a", "again?")
    h = post(store)
    store.claim_handoff(h["id"], "agent-a")
    store.complete_handoff(h["id"], "agent-a", "done")
    with pytest.raises(InvalidTransition):
        store.request_approval(h["id"], "agent-a", "again?")
    open_h = post(store)
    with pytest.raises(ValidationError):
        store.request_approval(open_h["id"], "agent-a", "   ")


# ---------------------------------------------------------------------------
# complete
# ---------------------------------------------------------------------------


def test_complete_handoff_success(store: HandoffStore):
    h = post(store)
    store.claim_handoff(h["id"], "agent-a")
    done = store.complete_handoff(h["id"], "agent-a", "Published at https://example.com/post")
    assert done["status"] == "done"
    assert done["result_summary"] == "Published at https://example.com/post"
    assert done["claimed_by"] == "agent-a"
    events = store.get_events(h["id"])
    assert [e["event"] for e in events] == ["created", "claimed", "completed"]
    assert events[-1]["from_status"] == "in_progress"
    assert events[-1]["to_status"] == "done"
    assert events[-1]["note"] == "Published at https://example.com/post"


def test_complete_requires_claimed_agent(store: HandoffStore):
    h = post(store)
    store.claim_handoff(h["id"], "agent-a")
    with pytest.raises(AuthorizationError) as excinfo:
        store.complete_handoff(h["id"], "agent-b", "nope")
    assert excinfo.value.details["claimed_by"] == "agent-a"
    assert store.get_handoff(h["id"])["status"] == "in_progress"
    # same agent with different case is fine
    assert store.complete_handoff(h["id"], "AGENT-A", "ok")["status"] == "done"


def test_complete_requires_in_progress(store: HandoffStore):
    h = post(store)
    with pytest.raises(InvalidTransition) as excinfo:
        store.complete_handoff(h["id"], "agent-a", "no claim")
    assert excinfo.value.details["current_status"] == "open"

    gated = store.post_handoff(title="g", requires_approval=True, decision_prompt="ok?")
    with pytest.raises(InvalidTransition):
        store.complete_handoff(gated["id"], "agent-a", "x")


def test_complete_twice_is_invalid(store: HandoffStore):
    h = post(store)
    store.claim_handoff(h["id"], "agent-a")
    store.complete_handoff(h["id"], "agent-a", "done")
    with pytest.raises(InvalidTransition):
        store.complete_handoff(h["id"], "agent-a", "again")


# ---------------------------------------------------------------------------
# list / filtering / ordering
# ---------------------------------------------------------------------------


def test_list_ordering_and_filters(store: HandoffStore):
    low = post(store, title="low", priority="low")
    normal = post(store, title="normal")
    high = post(store, title="high", priority="high")
    claimed = post(store, title="in progress")
    store.claim_handoff(claimed["id"], "agent-x")
    gated = store.post_handoff(title="gated", requires_approval=True, decision_prompt="ok?")
    done = post(store, title="done")
    store.claim_handoff(done["id"], "agent-y")
    store.complete_handoff(done["id"], "agent-y", "finished")

    all_items = store.list_handoffs()
    assert [h["id"] for h in all_items] == [
        high["id"],
        normal["id"],
        low["id"],
        claimed["id"],
        gated["id"],
        done["id"],
    ]

    assert [h["id"] for h in store.list_handoffs(status="open")] == [
        high["id"],
        normal["id"],
        low["id"],
    ]
    assert {h["id"] for h in store.list_handoffs(status=["open", "needs_approval"])} == {
        high["id"],
        normal["id"],
        low["id"],
        gated["id"],
    }
    assert {h["id"] for h in store.list_handoffs(status="active")} == {
        high["id"],
        normal["id"],
        low["id"],
        claimed["id"],
        gated["id"],
    }
    assert len(store.list_handoffs(status="all")) == 6
    assert len(store.list_handoffs(status="open,needs_approval")) == 4
    assert [h["id"] for h in store.list_handoffs(status="done")] == [done["id"]]
    assert [h["id"] for h in store.list_handoffs(priority="high")] == [high["id"]]
    assert [h["id"] for h in store.list_handoffs(limit=2)] == [high["id"], normal["id"]]
    assert [h["id"] for h in store.list_handoffs(agent="agent-x")] == [claimed["id"]]
    assert {h["id"] for h in store.list_handoffs(agent="MUSE")} == {
        low["id"],
        normal["id"],
        high["id"],
        claimed["id"],
        done["id"],
    }
    assert [h["id"] for h in store.list_handoffs(agent="agent-y")] == [done["id"]]
    assert store.list_handoffs(status="canceled") == []


def test_list_filter_validation(store: HandoffStore):
    post(store)
    with pytest.raises(ValidationError):
        store.list_handoffs(status="bogus")
    with pytest.raises(ValidationError):
        store.list_handoffs(priority="urgent")
    with pytest.raises(ValidationError):
        store.list_handoffs(limit=0)
    with pytest.raises(ValidationError):
        store.list_handoffs(limit="ten")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        store.list_handoffs(agent="  ")
    with pytest.raises(ValidationError):
        store.list_handoffs(status=123)  # type: ignore[arg-type]


def test_list_limit_capped_at_500(store: HandoffStore):
    post(store)
    assert len(store.list_handoffs(limit=100000)) == 1


def test_list_across_boards_with_star(store: HandoffStore):
    a = post(store, title="a")
    b = post(store, title="b", board_id="other")
    assert {h["id"] for h in store.list_handoffs("*")} == {a["id"], b["id"]}
    assert {h["id"] for h in store.list_handoffs(None)} == {a["id"], b["id"]}


# ---------------------------------------------------------------------------
# events / audit log
# ---------------------------------------------------------------------------


def test_full_lifecycle_event_log(store: HandoffStore):
    h = post(store, title="lifecycle")
    store.claim_handoff(h["id"], "agent-a")
    store.request_approval(h["id"], "agent-a", "Proceed with payment?")
    store.approve_handoff(h["id"], "approved", decided_by="owner", note="yes")
    store.complete_handoff(h["id"], "agent-a", "paid")

    events = store.get_events(h["id"])
    assert [(e["event"], e["from_status"], e["to_status"], e["agent"]) for e in events] == [
        ("created", None, "open", "muse"),
        ("claimed", "open", "in_progress", "agent-a"),
        ("approval_requested", "in_progress", "needs_approval", "agent-a"),
        ("approved", "needs_approval", "in_progress", "owner"),
        ("completed", "in_progress", "done", "agent-a"),
    ]
    assert all(e["handoff_id"] == h["id"] for e in events)
    assert all(e["board_id"] == "default" for e in events)
    assert [e["id"] for e in events] == sorted(e["id"] for e in events)
    assert events[2]["note"] == "Proceed with payment?"
    assert store.get_events(h["id"]) == events


def test_get_handoff_include_events(store: HandoffStore):
    h = post(store)
    detail = store.get_handoff(h["id"], include_events=True)
    assert [e["event"] for e in detail["events"]] == ["created"]


# ---------------------------------------------------------------------------
# brief
# ---------------------------------------------------------------------------


def test_board_brief_contents(store: HandoffStore):
    gated = store.post_handoff(
        title="Needs a human",
        requires_approval=True,
        decision_prompt="Ship it?",
        priority="high",
    )
    stay_gated = store.post_handoff(
        title="Second question", requires_approval=True, decision_prompt="Buy it?"
    )
    open_h = post(store, title="Claim me", priority="high")
    normal = post(store, title="Normal work")
    busy = post(store, title="Busy")
    store.claim_handoff(busy["id"], "agent-a")
    for i in range(7):
        d = post(store, title=f"done-{i}")
        store.claim_handoff(d["id"], "agent-b")
        store.complete_handoff(d["id"], "agent-b", f"result {i}")

    brief = store.board_brief()
    assert brief["board_id"] == "default"
    assert brief["generated_at"].endswith("Z")
    assert brief["counts"] == {
        "open": 2,
        "in_progress": 1,
        "needs_approval": 2,
        "done": 7,
        "canceled": 0,
        "total": 12,
    }
    assert {h["id"] for h in brief["pending_approvals"]} == {gated["id"], stay_gated["id"]}
    assert brief["pending_approvals"][0]["decision_prompt"] == "Ship it?"  # high priority first
    assert [h["id"] for h in brief["open"]] == [open_h["id"], normal["id"]]  # high priority first
    assert [h["id"] for h in brief["in_progress"]] == [busy["id"]]
    assert len(brief["recently_completed"]) == 5
    # newest completion first
    assert brief["recently_completed"][0]["title"] == "done-6"
    assert brief["recently_completed"][-1]["title"] == "done-2"

    agents = {a["agent"]: a for a in brief["agents"]}
    assert agents["agent-b"]["done"] == 7
    assert agents["agent-a"]["in_progress"] == 1
    assert agents["muse"]["total"] == 10
    assert "agent" not in {a["agent"] for a in brief["agents"] if a["agent"] == "*"}

    text = brief["text"]
    assert "Pending approvals (2):" in text
    assert "Ship it?" in text
    assert "Open - ready to claim (2):" in text
    assert "In progress (1):" in text
    assert "Recently completed (5):" in text


def test_board_brief_empty(store: HandoffStore):
    brief = store.board_brief()
    assert brief["counts"]["total"] == 0
    assert brief["pending_approvals"] == []
    assert brief["open"] == []
    assert brief["in_progress"] == []
    assert brief["recently_completed"] == []
    assert brief["agents"] == []
    assert "empty" in brief["text"].lower()


# ---------------------------------------------------------------------------
# persistence, WAL, injection safety, in-memory
# ---------------------------------------------------------------------------


def test_persistence_across_instances(db_path):
    s1 = HandoffStore(db_path)
    h = s1.post_handoff(title="persist me", from_agent="muse")
    s1.close()

    s2 = HandoffStore(db_path)
    try:
        assert s2.get_handoff(h["id"])["title"] == "persist me"
        claimed = s2.claim_handoff(h["id"], "agent-a")
        assert claimed["status"] == "in_progress"
    finally:
        s2.close()

    s3 = HandoffStore(db_path)
    try:
        assert s3.get_handoff(h["id"])["claimed_by"] == "agent-a"
        assert [e["event"] for e in s3.get_events(h["id"])] == ["created", "claimed"]
    finally:
        s3.close()


def test_wal_mode_is_enabled(db_path):
    store = HandoffStore(db_path)
    store.post_handoff(title="wal")
    conn = sqlite3.connect(db_path)
    try:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    finally:
        conn.close()
    assert mode.lower() == "wal"
    store.close()


def test_sql_injection_payload_is_stored_as_data(store: HandoffStore):
    evil_title = "x'); DROP TABLE handoffs; --"
    evil_board = "default'; DELETE FROM handoffs; --"
    h = store.post_handoff(title=evil_title, summary="'; SELECT * FROM sqlite_master; --")
    assert store.get_handoff(h["id"])["title"] == evil_title
    with pytest.raises(ValidationError):
        store.post_handoff(title="bad board", board_id=evil_board)
    assert len(store.list_handoffs()) == 1
    assert store.list_handoffs(agent="'; DROP TABLE handoffs; --") == []


def test_in_memory_store_works(tmp_path):
    m = HandoffStore(":memory:")
    try:
        h = m.post_handoff(title="mem")
        assert m.claim_handoff(h["id"], "a")["status"] == "in_progress"
        assert m.complete_handoff(h["id"], "a", "ok")["status"] == "done"
        assert len(m.list_handoffs()) == 1
        assert len(m.get_events(h["id"])) == 3
    finally:
        m.close()


def test_store_creates_parent_directories(tmp_path):
    nested = tmp_path / "a" / "b" / "board.db"
    s = HandoffStore(nested)
    try:
        h = s.post_handoff(title="nested")
        assert s.get_handoff(h["id"])["title"] == "nested"
    finally:
        s.close()
    assert nested.exists()


def test_status_constants():
    assert set(STATUSES) == {"open", "in_progress", "needs_approval", "done", "canceled"}
