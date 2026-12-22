"""Store-level tests for v0.2.0 workflow operations.

Covers edit (update_handoff), cancel (cancel_handoff), reopen (reopen_handoff),
text search on the queue, board_brief recent_limit validation, the additive
schema migration for v0.1.0 databases, and the package version.
"""

from __future__ import annotations

import sqlite3
import tomllib
from pathlib import Path

import pytest

from agent_handoff_board import __version__
from agent_handoff_board.errors import (
    AuthorizationError,
    ClaimConflict,
    HandoffNotFound,
    InvalidTransition,
    ValidationError,
)
from agent_handoff_board.store import HandoffStore

REPO_ROOT = Path(__file__).resolve().parents[1]


def post(store: HandoffStore, **overrides):
    kwargs = {"title": "Default task", "from_agent": "muse"}
    kwargs.update(overrides)
    return store.post_handoff(**kwargs)


def done_handoff(store: HandoffStore, *, agent: str = "agent-a", summary: str = "finished", **overrides):
    h = post(store, **overrides)
    store.claim_handoff(h["id"], agent)
    return store.complete_handoff(h["id"], agent, summary)


# ---------------------------------------------------------------------------
# update_handoff
# ---------------------------------------------------------------------------


def test_update_title_and_priority_records_event(store: HandoffStore):
    h = post(store, title="Old title", priority="low")
    updated = store.update_handoff(h["id"], agent="muse", title="New title", priority="high")
    assert updated["id"] == h["id"]
    assert updated["title"] == "New title"
    assert updated["priority"] == "high"
    assert updated["status"] == "open"
    assert updated["updated_at"] >= h["updated_at"]

    events = store.get_events(h["id"])
    assert [e["event"] for e in events] == ["created", "updated"]
    assert events[1]["from_status"] == "open"
    assert events[1]["to_status"] == "open"
    assert events[1]["agent"] == "muse"
    assert events[1]["note"] == "updated: priority, title"
    assert events[1]["data"] == {"fields": ["priority", "title"]}


def test_update_all_editable_fields(store: HandoffStore):
    h = post(store, title="T", summary="S")
    updated = store.update_handoff(
        h["id"],
        summary="New summary",
        to_agent="pickle",
        payload={"url": "https://example.com", "n": 2},
        decision_prompt="Should I?",
    )
    assert updated["title"] == "T"
    assert updated["summary"] == "New summary"
    assert updated["to_agent"] == "pickle"
    assert updated["payload"] == {"url": "https://example.com", "n": 2}
    assert updated["decision_prompt"] == "Should I?"
    assert updated["priority"] == "normal"
    assert updated["status"] == "open"
    got = store.get_handoff(h["id"])
    assert got == updated


def test_update_requires_at_least_one_field(store: HandoffStore):
    h = post(store)
    with pytest.raises(ValidationError, match="no fields to update"):
        store.update_handoff(h["id"], agent="muse")
    assert [e["event"] for e in store.get_events(h["id"])] == ["created"]


def test_update_with_same_values_is_a_noop(store: HandoffStore):
    h = post(store, title="Same", summary="Body", priority="high")
    same = store.update_handoff(h["id"], title="Same", summary="Body", priority="high", payload={})
    assert same == h
    assert [e["event"] for e in store.get_events(h["id"])] == ["created"]
    assert store.get_handoff(h["id"])["updated_at"] == h["updated_at"]


def test_update_clears_summary_to_agent_and_payload(store: HandoffStore):
    h = post(store, summary="Body", to_agent="pickle", payload={"a": 1})
    cleared = store.update_handoff(h["id"], summary="", to_agent="", payload={})
    assert cleared["summary"] == ""
    assert cleared["to_agent"] == ""
    assert cleared["payload"] == {}
    # cleared addressee means anyone can claim
    assert store.claim_handoff(h["id"], "any-agent")["status"] == "in_progress"


def test_update_to_agent_restricts_claim(store: HandoffStore):
    h = post(store)
    store.update_handoff(h["id"], to_agent="pickle")
    with pytest.raises(ClaimConflict) as excinfo:
        store.claim_handoff(h["id"], "muse")
    assert excinfo.value.details["reason"] == "assigned_to_other"
    assert store.claim_handoff(h["id"], "pickle")["status"] == "in_progress"


