"""CLI tests: every subcommand via cli.main(), plus a subprocess smoke test."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys

import pytest

from agent_handoff_board import __version__
from agent_handoff_board.cli import build_parser, main as cli_main
from agent_handoff_board.store import HandoffStore

from conftest import REPO_ROOT, SRC

ID_RE = re.compile(r"Posted ([0-9a-f]{12})")


def run(capsys, *argv):
    code = cli_main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def post_and_get_id(capsys, db, *extra) -> str:
    code, out, err = run(capsys, "--db", str(db), "post", "--title", "Task", *extra)
    assert code == 0, err
    match = ID_RE.search(out)
    assert match, out
    return match.group(1)


# ---------------------------------------------------------------------------
# post / list / show
# ---------------------------------------------------------------------------


def test_post_list_show_text_and_json(tmp_path, capsys):
    db = tmp_path / "board.db"

    code, out, err = run(
        capsys,
        "--db",
        str(db),
        "post",
        "--title",
        "Publish episode",
        "--summary",
        "Upload and schedule",
        "--from-agent",
        "muse",
        "--to-agent",
        "pickle",
        "--priority",
        "high",
        "--payload",
        '{"slot": "19:00"}',
    )
    assert code == 0 and err == ""
    assert "Posted " in out and "[open]" in out
    assert "Publish episode" in out
    assert "priority: high" in out
    hid = ID_RE.search(out).group(1)

    code, out, err = run(capsys, "--db", str(db), "list")
    assert code == 0
    assert hid in out
    assert "open" in out and "high" in out and "pickle" in out and "Publish episode" in out

    code, out, err = run(capsys, "--db", str(db), "list", "--json")
    assert code == 0
    payload = json.loads(out)
    assert payload["board_id"] == "default"
    assert payload["count"] == 1
    assert payload["handoffs"][0]["id"] == hid
    assert payload["handoffs"][0]["payload"] == {"slot": "19:00"}

    code, out, err = run(capsys, "--db", str(db), "show", hid)
    assert code == 0
    assert f"id:        {hid}" in out
    assert "status:    open" in out
    assert "summary:   Upload and schedule" in out
    assert "question:" not in out
    assert "events:" in out and "created" in out

    code, out, err = run(capsys, "--db", str(db), "show", hid[:6], "--json")
    assert code == 0
    detail = json.loads(out)
    assert detail["id"] == hid
    assert [e["event"] for e in detail["events"]] == ["created"]

    # post --json prints the raw handoff object
    code, out, err = run(capsys, "--db", str(db), "post", "--title", "Second", "--json")
    assert code == 0
    second = json.loads(out)
    assert second["title"] == "Second"
    assert second["status"] == "open"


def test_list_empty_message(tmp_path, capsys):
    code, out, err = run(capsys, "--db", str(tmp_path / "board.db"), "list")
    assert code == 0
    assert "No handoffs." in out


# ---------------------------------------------------------------------------
# claim / complete
# ---------------------------------------------------------------------------


def test_cli_claim_and_complete_flow(tmp_path, capsys):
    db = tmp_path / "board.db"
    hid = post_and_get_id(capsys, db, "--from-agent", "muse")

    code, out, err = run(capsys, "--db", str(db), "claim", hid, "--agent", "pickle")
    assert code == 0, err
    assert f"Claimed {hid} as pickle" in out

    code, out, err = run(capsys, "--db", str(db), "show", hid, "--json")
    detail = json.loads(out)
    assert detail["status"] == "in_progress"
    assert detail["claimed_by"] == "pickle"
    assert [e["event"] for e in detail["events"]] == ["created", "claimed"]

    # second claim fails with a helpful message
    code, out, err = run(capsys, "--db", str(db), "claim", hid, "--agent", "muse")
    assert code == 1
    assert "claim_conflict" in err
    assert "already in progress" in err and "pickle" in err

    code, out, err = run(capsys, "--db", str(db), "complete", hid, "--agent", "pickle", "--summary", "All done")
    assert code == 0, err
    assert f"Completed {hid}" in out
    assert "All done" in out

    code, out, err = run(capsys, "--db", str(db), "show", hid, "--json")
    detail = json.loads(out)
    assert detail["status"] == "done"
    assert detail["result_summary"] == "All done"
    assert [e["event"] for e in detail["events"]] == ["created", "claimed", "completed"]

    # completing again fails
    code, out, err = run(capsys, "--db", str(db), "complete", hid, "--agent", "pickle")
    assert code == 1
    assert "invalid_transition" in err

    # wrong agent cannot complete
    hid2 = post_and_get_id(capsys, db)
    run(capsys, "--db", str(db), "claim", hid2, "--agent", "pickle")
    code, out, err = run(capsys, "--db", str(db), "complete", hid2, "--agent", "muse")
    assert code == 1
    assert "forbidden" in err


# ---------------------------------------------------------------------------
# approval gate
# ---------------------------------------------------------------------------


def test_cli_approval_flow(tmp_path, capsys):
    db = tmp_path / "board.db"

    code, out, err = run(
        capsys,
        "--db",
        str(db),
        "post",
        "--title",
        "Buy the domain",
        "--requires-approval",
        "--decision-prompt",
        "Buy example.com for 12 USD?",
        "--from-agent",
        "muse",
    )
    assert code == 0, err
    assert "[needs_approval" in out
    assert "Buy example.com for 12 USD?" in out
    hid = ID_RE.search(out).group(1)

    # claiming before approval is blocked
    code, out, err = run(capsys, "--db", str(db), "claim", hid, "--agent", "pickle")
    assert code == 1
    assert "claim_conflict" in err
    assert "approval" in err

    # brief surfaces it as a pending approval
    code, out, err = run(capsys, "--db", str(db), "brief")
    assert code == 0
    assert "Pending approvals (1):" in out
    assert "Buy example.com for 12 USD?" in out
    assert hid in out

    code, out, err = run(capsys, "--db", str(db), "brief", "--json")
    brief = json.loads(out)
    assert brief["counts"]["needs_approval"] == 1
    assert brief["pending_approvals"][0]["id"] == hid
    assert brief["pending_approvals"][0]["decision_prompt"] == "Buy example.com for 12 USD?"

    # list filter shows it too
    code, out, err = run(capsys, "--db", str(db), "list", "--status", "needs_approval")
    assert code == 0 and hid in out

    # approve
    code, out, err = run(
        capsys, "--db", str(db), "approve", hid, "--decision", "approved", "--by", "owner", "--note", "worth it"
    )
    assert code == 0, err
    assert f"Approved {hid}" in out and "open" in out

    code, out, err = run(capsys, "--db", str(db), "show", hid, "--json")
    detail = json.loads(out)
    assert detail["status"] == "open"
    assert detail["decision_result"]["decision"] == "approved"
    assert detail["decision_result"]["decided_by"] == "owner"
    assert detail["decision_result"]["note"] == "worth it"
    assert detail["decided_by"] == "owner"

    # now it can be claimed and completed
    assert run(capsys, "--db", str(db), "claim", hid, "--agent", "pickle")[0] == 0
    assert run(capsys, "--db", str(db), "complete", hid, "--agent", "pickle", "--summary", "bought")[0] == 0


def test_cli_rejection_flow(tmp_path, capsys):
    db = tmp_path / "board.db"
    code, out, err = run(
        capsys,
        "--db",
        str(db),
        "post",
        "--title",
        "Delete everything",
        "--requires-approval",
        "--decision-prompt",
        "Really delete?",
    )
    hid = ID_RE.search(out).group(1)

    code, out, err = run(capsys, "--db", str(db), "approve", hid, "--decision", "rejected", "--note", "no")
    assert code == 0, err
    assert f"Rejected {hid}" in out and "canceled" in out

    code, out, err = run(capsys, "--db", str(db), "claim", hid, "--agent", "pickle")
    assert code == 1 and "claim_conflict" in err

    # approving a non-gated handoff is an invalid transition
    open_id = post_and_get_id(capsys, db)
    code, out, err = run(capsys, "--db", str(db), "approve", open_id, "--decision", "approved")
    assert code == 1
    assert "invalid_transition" in err


def test_cli_request_approval(tmp_path, capsys):
    db = tmp_path / "board.db"
    hid = post_and_get_id(capsys, db)

    code, out, err = run(capsys, "--db", str(db), "claim", hid, "--agent", "pickle")
    assert code == 0

    code, out, err = run(
        capsys, "--db", str(db), "request-approval", hid, "--agent", "pickle", "--prompt", "Pay the invoice?"
    )
    assert code == 0, err
    assert "Approval requested" in out
    assert "Pay the invoice?" in out

    code, out, err = run(capsys, "--db", str(db), "show", hid, "--json")
    detail = json.loads(out)
    assert detail["status"] == "needs_approval"
    assert detail["claimed_by"] == "pickle"
    assert detail["decision_prompt"] == "Pay the invoice?"

    # wrong agent cannot request approval
    code, out, err = run(
        capsys, "--db", str(db), "request-approval", hid, "--agent", "muse", "--prompt", "x?"
    )
    assert code == 1
    assert "invalid_transition" in err or "forbidden" in err

    code, out, err = run(capsys, "--db", str(db), "approve", hid, "--decision", "approved")
    assert code == 0
    code, out, err = run(capsys, "--db", str(db), "show", hid, "--json")
    assert json.loads(out)["status"] == "in_progress"


# ---------------------------------------------------------------------------
# filters, boards, option placement, env vars
# ---------------------------------------------------------------------------


def test_cli_list_filters_and_boards(tmp_path, capsys):
    db = tmp_path / "board.db"
    a = post_and_get_id(capsys, db, "--title", "alpha")
    code, out, err = run(capsys, "--db", str(db), "post", "--title", "beta", "--board", "work", "--priority", "high")
    b = ID_RE.search(out).group(1)

    code, out, err = run(capsys, "--db", str(db), "list")
    assert a in out and b not in out

    code, out, err = run(capsys, "--db", str(db), "list", "--board", "work")
    assert b in out and a not in out

    code, out, err = run(capsys, "--db", str(db), "list", "--board", "*")
    assert a in out and b in out

    code, out, err = run(capsys, "--db", str(db), "list", "--agent", "nobody")
    assert "No handoffs." in out

    code, out, err = run(capsys, "--db", str(db), "list", "--status", "done")
    assert "No handoffs." in out

    code, out, err = run(capsys, "--db", str(db), "list", "--status", "open", "--priority", "high", "--board", "*", "--json")
    payload = json.loads(out)
    assert [h["id"] for h in payload["handoffs"]] == [b]

    code, out, err = run(capsys, "--db", str(db), "boards")
    assert code == 0
    assert "default:" in out and "work:" in out

    code, out, err = run(capsys, "--db", str(db), "boards", "--json")
    boards = {x["board_id"]: x for x in json.loads(out)["boards"]}
    assert boards["default"]["counts"]["total"] == 1
    assert boards["work"]["counts"]["total"] == 1

    code, out, err = run(capsys, "--db", str(db), "brief", "--board", "work", "--json")
    assert json.loads(out)["board_id"] == "work"


def test_cli_global_options_before_and_after_subcommand(tmp_path, capsys):
    db = tmp_path / "board.db"

    code, out, err = run(capsys, "--db", str(db), "post", "--title", "before")
    assert code == 0
    code, out, err = run(capsys, "post", "--db", str(db), "--title", "after")
    assert code == 0

    code, out, err = run(capsys, "--db", str(db), "--board", "work", "post", "--title", "b1")
    assert code == 0
    code, out, err = run(capsys, "--db", str(db), "post", "--board", "work", "--title", "b2")
    assert code == 0
    code, out, err = run(capsys, "--db", str(db), "post", "--board", "work", "--title", "b3")
    assert code == 0

    code, out, err = run(capsys, "--db", str(db), "list", "--json")
    assert json.loads(out)["count"] == 2

    code, out, err = run(capsys, "--db", str(db), "list", "--board", "work", "--json")
    assert json.loads(out)["count"] == 3


def test_cli_env_defaults(tmp_path, capsys, monkeypatch):
    db = tmp_path / "env-board.db"
    monkeypatch.setenv("AGENT_HANDOFF_DB", str(db))
    monkeypatch.setenv("AGENT_HANDOFF_BOARD", "envboard")

    code, out, err = run(capsys, "post", "--title", "from env")
    assert code == 0, err
    assert db.exists()

    code, out, err = run(capsys, "list", "--json")
    payload = json.loads(out)
    assert payload["board_id"] == "envboard"
    assert payload["count"] == 1
    assert payload["handoffs"][0]["title"] == "from env"

    with_db = HandoffStore(db)
    try:
        assert with_db.board_brief("envboard")["counts"]["open"] == 1
    finally:
        with_db.close()


# ---------------------------------------------------------------------------
# errors / usage
# ---------------------------------------------------------------------------


def test_cli_error_exit_codes_and_messages(tmp_path, capsys):
    db = tmp_path / "board.db"

    code, out, err = run(capsys, "--db", str(db), "claim", "deadbeefcafe", "--agent", "pickle")
    assert code == 1
    assert "error [not_found]" in err

    code, out, err = run(capsys, "--db", str(db), "complete", "deadbeefcafe", "--agent", "pickle")
    assert code == 1 and "not_found" in err

    code, out, err = run(capsys, "--db", str(db), "post", "--title", "x", "--payload", "not json")
    assert code == 1
    assert "validation_error" in err and "--payload" in err

    code, out, err = run(capsys, "--db", str(db), "post", "--title", "x", "--payload", "[1, 2]")
    assert code == 1
    assert "validation_error" in err

    code, out, err = run(capsys, "--db", str(db), "post", "--title", "x", "--requires-approval")
    assert code == 1
    assert "decision_prompt" in err

    code, out, err = run(capsys, "--db", str(db), "post", "--title", "")
    assert code == 1
    assert "validation_error" in err


def test_cli_argparse_usage_errors(tmp_path, capsys):
    db = tmp_path / "board.db"
    with pytest.raises(SystemExit) as excinfo:
        cli_main(["--db", str(db), "post", "--title", "x", "--priority", "urgent"])
    assert excinfo.value.code == 2

    with pytest.raises(SystemExit) as excinfo:
        cli_main(["--db", str(db), "approve", "abc123", "--decision", "maybe"])
    assert excinfo.value.code == 2

    # no subcommand -> help on stderr and exit code 2
    assert cli_main([]) == 2
    captured = capsys.readouterr()
    assert "usage: agent-handoff" in captured.err

    # --help exits 0
    with pytest.raises(SystemExit) as excinfo:
        cli_main(["--help"])
    assert excinfo.value.code == 0


def test_parser_exposes_all_subcommands():
    parser = build_parser()
    help_text = parser.format_help()
    for command in (
        "post",
        "list",
        "show",
        "claim",
        "request-approval",
        "approve",
        "complete",
        "update",
        "cancel",
        "reopen",
        "brief",
        "boards",
        "mcp",
        "serve",
    ):
        assert command in help_text


# ---------------------------------------------------------------------------
# v0.2.0: update / cancel / reopen / search / recent-limit
# ---------------------------------------------------------------------------


def test_cli_update_cancel_reopen_flow(tmp_path, capsys):
    db = tmp_path / "board.db"
    hid = post_and_get_id(capsys, db, "--from-agent", "muse", "--title", "Old title")

    code, out, err = run(
        capsys,
        "--db",
        str(db),
        "update",
        hid,
        "--agent",
        "muse",
        "--title",
        "New title",
        "--priority",
        "high",
        "--payload",
        '{"k": 1}',
    )
    assert code == 0, err
    assert f"Updated {hid}" in out and "New title" in out and "priority: high" in out

    code, out, err = run(capsys, "--db", str(db), "show", hid, "--json")
    detail = json.loads(out)
    assert detail["title"] == "New title"
    assert detail["priority"] == "high"
    assert detail["payload"] == {"k": 1}
    assert [e["event"] for e in detail["events"]] == ["created", "updated"]

    code, out, err = run(capsys, "--db", str(db), "cancel", hid, "--agent", "muse", "--note", "dup")
    assert code == 0, err
    assert f"Canceled {hid}" in out and "dup" in out

    code, out, err = run(capsys, "--db", str(db), "show", hid)
    assert "status:    canceled" in out
    assert "canceled:  dup" in out

    code, out, err = run(capsys, "--db", str(db), "reopen", hid, "--agent", "owner", "--note", "again")
    assert code == 0, err
    assert f"Reopened {hid}" in out and "now open" in out

    code, out, err = run(capsys, "--db", str(db), "show", hid, "--json")
    detail = json.loads(out)
    assert detail["status"] == "open"
    assert detail["cancel_reason"] is None
    assert [e["event"] for e in detail["events"]] == ["created", "updated", "canceled", "reopened"]

    # --json outputs on the new subcommands
    code, out, err = run(capsys, "--db", str(db), "update", hid, "--summary", "ctx", "--json")
    assert code == 0 and json.loads(out)["summary"] == "ctx"
    code, out, err = run(capsys, "--db", str(db), "cancel", hid, "--json")
    assert code == 0 and json.loads(out)["status"] == "canceled"
    code, out, err = run(capsys, "--db", str(db), "reopen", hid, "--json")
    assert code == 0 and json.loads(out)["status"] == "open"


def test_cli_claim_update_cancel_authorization(tmp_path, capsys):
    db = tmp_path / "board.db"
    hid = post_and_get_id(capsys, db)
    code, out, err = run(capsys, "--db", str(db), "claim", hid, "--agent", "pickle")
    assert code == 0

    code, out, err = run(capsys, "--db", str(db), "update", hid, "--title", "nope")
    assert code == 1 and "forbidden" in err and "pickle" in err

    code, out, err = run(capsys, "--db", str(db), "cancel", hid, "--agent", "muse")
    assert code == 1 and "forbidden" in err

    code, out, err = run(capsys, "--db", str(db), "update", hid, "--agent", "pickle", "--title", "ok")
    assert code == 0, err
    code, out, err = run(capsys, "--db", str(db), "cancel", hid, "--agent", "pickle", "--note", "dropped")
    assert code == 0, err


def test_cli_new_command_error_codes(tmp_path, capsys):
    db = tmp_path / "board.db"
    hid = post_and_get_id(capsys, db)

    code, out, err = run(capsys, "--db", str(db), "update", hid)
    assert code == 1 and "validation_error" in err and "no fields to update" in err

    code, out, err = run(capsys, "--db", str(db), "update", hid, "--payload", "not json")
    assert code == 1 and "validation_error" in err and "--payload" in err

    code, out, err = run(capsys, "--db", str(db), "update", hid, "--payload", "[1, 2]")
    assert code == 1 and "validation_error" in err

    code, out, err = run(capsys, "--db", str(db), "reopen", hid)
    assert code == 1 and "invalid_transition" in err

    code, out, err = run(capsys, "--db", str(db), "cancel", hid)
    assert code == 0
    code, out, err = run(capsys, "--db", str(db), "cancel", hid)
    assert code == 1 and "invalid_transition" in err
    code, out, err = run(capsys, "--db", str(db), "update", hid, "--title", "x")
    assert code == 1 and "invalid_transition" in err

    code, out, err = run(capsys, "--db", str(db), "cancel", "deadbeefcafe")
    assert code == 1 and "not_found" in err
    code, out, err = run(capsys, "--db", str(db), "reopen", "deadbeefcafe")
    assert code == 1 and "not_found" in err


def test_cli_search_and_brief_recent_limit(tmp_path, capsys):
    db = tmp_path / "board.db"
    a = post_and_get_id(capsys, db, "--title", "릴리스 노트 발행")
    b = post_and_get_id(capsys, db, "--title", "Other task")

    code, out, err = run(capsys, "--db", str(db), "list", "--search", "릴리스", "--json")
    assert code == 0
    assert [h["id"] for h in json.loads(out)["handoffs"]] == [a]

    code, out, err = run(capsys, "--db", str(db), "list", "--search", "nothing-here")
    assert code == 0 and "No handoffs." in out

    # finish one handoff, then limit the brief's recently-completed list
    run(capsys, "--db", str(db), "claim", b, "--agent", "pickle")
    run(capsys, "--db", str(db), "complete", b, "--agent", "pickle", "--summary", "done")

    code, out, err = run(capsys, "--db", str(db), "brief", "--recent-limit", "0", "--json")
    assert code == 0
    assert json.loads(out)["recently_completed"] == []

    code, out, err = run(capsys, "--db", str(db), "brief", "--recent-limit", "1", "--json")
    assert code == 0
    assert len(json.loads(out)["recently_completed"]) == 1

    code, out, err = run(capsys, "--db", str(db), "brief", "--recent-limit", "-1")
    assert code == 1 and "validation_error" in err


# ---------------------------------------------------------------------------
# subprocess smoke test
# ---------------------------------------------------------------------------


def _subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
    return env


def test_python_m_agent_handoff_board_smoke(tmp_path):
    db = tmp_path / "sub.db"
    env = _subprocess_env()

    def run_module(*args):
        return subprocess.run(
            [sys.executable, "-m", "agent_handoff_board", "--db", str(db), *args],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(REPO_ROOT),
            timeout=30,
        )

    version = run_module("--version")
    assert version.returncode == 0
    assert __version__ in version.stdout

    posted = run_module("post", "--title", "from subprocess", "--from-agent", "muse")
    assert posted.returncode == 0, posted.stderr
    assert "Posted " in posted.stdout
    hid = ID_RE.search(posted.stdout).group(1)

    listed = run_module("list", "--json")
    assert listed.returncode == 0
    assert json.loads(listed.stdout)["handoffs"][0]["id"] == hid

    claimed = run_module("claim", hid, "--agent", "pickle")
    assert claimed.returncode == 0, claimed.stderr

    failed = run_module("claim", hid, "--agent", "pickle")
    assert failed.returncode == 1
    assert "claim_conflict" in failed.stderr

    mcp_help = run_module("mcp", "--help")
    assert mcp_help.returncode == 0
    assert "--stdio" in mcp_help.stdout
