"""Command line interface for agent-handoff-board.

Entry point: ``agent-handoff`` (or ``python -m agent_handoff_board``).

Subcommands: post, list, show, claim, request-approval, approve, complete,
update, cancel, reopen, brief, boards, mcp (stdio MCP server), serve
(Streamable HTTP MCP + REST).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from typing import Any

from . import __version__
from .errors import HandoffError, ValidationError
from .mcp_server import SERVER_NAME, create_http_server, run_stdio
from .store import (
    DEFAULT_BOARD,
    PRIORITIES,
    STATUSES,
    HandoffStore,
    default_db_path,
)

__all__ = ["build_parser", "main"]


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _resolve_db(args: argparse.Namespace) -> str:
    return getattr(args, "db", None) or default_db_path()


def _resolve_board(args: argparse.Namespace) -> str:
    return (
        getattr(args, "board", None)
        or os.environ.get("AGENT_HANDOFF_BOARD")
        or DEFAULT_BOARD
    )


def _store(args: argparse.Namespace) -> HandoffStore:
    return HandoffStore(_resolve_db(args))


def _print_json(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


def _print_handoff_summary(handoff: dict[str, Any]) -> None:
    print(f"  id:        {handoff['id']}")
    print(f"  board:     {handoff['board_id']}")
    print(f"  status:    {handoff['status']}")
    print(f"  priority:  {handoff['priority']}")
    print(f"  title:     {handoff['title']}")
    if handoff.get("summary"):
        print(f"  summary:   {handoff['summary']}")
    print(f"  from:      {handoff['from_agent'] or '-'}")
    print(f"  to:        {handoff['to_agent'] or '*'}")
    if handoff.get("claimed_by"):
        print(f"  claimed:   {handoff['claimed_by']} at {handoff['claimed_at']}")
    if handoff.get("decision_prompt"):
        print(f"  question:  {handoff['decision_prompt']}")
    if handoff.get("decision_result"):
        dr = handoff["decision_result"]
        line = f"{dr.get('decision')} by {dr.get('decided_by')}"
        if dr.get("note"):
            line += f" — {dr['note']}"
        print(f"  decision:  {line}")
    if handoff.get("cancel_reason"):
        print(f"  canceled:  {handoff['cancel_reason']}")
    if handoff.get("result_summary"):
        print(f"  result:    {handoff['result_summary']}")
    if handoff.get("payload"):
        print(f"  payload:   {json.dumps(handoff['payload'], ensure_ascii=False)}")
    print(f"  created:   {handoff['created_at']}")
    print(f"  updated:   {handoff['updated_at']}")


def _print_events(events: list[dict[str, Any]]) -> None:
    if not events:
        print("  (no events)")
        return
    for ev in events:
        transition = ""
        if ev.get("from_status") or ev.get("to_status"):
            transition = f" [{ev.get('from_status') or '-'} -> {ev.get('to_status') or '-'}]"
        agent = f" by {ev['agent']}" if ev.get("agent") else ""
        note = f" — {ev['note']}" if ev.get("note") else ""
        print(f"  #{ev['id']} {ev['created_at']} {ev['event']}{transition}{agent}{note}")


# ---------------------------------------------------------------------------
# subcommand handlers
# ---------------------------------------------------------------------------


def cmd_post(args: argparse.Namespace) -> int:
    payload = None
    if args.payload is not None:
        try:
            payload = json.loads(args.payload)
        except ValueError as exc:
            raise ValidationError(f"--payload must be valid JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise ValidationError("--payload must be a JSON object")
    store = _store(args)
    handoff = store.post_handoff(
        title=args.title,
        summary=args.summary,
        from_agent=args.from_agent,
        to_agent=args.to_agent,
        board_id=_resolve_board(args),
        priority=args.priority,
        payload=payload,
        requires_approval=args.requires_approval,
        decision_prompt=args.decision_prompt,
    )
    if args.as_json:
        _print_json(handoff)
        return 0
    if handoff["status"] == "needs_approval":
        state = f"needs_approval — waiting for a human: {handoff['decision_prompt']}"
    else:
        state = handoff["status"]
    print(f"Posted {handoff['id']} [{state}] {handoff['title']}")
    print(
        f"  board: {handoff['board_id']} | priority: {handoff['priority']} | "
        f"to: {handoff['to_agent'] or '*'} | from: {handoff['from_agent'] or '-'}"
    )
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    store = _store(args)
    status_arg: Any = None
    if args.status:
        status_arg = args.status[0] if len(args.status) == 1 else args.status
    board = _resolve_board(args)
    handoffs = store.list_handoffs(
        board,
        status=status_arg,
        agent=args.agent,
        priority=args.priority,
        search=args.search,
        limit=args.limit,
    )
    if args.as_json:
        _print_json({"board_id": board, "count": len(handoffs), "handoffs": handoffs})
        return 0
    if not handoffs:
        print("No handoffs.")
        return 0
    print(f"{'ID':<12}  {'STATUS':<14}  {'PRIO':<6}  {'TO':<16}  TITLE")
    for h in handoffs:
        print(
            f"{h['id']:<12}  {h['status']:<14}  {h['priority']:<6}  "
            f"{(h['to_agent'] or '*'):<16}  {h['title']}"
        )
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    store = _store(args)
    handoff = store.get_handoff(args.handoff_id, include_events=True)
    if args.as_json:
        _print_json(handoff)
        return 0
    _print_handoff_summary(handoff)
    print("  events:")
    _print_events(handoff.get("events", []))
    return 0


def cmd_claim(args: argparse.Namespace) -> int:
    store = _store(args)
    handoff = store.claim_handoff(args.handoff_id, args.agent)
    if args.as_json:
        _print_json(handoff)
        return 0
    print(f"Claimed {handoff['id']} as {handoff['claimed_by']} — {handoff['title']}")
    return 0


def cmd_request_approval(args: argparse.Namespace) -> int:
    store = _store(args)
    handoff = store.request_approval(args.handoff_id, args.agent, args.prompt)
    if args.as_json:
        _print_json(handoff)
        return 0
    print(f"Approval requested for {handoff['id']} — {handoff['title']}")
    print(f"  question: {handoff['decision_prompt']}")
    return 0


def cmd_approve(args: argparse.Namespace) -> int:
    store = _store(args)
    handoff = store.approve_handoff(
        args.handoff_id, args.decision, decided_by=args.decided_by, note=args.note
    )
    if args.as_json:
        _print_json(handoff)
        return 0
    outcome = "Approved" if handoff["status"] != "canceled" else "Rejected"
    print(f"{outcome} {handoff['id']} — now {handoff['status']}: {handoff['title']}")
    return 0


def cmd_complete(args: argparse.Namespace) -> int:
    store = _store(args)
    handoff = store.complete_handoff(args.handoff_id, args.agent, args.result_summary)
    if args.as_json:
        _print_json(handoff)
        return 0
    print(f"Completed {handoff['id']} — {handoff['title']}")
    if handoff.get("result_summary"):
        print(f"  result: {handoff['result_summary']}")
    return 0


def cmd_update(args: argparse.Namespace) -> int:
    payload = None
    if args.payload is not None:
        try:
            payload = json.loads(args.payload)
        except ValueError as exc:
            raise ValidationError(f"--payload must be valid JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise ValidationError("--payload must be a JSON object")
    store = _store(args)
    handoff = store.update_handoff(
        args.handoff_id,
        agent=args.agent,
        title=args.title,
        summary=args.summary,
        priority=args.priority,
        to_agent=args.to_agent,
        payload=payload,
        decision_prompt=args.decision_prompt,
    )
    if args.as_json:
        _print_json(handoff)
        return 0
    print(f"Updated {handoff['id']} — {handoff['title']}")
    print(
        f"  status: {handoff['status']} | priority: {handoff['priority']} | "
        f"to: {handoff['to_agent'] or '*'} | from: {handoff['from_agent'] or '-'}"
    )
    return 0


def cmd_cancel(args: argparse.Namespace) -> int:
    store = _store(args)
    handoff = store.cancel_handoff(args.handoff_id, args.agent, note=args.note)
    if args.as_json:
        _print_json(handoff)
        return 0
    print(f"Canceled {handoff['id']} — {handoff['title']}")
    if handoff.get("cancel_reason"):
        print(f"  reason: {handoff['cancel_reason']}")
    return 0


def cmd_reopen(args: argparse.Namespace) -> int:
    store = _store(args)
    handoff = store.reopen_handoff(args.handoff_id, args.agent, note=args.note)
    if args.as_json:
        _print_json(handoff)
        return 0
    print(f"Reopened {handoff['id']} — now {handoff['status']}: {handoff['title']}")
    return 0


def cmd_brief(args: argparse.Namespace) -> int:
    store = _store(args)
    brief = store.board_brief(_resolve_board(args), recent_limit=args.recent_limit)
    if args.as_json:
        _print_json(brief)
        return 0
    print(brief["text"])
    return 0


def cmd_boards(args: argparse.Namespace) -> int:
    store = _store(args)
    boards = store.list_boards()
    if args.as_json:
        _print_json({"boards": boards})
        return 0
    for b in boards:
        c = b["counts"]
        title = f" — {b['title']}" if b["title"] else ""
        print(
            f"{b['board_id']}{title}: {c['open']} open, {c['in_progress']} in progress, "
            f"{c['needs_approval']} awaiting approval, {c['done']} done, {c['canceled']} canceled"
        )
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    # ``--stdio`` is accepted for explicitness; stdio is the only mode here.
    store = _store(args)
    return run_stdio(store)


def cmd_serve(args: argparse.Namespace) -> int:
    store = _store(args)
    token = args.token or os.environ.get("AGENT_HANDOFF_TOKEN") or None
    origins = list(args.allow_origin or [])
    server = create_http_server(
        store,
        args.host,
        args.port,
        token=token,
        allowed_origins=origins,
        quiet=args.quiet,
    )
    host, port = server.server_address[0], server.server_address[1]
    print(f"{SERVER_NAME} {__version__} listening")
    print(f"  MCP (Streamable HTTP): http://{host}:{port}/mcp")
    print(f"  Health:                http://{host}:{port}/health")
    print(f"  REST API:              http://{host}:{port}/api/handoffs")
    print(f"  Database:              {store.path}")
    if token:
        print("  Auth:                  Authorization: Bearer <token> required on /mcp and /api/*")
    if origins:
        print(f"  Allowed origins:       {', '.join(origins)}")
    sys.stdout.flush()
    try:
        server.serve_forever()
    except KeyboardInterrupt:  # pragma: no cover - interactive only
        print("\nShutting down.")
    finally:
        server.server_close()
    return 0


# ---------------------------------------------------------------------------
# parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--db",
        default=argparse.SUPPRESS,
        metavar="PATH",
        help="SQLite database path (default: $AGENT_HANDOFF_DB or ~/.agent-handoff-board/board.db)",
    )
    common.add_argument(
        "--board",
        default=argparse.SUPPRESS,
        metavar="BOARD_ID",
        help="Board id (default: $AGENT_HANDOFF_BOARD or 'default'; use '*' to list all boards)",
    )

    parser = argparse.ArgumentParser(
        prog="agent-handoff",
        description=(
            "Shared task, handoff and approval board for multiple AI agents. "
            "Speaks MCP (stdio and Streamable HTTP), a JSON REST API and this CLI."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--db",
        default=None,
        metavar="PATH",
        help="SQLite database path (default: $AGENT_HANDOFF_DB or ~/.agent-handoff-board/board.db)",
    )
    parser.add_argument(
        "--board",
        default=None,
        metavar="BOARD_ID",
        help="Board id (default: $AGENT_HANDOFF_BOARD or 'default'; use '*' to list all boards)",
    )

    sub = parser.add_subparsers(dest="command", metavar="<command>")

    # post ------------------------------------------------------------------
    p_post = sub.add_parser("post", parents=[common], help="Post a new handoff to the board")
    p_post.add_argument("--title", required=True, help="Short imperative title")
    p_post.add_argument("--summary", default="", help="Context needed to do the work")
    p_post.add_argument("--from-agent", dest="from_agent", default="", help="Agent posting the handoff")
    p_post.add_argument("--to-agent", dest="to_agent", default="", help="Intended agent (empty or '*' = anyone)")
    p_post.add_argument("--priority", default="normal", choices=list(PRIORITIES))
    p_post.add_argument("--payload", default=None, metavar="JSON", help="JSON object with machine-readable data")
    p_post.add_argument(
        "--requires-approval",
        action="store_true",
        help="Start in needs_approval; a human must approve before anyone can claim it",
    )
    p_post.add_argument("--decision-prompt", dest="decision_prompt", default=None, help="Question for the human")
    p_post.add_argument("--json", action="store_true", dest="as_json", help="Print JSON")
    p_post.set_defaults(func=cmd_post)

    # list ------------------------------------------------------------------
    p_list = sub.add_parser("list", parents=[common], help="List handoffs as a work queue")
    p_list.add_argument(
        "--status",
        action="append",
        default=None,
        metavar="STATUS",
        help=f"Filter by status (repeatable or comma separated): {', '.join(STATUSES)}, active, all",
    )
    p_list.add_argument("--agent", default=None, help="Only handoffs involving this agent")
    p_list.add_argument("--priority", default=None, choices=list(PRIORITIES))
    p_list.add_argument("--search", default=None, help="Case-insensitive text match on title and summary")
    p_list.add_argument("--limit", type=int, default=50)
    p_list.add_argument("--json", action="store_true", dest="as_json", help="Print JSON")
    p_list.set_defaults(func=cmd_list)

    # show ------------------------------------------------------------------
    p_show = sub.add_parser("show", parents=[common], help="Show one handoff with its audit events")
    p_show.add_argument("handoff_id")
    p_show.add_argument("--json", action="store_true", dest="as_json", help="Print JSON")
    p_show.set_defaults(func=cmd_show)

    # claim -----------------------------------------------------------------
    p_claim = sub.add_parser("claim", parents=[common], help="Atomically claim an open handoff")
    p_claim.add_argument("handoff_id")
    p_claim.add_argument("--agent", required=True, help="Agent claiming the handoff")
    p_claim.add_argument("--json", action="store_true", dest="as_json", help="Print JSON")
    p_claim.set_defaults(func=cmd_claim)

    # request-approval ------------------------------------------------------
    p_req = sub.add_parser(
        "request-approval", parents=[common], help="Put a handoff on hold and ask the human a question"
    )
    p_req.add_argument("handoff_id")
    p_req.add_argument("--agent", required=True)
    p_req.add_argument("--prompt", required=True, help="Exact question for the human")
    p_req.add_argument("--json", action="store_true", dest="as_json", help="Print JSON")
    p_req.set_defaults(func=cmd_request_approval)

    # approve ---------------------------------------------------------------
    p_approve = sub.add_parser(
        "approve", parents=[common], help="Record a human decision (approved/rejected) on needs_approval"
    )
    p_approve.add_argument("handoff_id")
    p_approve.add_argument("--decision", required=True, choices=["approved", "rejected"])
    p_approve.add_argument("--by", dest="decided_by", default="human", help="Who decided (default: human)")
    p_approve.add_argument("--note", default=None, help="Optional note explaining the decision")
    p_approve.add_argument("--json", action="store_true", dest="as_json", help="Print JSON")
    p_approve.set_defaults(func=cmd_approve)

    # complete --------------------------------------------------------------
    p_complete = sub.add_parser("complete", parents=[common], help="Complete a claimed handoff")
    p_complete.add_argument("handoff_id")
    p_complete.add_argument("--agent", required=True, help="Agent that claimed the handoff")
    p_complete.add_argument("--summary", dest="result_summary", default="", help="What was achieved")
    p_complete.add_argument("--json", action="store_true", dest="as_json", help="Print JSON")
    p_complete.set_defaults(func=cmd_complete)

    # update ----------------------------------------------------------------
    p_update = sub.add_parser(
        "update", parents=[common], help="Edit an active handoff (title, summary, priority, addressee, payload, question)"
    )
    p_update.add_argument("handoff_id")
    p_update.add_argument("--agent", default=None, help="Agent making the edit (required for a claimed handoff)")
    p_update.add_argument("--title", default=None, help="New title")
    p_update.add_argument("--summary", default=None, help="New context (empty string clears it)")
    p_update.add_argument("--priority", default=None, choices=list(PRIORITIES))
    p_update.add_argument("--to-agent", dest="to_agent", default=None, help="New addressee (empty or '*' = anyone)")
    p_update.add_argument("--payload", default=None, metavar="JSON", help="Replacement JSON object payload")
    p_update.add_argument("--decision-prompt", dest="decision_prompt", default=None, help="New question for the human")
    p_update.add_argument("--json", action="store_true", dest="as_json", help="Print JSON")
    p_update.set_defaults(func=cmd_update)

    # cancel ----------------------------------------------------------------
    p_cancel = sub.add_parser(
        "cancel", parents=[common], help="Cancel an open, in-progress or needs_approval handoff"
    )
    p_cancel.add_argument("handoff_id")
    p_cancel.add_argument("--agent", default="", help="Agent canceling (must be the claimer if in_progress)")
    p_cancel.add_argument("--note", default=None, help="Why it was canceled (stored as cancel_reason)")
    p_cancel.add_argument("--json", action="store_true", dest="as_json", help="Print JSON")
    p_cancel.set_defaults(func=cmd_cancel)

    # reopen ----------------------------------------------------------------
    p_reopen = sub.add_parser(
        "reopen", parents=[common], help="Reopen a done or canceled handoff"
    )
    p_reopen.add_argument("handoff_id")
    p_reopen.add_argument("--agent", default="", help="Agent or person reopening it")
    p_reopen.add_argument("--note", default=None, help="Why it was reopened")
    p_reopen.add_argument("--json", action="store_true", dest="as_json", help="Print JSON")
    p_reopen.set_defaults(func=cmd_reopen)

    # brief -----------------------------------------------------------------
    p_brief = sub.add_parser("brief", parents=[common], help="Board briefing: approvals, open work, progress")
    p_brief.add_argument(
        "--recent-limit",
        dest="recent_limit",
        type=int,
        default=5,
        metavar="N",
        help="How many recently completed handoffs to include (0-100, default 5)",
    )
    p_brief.add_argument("--json", action="store_true", dest="as_json", help="Print JSON")
    p_brief.set_defaults(func=cmd_brief)

    # boards ----------------------------------------------------------------
    p_boards = sub.add_parser("boards", parents=[common], help="List boards and per-status counts")
    p_boards.add_argument("--json", action="store_true", dest="as_json", help="Print JSON")
    p_boards.set_defaults(func=cmd_boards)

    # mcp -------------------------------------------------------------------
    p_mcp = sub.add_parser("mcp", parents=[common], help="Run the stdio MCP server (JSON-RPC on stdin/stdout)")
    p_mcp.add_argument("--stdio", action="store_true", help="Use the stdio transport (default and only mode)")
    p_mcp.set_defaults(func=cmd_mcp)

    # serve -----------------------------------------------------------------
    p_serve = sub.add_parser(
        "serve", parents=[common], help="Run the Streamable HTTP MCP server + JSON REST API"
    )
    p_serve.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1)")
    p_serve.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765)")
    p_serve.add_argument(
        "--token",
        default=None,
        help="Require 'Authorization: Bearer <token>' on /mcp and /api/* (default: $AGENT_HANDOFF_TOKEN)",
    )
    p_serve.add_argument(
        "--allow-origin",
        action="append",
        default=None,
        metavar="ORIGIN",
        help="Extra allowed Origin header value (repeatable, '*' allows any). localhost is always allowed.",
    )
    p_serve.add_argument("--quiet", action="store_true", help="Suppress request logging")
    p_serve.set_defaults(func=cmd_serve)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    func = getattr(args, "func", None)
    if func is None:
        parser.print_help(sys.stderr)
        return 2
    try:
        return int(func(args) or 0)
    except HandoffError as exc:
        print(f"error [{exc.code}]: {exc.message}", file=sys.stderr)
        return 1
    except BrokenPipeError:  # pragma: no cover - e.g. piped into head
        return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