def test_update_priority_changes_queue_order(store: HandoffStore):
    a = post(store, title="a", priority="low")
    b = post(store, title="b", priority="low")
    store.update_handoff(b["id"], priority="high")
    assert [h["id"] for h in store.list_handoffs(status="open")] == [b["id"], a["id"]]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"title": ""},
        {"title": "   "},
        {"title": "x" * 201},
        {"summary": "x" * 8001},
        {"priority": "urgent"},
        {"priority": 2},
        {"payload": ["not", "a", "dict"]},
        {"payload": {"bad": object()}},
        {"decision_prompt": "x" * 2001},
        {"agent": 42},
    ],
)
def test_update_validation_errors(store: HandoffStore, kwargs):
    h = post(store)
    with pytest.raises(ValidationError):
        store.update_handoff(h["id"], **kwargs)
    assert store.get_handoff(h["id"])["title"] == "Default task"
    assert [e["event"] for e in store.get_events(h["id"])] == ["created"]


def test_update_closed_handoffs_are_rejected(store: HandoffStore):
    done = done_handoff(store)
    with pytest.raises(InvalidTransition) as excinfo:
        store.update_handoff(done["id"], title="nope")
    assert excinfo.value.details["current_status"] == "done"

    canceled = post(store)
    store.cancel_handoff(canceled["id"])
    with pytest.raises(InvalidTransition) as excinfo2:
        store.update_handoff(canceled["id"], title="nope")
    assert excinfo2.value.details["current_status"] == "canceled"
    assert store.get_handoff(canceled["id"])["title"] == "Default task"


def test_update_in_progress_requires_the_claimer(store: HandoffStore):
    h = post(store)
    store.claim_handoff(h["id"], "pickle")

    with pytest.raises(AuthorizationError) as missing:
        store.update_handoff(h["id"], summary="no agent")
    assert missing.value.details["claimed_by"] == "pickle"

    with pytest.raises(AuthorizationError) as wrong:
        store.update_handoff(h["id"], agent="muse", summary="wrong agent")
    assert wrong.value.details["claimed_by"] == "pickle"

    ok = store.update_handoff(h["id"], agent="PICKLE", summary="by the claimer")
    assert ok["summary"] == "by the claimer"
    assert ok["status"] == "in_progress"
    assert [e["event"] for e in store.get_events(h["id"])] == ["created", "claimed", "updated"]


def test_update_needs_approval_question(store: HandoffStore):
    h = store.post_handoff(title="gated", requires_approval=True, decision_prompt="Old question?")
    updated = store.update_handoff(h["id"], decision_prompt="New question?")
    assert updated["status"] == "needs_approval"
    assert updated["decision_prompt"] == "New question?"
    with pytest.raises(ValidationError, match="decision_prompt"):
        store.update_handoff(h["id"], decision_prompt="   ")
    assert store.get_handoff(h["id"])["decision_prompt"] == "New question?"


def test_update_clears_decision_prompt_when_not_gated(store: HandoffStore):
    h = post(store, decision_prompt="Not gated question?")
    assert h["decision_prompt"] == "Not gated question?"
    updated = store.update_handoff(h["id"], decision_prompt="")
    assert updated["decision_prompt"] is None
    assert updated["status"] == "open"


def test_update_by_short_prefix_and_events_keep_board(store: HandoffStore):
    h = post(store, board_id="work")
    updated = store.update_handoff(h["id"][:5], title="Prefixed")
    assert updated["id"] == h["id"]
    events = store.get_events(h["id"])
    assert events[-1]["event"] == "updated"
    assert events[-1]["board_id"] == "work"
    assert events[-1]["agent"] is None


def test_update_unknown_id_is_not_found(store: HandoffStore):
    with pytest.raises(HandoffNotFound):
        store.update_handoff("deadbeefcafe", title="x")
    with pytest.raises(ValidationError):
        store.update_handoff("   ", title="x")


# ---------------------------------------------------------------------------
# cancel_handoff
# ---------------------------------------------------------------------------


def test_cancel_open_handoff(store: HandoffStore):
    h = post(store)
    canceled = store.cancel_handoff(h["id"], "muse", note="duplicate")
    assert canceled["status"] == "canceled"
    assert canceled["cancel_reason"] == "duplicate"
    assert canceled["claimed_by"] is None
    assert canceled["updated_at"] >= h["updated_at"]

    events = store.get_events(h["id"])
    assert [e["event"] for e in events] == ["created", "canceled"]
    assert events[1]["from_status"] == "open"
    assert events[1]["to_status"] == "canceled"
    assert events[1]["agent"] == "muse"
    assert events[1]["note"] == "duplicate"


def test_cancel_without_agent_or_note(store: HandoffStore):
    h = post(store)
    canceled = store.cancel_handoff(h["id"])
    assert canceled["status"] == "canceled"
    assert canceled["cancel_reason"] is None
    event = store.get_events(h["id"])[-1]
    assert event["event"] == "canceled"
    assert event["agent"] is None
    assert event["note"] is None


def test_cancel_needs_approval_handoff(store: HandoffStore):
    h = store.post_handoff(title="gated", requires_approval=True, decision_prompt="ok?")
    canceled = store.cancel_handoff(h["id"], "owner", note="withdrawn")
    assert canceled["status"] == "canceled"
    assert canceled["cancel_reason"] == "withdrawn"
    assert canceled["decision_prompt"] == "ok?"
    with pytest.raises(ClaimConflict) as excinfo:
        store.claim_handoff(h["id"], "pickle")
    assert excinfo.value.details["reason"] == "not_open"


def test_cancel_in_progress_only_by_claimer(store: HandoffStore):
    h = post(store)
    store.claim_handoff(h["id"], "pickle")

    with pytest.raises(AuthorizationError):
        store.cancel_handoff(h["id"])
    with pytest.raises(AuthorizationError) as excinfo:
        store.cancel_handoff(h["id"], "muse")
    assert excinfo.value.details["claimed_by"] == "pickle"
    assert store.get_handoff(h["id"])["status"] == "in_progress"

    canceled = store.cancel_handoff(h["id"], "PICKLE", note="abandoned")
    assert canceled["status"] == "canceled"
    assert canceled["claimed_by"] == "pickle"  # history kept
    assert canceled["cancel_reason"] == "abandoned"
    with pytest.raises(InvalidTransition):
        store.complete_handoff(h["id"], "pickle", "late")


def test_cancel_closed_handoffs_is_invalid(store: HandoffStore):
    done = done_handoff(store)
    with pytest.raises(InvalidTransition) as excinfo:
        store.cancel_handoff(done["id"], "agent-a")
    assert excinfo.value.details["current_status"] == "done"

    h = post(store)
    store.cancel_handoff(h["id"])
    with pytest.raises(InvalidTransition) as excinfo2:
        store.cancel_handoff(h["id"])
    assert excinfo2.value.details["current_status"] == "canceled"
    assert [e["event"] for e in store.get_events(h["id"])] == ["created", "canceled"]


def test_cancel_validation_and_prefix(store: HandoffStore):
    h = post(store)
    with pytest.raises(ValidationError):
        store.cancel_handoff(h["id"], note="x" * 2001)
    with pytest.raises(ValidationError):
        store.cancel_handoff(h["id"], 123)  # type: ignore[arg-type]
    canceled = store.cancel_handoff(h["id"][:4], "muse")
    assert canceled["id"] == h["id"]
    assert canceled["status"] == "canceled"
    with pytest.raises(HandoffNotFound):
        store.cancel_handoff("deadbeefcafe")


def test_canceled_handoff_leave_actionable_and_brief(store: HandoffStore):
    a = post(store, title="keep")
    b = post(store, title="drop")
    store.cancel_handoff(b["id"], note="no longer needed")
    assert [h["id"] for h in store.list_handoffs(status="open")] == [a["id"]]
    assert [h["id"] for h in store.list_handoffs(status="active")] == [a["id"]]
    brief = store.board_brief()
    assert brief["counts"]["canceled"] == 1
    assert brief["counts"]["open"] == 1
    assert "1 canceled" in brief["text"]


# ---------------------------------------------------------------------------
# reopen_handoff
# ---------------------------------------------------------------------------


def test_reopen_done_handoff_clears_claim_and_result(store: HandoffStore):
    done = done_handoff(store, agent="pickle", summary="first pass")
    reopened = store.reopen_handoff(done["id"], "owner", note="do it again")
    assert reopened["status"] == "open"
    assert reopened["claimed_by"] is None
    assert reopened["claimed_at"] is None
    assert reopened["result_summary"] is None
    assert reopened["cancel_reason"] is None
    assert reopened["updated_at"] >= done["updated_at"]

    events = store.get_events(done["id"])
    assert [e["event"] for e in events] == ["created", "claimed", "completed", "reopened"]
    assert events[-1]["from_status"] == "done"
    assert events[-1]["to_status"] == "open"
    assert events[-1]["agent"] == "owner"
    assert events[-1]["note"] == "do it again"
    assert events[-1]["data"] == {"to_status": "open"}


def test_reopened_handoff_can_be_claimed_and_completed_again(store: HandoffStore):
    done = done_handoff(store, agent="agent-a", summary="v1")
    store.reopen_handoff(done["id"])
    claimed = store.claim_handoff(done["id"], "agent-b")
    assert claimed["status"] == "in_progress"
    assert claimed["claimed_by"] == "agent-b"
    finished = store.complete_handoff(done["id"], "agent-b", "v2")
    assert finished["status"] == "done"
    assert finished["result_summary"] == "v2"
    assert [e["event"] for e in store.get_events(done["id"])] == [
        "created",
        "claimed",
        "completed",
        "reopened",
        "claimed",
        "completed",
    ]


def test_reopen_canceled_handoff_clears_cancel_reason(store: HandoffStore):
    h = post(store)
    store.cancel_handoff(h["id"], "muse", note="mistake")
    reopened = store.reopen_handoff(h["id"])
    assert reopened["status"] == "open"
    assert reopened["cancel_reason"] is None
    assert store.claim_handoff(h["id"], "pickle")["status"] == "in_progress"


def test_reopen_rejected_gated_handoff_returns_to_needs_approval(store: HandoffStore):
    h = store.post_handoff(
        title="Spend money", requires_approval=True, decision_prompt="Pay 30 USD?"
    )
    store.approve_handoff(h["id"], "rejected", decided_by="owner", note="no")
    assert store.get_handoff(h["id"])["status"] == "canceled"

    reopened = store.reopen_handoff(h["id"], "owner", note="ask again")
    assert reopened["status"] == "needs_approval"
    assert reopened["decision_prompt"] == "Pay 30 USD?"
    assert reopened["decision_result"] is None
    assert reopened["decided_by"] is None
    assert reopened["requires_approval"] is True

    # the gate is back: nobody can claim until a human approves again
    with pytest.raises(ClaimConflict) as excinfo:
        store.claim_handoff(h["id"], "pickle")
    assert excinfo.value.details["reason"] == "approval_required"

    approved = store.approve_handoff(h["id"], "approved", decided_by="owner", note="ok this time")
    assert approved["status"] == "open"
    assert approved["decision_result"]["decision"] == "approved"
    assert [e["event"] for e in store.get_events(h["id"])] == [
        "created",
        "rejected",
        "reopened",
        "approved",
    ]


def test_reopen_manually_canceled_gated_handoff_returns_to_needs_approval(store: HandoffStore):
    h = store.post_handoff(title="gated", requires_approval=True, decision_prompt="Send?")
    store.cancel_handoff(h["id"], "owner", note="hold")
    reopened = store.reopen_handoff(h["id"])
    assert reopened["status"] == "needs_approval"
    assert reopened["cancel_reason"] is None
    assert reopened["decision_prompt"] == "Send?"


def test_reopen_approved_then_done_gated_handoff_returns_to_open(store: HandoffStore):
    h = store.post_handoff(title="gated", requires_approval=True, decision_prompt="Send?")
    store.approve_handoff(h["id"], "approved", decided_by="owner")
    store.claim_handoff(h["id"], "pickle")
    store.complete_handoff(h["id"], "pickle", "sent")
    reopened = store.reopen_handoff(h["id"])
    assert reopened["status"] == "open"
    assert reopened["decision_result"]["decision"] == "approved"
    assert reopened["claimed_by"] is None


def test_reopen_requires_closed_status(store: HandoffStore):
    open_h = post(store)
    with pytest.raises(InvalidTransition) as excinfo:
        store.reopen_handoff(open_h["id"])
    assert excinfo.value.details["current_status"] == "open"

    claimed = post(store)
    store.claim_handoff(claimed["id"], "pickle")
    with pytest.raises(InvalidTransition) as excinfo2:
        store.reopen_handoff(claimed["id"])
    assert excinfo2.value.details["current_status"] == "in_progress"

    gated = store.post_handoff(title="g", requires_approval=True, decision_prompt="?")
    with pytest.raises(InvalidTransition) as excinfo3:
        store.reopen_handoff(gated["id"])
    assert excinfo3.value.details["current_status"] == "needs_approval"


def test_reopen_validation_and_prefix(store: HandoffStore):
    done = done_handoff(store)
    with pytest.raises(ValidationError):
        store.reopen_handoff(done["id"], note="x" * 2001)
    with pytest.raises(ValidationError):
        store.reopen_handoff(done["id"], 99)  # type: ignore[arg-type]
    reopened = store.reopen_handoff(done["id"][:5], "owner")
    assert reopened["id"] == done["id"]
    assert reopened["status"] == "open"
    with pytest.raises(HandoffNotFound):
        store.reopen_handoff("deadbeefcafe")


# ---------------------------------------------------------------------------
# search
# ---------------------------------------------------------------------------


def test_search_matches_title_and_summary_case_insensitive(store: HandoffStore):
    a = post(store, title="Publish Release Notes", summary="v0.2 highlights")
    b = post(store, title="Renew hosting", summary="invoice for the domain")
    c = post(store, title="릴리스 노트 발행", summary="v0.2 하이라이트 정리")

    assert [h["id"] for h in store.list_handoffs(search="release")] == [a["id"]]
    assert [h["id"] for h in store.list_handoffs(search="HIGHLIGHTS")] == [a["id"]]
    assert [h["id"] for h in store.list_handoffs(search="domain")] == [b["id"]]
    assert [h["id"] for h in store.list_handoffs(search="릴리스")] == [c["id"]]
    assert [h["id"] for h in store.list_handoffs(search="하이라이트")] == [c["id"]]
    assert store.list_handoffs(search="no-such-text") == []


def test_search_blank_is_no_filter(store: HandoffStore):
    a = post(store)
    b = post(store, title="second")
    assert {h["id"] for h in store.list_handoffs(search="")} == {a["id"], b["id"]}
    assert {h["id"] for h in store.list_handoffs(search="   ")} == {a["id"], b["id"]}


def test_search_treats_like_wildcards_literally(store: HandoffStore):
    percent = post(store, title="100% done")
    plain = post(store, title="100 done")
    underscore = post(store, title="a_b task")
    other = post(store, title="axb task")
    backslash = post(store, title="back\\slash task")

    assert [h["id"] for h in store.list_handoffs(search="100%")] == [percent["id"]]
    assert [h["id"] for h in store.list_handoffs(search="a_b")] == [underscore["id"]]
    assert [h["id"] for h in store.list_handoffs(search="\\")] == [backslash["id"]]
    assert plain["id"] and other["id"]


def test_search_combines_with_other_filters(store: HandoffStore):
    a = post(store, title="alpha report", board_id="work", priority="high")
    b = post(store, title="alpha draft", board_id="work")
    c = post(store, title="alpha report", board_id="default")
    store.claim_handoff(b["id"], "pickle")

    assert [h["id"] for h in store.list_handoffs("work", search="alpha", priority="high")] == [a["id"]]
    assert {h["id"] for h in store.list_handoffs("work", search="alpha")} == {a["id"], b["id"]}
    assert [h["id"] for h in store.list_handoffs("work", search="alpha", status="open")] == [a["id"]]
    assert [h["id"] for h in store.list_handoffs("*", search="alpha", limit=2)] == [a["id"], c["id"]]
    assert [h["id"] for h in store.list_handoffs("work", search="draft", agent="pickle")] == [b["id"]]


def test_search_validation(store: HandoffStore):
    post(store)
    with pytest.raises(ValidationError):
        store.list_handoffs(search=123)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        store.list_handoffs(search="x" * 201)


def test_search_does_not_match_payload_or_agents(store: HandoffStore):
    post(store, title="plain", from_agent="muse", payload={"secret": "needle"})
    assert store.list_handoffs(search="needle") == []
    assert store.list_handoffs(search="muse") == []


# ---------------------------------------------------------------------------
# board_brief recent_limit
# ---------------------------------------------------------------------------


def test_brief_recent_limit_values(store: HandoffStore):
    for i in range(4):
        done_handoff(store, title=f"done-{i}", summary=f"s{i}")
    assert len(store.board_brief(recent_limit=2)["recently_completed"]) == 2
    assert store.board_brief(recent_limit=2)["recently_completed"][0]["title"] == "done-3"
    assert store.board_brief(recent_limit=0)["recently_completed"] == []
    assert len(store.board_brief(recent_limit=100)["recently_completed"]) == 4
    assert len(store.board_brief()["recently_completed"]) == 4


@pytest.mark.parametrize("value", [-1, 101, "5", 1.5, True])
def test_brief_recent_limit_validation(store: HandoffStore, value):
    with pytest.raises(ValidationError):
        store.board_brief(recent_limit=value)  # type: ignore[arg-type]


def test_brief_recently_completed_orders_same_millisecond_by_completion(store: HandoffStore):
    # Completions can land in the same millisecond; the completion event id
    # must decide which one is newer, not the random handoff id.
    for i in range(6):
        done_handoff(store, title=f"same-ms-{i}", summary="x")
    recent = store.board_brief(recent_limit=6)["recently_completed"]
    assert [h["title"] for h in recent] == [f"same-ms-{i}" for i in range(5, -1, -1)]


# ---------------------------------------------------------------------------
# migration from v0.1.0 databases
# ---------------------------------------------------------------------------

_V010_HANDOFFS = """
CREATE TABLE handoffs (
    id                TEXT PRIMARY KEY,
    board_id          TEXT NOT NULL DEFAULT 'default',
    title             TEXT NOT NULL,
    summary           TEXT NOT NULL DEFAULT '',
    from_agent        TEXT NOT NULL DEFAULT '',
    to_agent          TEXT NOT NULL DEFAULT '',
    status            TEXT NOT NULL DEFAULT 'open'
                      CHECK (status IN ('open','in_progress','needs_approval','done','canceled')),
    priority          TEXT NOT NULL DEFAULT 'normal'
                      CHECK (priority IN ('low','normal','high')),
    payload           TEXT NOT NULL DEFAULT '{}',
    decision_prompt   TEXT,
    decision_result   TEXT,
    result_summary    TEXT,
    claimed_by        TEXT,
    claimed_at        TEXT,
    requires_approval INTEGER NOT NULL DEFAULT 0,
    decided_by        TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
)
"""

_V010_EVENTS = """
CREATE TABLE handoff_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    handoff_id  TEXT NOT NULL,
    board_id    TEXT NOT NULL,
    event       TEXT NOT NULL,
    from_status TEXT,
    to_status   TEXT,
    agent       TEXT,
    note        TEXT,
    data        TEXT,
    created_at  TEXT NOT NULL,
    FOREIGN KEY (handoff_id) REFERENCES handoffs(id) ON DELETE CASCADE
)
"""


def _make_v010_db(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "CREATE TABLE boards (board_id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL)"
        )
        conn.execute(_V010_HANDOFFS)
        conn.execute(_V010_EVENTS)
        ts = "2026-12-18T06:32:15.000Z"
        conn.execute("INSERT INTO boards (board_id, title, created_at) VALUES ('default', '', ?)", (ts,))
        conn.execute(
            "INSERT INTO handoffs (id, board_id, title, summary, status, priority, payload, "
            "created_at, updated_at) VALUES ('legacy000001', 'default', 'legacy task', 'old row', "
            "'open', 'normal', '{}', ?, ?)",
            (ts, ts),
        )
        conn.execute(
            "INSERT INTO handoff_events (handoff_id, board_id, event, from_status, to_status, "
            "created_at) VALUES ('legacy000001', 'default', 'created', NULL, 'open', ?)",
            (ts,),
        )
        conn.commit()
    finally:
        conn.close()


def test_v010_database_is_migrated_in_place(db_path: Path):
    _make_v010_db(db_path)
    conn = sqlite3.connect(db_path)
    before = {row[1] for row in conn.execute("PRAGMA table_info(handoffs)")}
    conn.close()
    assert "cancel_reason" not in before

    store = HandoffStore(db_path)
    try:
        legacy = store.get_handoff("legacy000001")
        assert legacy["title"] == "legacy task"
        assert legacy["cancel_reason"] is None
        assert legacy["status"] == "open"

        canceled = store.cancel_handoff("legacy000001", "muse", note="cleanup")
        assert canceled["status"] == "canceled"
        assert canceled["cancel_reason"] == "cleanup"
        assert [e["event"] for e in store.get_events("legacy000001")] == ["created", "canceled"]
        assert store.list_handoffs(search="legacy")[0]["id"] == "legacy000001"
    finally:
        store.close()

    conn = sqlite3.connect(db_path)
    try:
        after = {row[1] for row in conn.execute("PRAGMA table_info(handoffs)")}
    finally:
        conn.close()
    assert "cancel_reason" in after

    # Opening the same database again is a no-op, not an error.
    again = HandoffStore(db_path)
    try:
        assert again.get_handoff("legacy000001")["cancel_reason"] == "cleanup"
    finally:
        again.close()


# ---------------------------------------------------------------------------
# version
# ---------------------------------------------------------------------------


def test_package_version_matches_pyproject():
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert data["project"]["name"] == "agent-handoff-board"
    assert data["project"]["version"] == __version__
    assert __version__ == "0.2.0"
