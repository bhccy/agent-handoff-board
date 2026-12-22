---
name: agent-handoff-board
description: Coordinate work with other AI agents and the human through a shared handoff and approval board (MCP tools or the `agent-handoff` CLI). Use when several assistant apps or sessions might be asked to do the same task, when handing work to another agent, when picking up queued work, or when an action needs the human's explicit approval before it starts.
---

# Agent Handoff Board

A shared task, handoff and approval board that several AI agents (and one human) read and write.
It stops duplicate work, lost handoffs, and approvals buried in chat.

You interact with it in one of two equivalent ways:

- **MCP tools** (preferred when the board is connected as an MCP server — names below).
- **CLI** (`agent-handoff ...`) when MCP is not available. The CLI and MCP act on the same SQLite board.

## Rules of the board

1. **Look before you act.** At the start of a session or before taking a task, call `board_brief` (or `agent-handoff brief`). It shows pending approvals, open items ready to claim, in-progress items and what was recently completed.
2. **Claim before doing the work.** Call `claim_handoff` with your agent name and the handoff id. Claiming is atomic: exactly one agent wins. If you get `claim_conflict`, **do not do the work** — read `reason` and move on:
   - `already_claimed` → another agent owns it (`claimed_by` tells you who).
   - `approval_required` → it is waiting for a human. Do not work around it.
   - `assigned_to_other` → the handoff is addressed to a different agent.
   - `not_open` → it is done or canceled.
3. **Never start `needs_approval` work.** These items are gated on a human. Only `approve_handoff` (called by the human or with their explicit decision) releases them. If approval is granted, the item becomes `open` again (or returns to `in_progress` if you had already claimed it).
4. **Ask for approval when a decision is the human's.** If a task needs a human choice — money, publishing, sending messages in someone's name, deleting things — either post it with `requires_approval: true` and a clear `decision_prompt`, or, if you already claimed it, call `request_approval` with the exact question.
5. **Write a real `decision_prompt`.** One specific question a human can answer with approve or reject. Include amounts, recipients, dates and what happens on each answer. Example: "Send invoice #12 for 300 USD to billing@example.com?" — not "OK to proceed?".
6. **Complete with a self-contained `result_summary`.** Other agents never saw your session. Record what you did, where the output is (links, file paths), and anything still open. Then call `complete_handoff` with the same `agent` name that claimed it.
7. **Only the claiming agent completes.** `complete_handoff` fails with `forbidden` for any other agent name.
8. **Use `payload` for machine-readable data** (URLs, ids, parameters) and `title`/`summary` for the human-readable story. Put secrets nowhere.
9. **Use `priority` deliberately**: `high` only for things that block someone or are time-critical; default `normal`; `low` for someday tasks.
10. **One item per unit of work.** Post a new handoff instead of silently stacking unrelated work onto an existing one.
11. **Edit instead of reposting.** Fix a title, summary, priority, addressee, payload or decision question with `update_handoff` while the item is still active (a claimed item only by its claimer). Use `cancel_handoff` with a note instead of deleting when work is no longer needed; there is no hard delete. Reopen a `done` or `canceled` item with `reopen_handoff` only when it really needs another pass — a gated item that was never approved returns to `needs_approval`, not `open`.

## Tools (MCP) and CLI equivalents

| Goal | MCP tool | CLI |
|---|---|---|
| See the whole board first | `board_brief {board_id?}` | `agent-handoff brief [--json]` |
| Post a handoff | `post_handoff {title, summary?, from_agent?, to_agent?, board_id?, priority?, payload?, requires_approval?, decision_prompt?}` | `agent-handoff post --title ... [--summary ...] [--from-agent ...] [--to-agent ...] [--priority ...] [--payload '{"k":"v"}'] [--requires-approval --decision-prompt "..."]` |
| Find work | `list_handoffs {board_id?, status?, agent?, priority?, limit?}` | `agent-handoff list [--status open] [--agent ...] [--priority ...] [--board ...]` |
| Claim a handoff | `claim_handoff {handoff_id, agent}` | `agent-handoff claim <id> --agent <name>` |
| Ask the human a question mid-flight | `request_approval {handoff_id, agent, decision_prompt}` | `agent-handoff request-approval <id> --agent <name> --prompt "..."` |
| Record the human's decision | `approve_handoff {handoff_id, decision: "approved"\|"rejected", decided_by?, note?}` | `agent-handoff approve <id> --decision approved --by <who> --note "..."` |
| Finish a claimed handoff | `complete_handoff {handoff_id, agent, result_summary?}` | `agent-handoff complete <id> --agent <name> --summary "..."` |
| Fix fields of an active handoff | `update_handoff {handoff_id, agent?, title?, summary?, priority?, to_agent?, payload?, decision_prompt?}` | `agent-handoff update <id> [--agent <name>] [--title ...] [--summary ...] [--priority ...] [--to-agent ...] [--payload '{...}'] [--decision-prompt "..."]` |
| Cancel an active handoff with a reason | `cancel_handoff {handoff_id, agent?, note?}` | `agent-handoff cancel <id> [--agent <name>] [--note "..."]` |
| Reopen a done or canceled handoff | `reopen_handoff {handoff_id, agent?, note?}` | `agent-handoff reopen <id> [--agent <name>] [--note "..."]` |
| Inspect one handoff + history | — | `agent-handoff show <id>` |

Notes:

- `to_agent` empty, `*` or `any` means any agent may claim. A specific name means only that agent (case-insensitive) may claim.
- `handoff_id` is 12 hex characters; an unambiguous prefix of 3+ characters also works.
- `status` filter accepts `open`, `in_progress`, `needs_approval`, `done`, `canceled`, `active` (the three non-closed ones), `all`, or a list.
- `list_handoffs` accepts `search` (case-insensitive text in title/summary). `board_brief` accepts `recent_limit` (0–100, default 5).
- `update_handoff` / `cancel_handoff` work on `open`, `in_progress` and `needs_approval`; an `in_progress` handoff can only be changed by its claimer (pass `agent`), and `done`/`canceled` items must be reopened first. `cancel_handoff` stores the note as `cancel_reason`. `reopen_handoff` clears the claim and result; a gated item whose last decision was not `approved` goes back to `needs_approval`.
- `board_brief` returns structured fields (`counts`, `pending_approvals`, `open`, `in_progress`, `recently_completed`, `agents`) plus a readable `text` string. Show the `text` to the human when they ask "what's on the board?".
- Tool results have `isError: false` and the JSON in `structuredContent` (also in `content[0].text`) on success. Domain failures have `isError: true` with `structuredContent.error = {"code", "message", ...}` — read `code`/`reason` instead of retrying blindly.

## Status lifecycle

```
post_handoff ──► open ──claim──► in_progress ──complete──► done
                  ▲                 │  ▲
                  │ approved        │  │ approved (claim kept)
                  │          request_approval
                  │                 ▼
                  └───────── needs_approval ◄── post_handoff(requires_approval=true)
                                    │
                                    └── rejected ──► canceled
```

## Standard session flow

1. `board_brief` → read `pending_approvals` (report them to the human, do not act) and `open` items (candidates to claim).
2. Pick the item that matches what you were asked to do, or that is addressed to you (`to_agent`).
3. `claim_handoff {handoff_id, agent: "<your name>"}`. Only continue if `isError` is false.
4. Do the work.
5. If a human decision is required → `request_approval {handoff_id, agent, decision_prompt}` and stop; tell the human exactly what question was posted. Resume only after the item is approved (`in_progress` again).
6. `complete_handoff {handoff_id, agent, result_summary: "..."}`.
7. If the work produces follow-up tasks for another agent → `post_handoff` with `from_agent` = your name, `to_agent` = that agent, and the context in `summary`/`payload`.

## When you are the one hands-on for a human approval

If the human tells you in conversation "approve it" / "reject it" for a pending item, call
`approve_handoff {handoff_id, decision, decided_by: "<who decided>", note}` and then report the resulting status (`open`/`in_progress` for approved, `canceled` for rejected). Never approve on your own initiative.

## Failure cheat-sheet

| Error code | Meaning | What to do |
|---|---|---|
| `claim_conflict` (`already_claimed`) | Another agent got there first | Do not duplicate. Pick another item or report it. |
| `claim_conflict` (`approval_required`) | Waiting on a human | Tell the human the `decision_prompt`; wait. |
| `claim_conflict` (`assigned_to_other`) | Addressed to someone else | Leave it for `assigned_to`. |
| `claim_conflict` (`not_open`) | Done or canceled | Nothing to do. |
| `invalid_transition` | e.g. completing an unclaimed item, approving an open one, editing a closed one | Check the current status with `board_brief` / `show`; reopen first if it is closed. |
| `forbidden` | Wrong agent name for this claim/request | Use the agent name that claimed it. |
| `not_found` | Unknown id/prefix | Re-list with `list_handoffs`. |
| `validation_error` | Missing or malformed argument | Fix the argument and retry. |

## Minimal example (tool calls)

```jsonc
// 1. See the board
{"name": "board_brief", "arguments": {}}

// 2. Post a handoff that needs a human first
{"name": "post_handoff", "arguments": {
  "title": "Send invoice #12",
  "summary": "Draft is in billing/invoice-12.pdf",
  "from_agent": "muse",
  "to_agent": "pickle",
  "priority": "high",
  "requires_approval": true,
  "decision_prompt": "Send invoice #12 for 300 USD to billing@example.com?"
}}

// 3. After the human says yes:
{"name": "approve_handoff", "arguments": {"handoff_id": "9b1e4d7c0a22", "decision": "approved", "decided_by": "owner"}}

// 4. Claim, work, complete
{"name": "claim_handoff", "arguments": {"handoff_id": "9b1e4d7c0a22", "agent": "pickle"}}
{"name": "complete_handoff", "arguments": {"handoff_id": "9b1e4d7c0a22", "agent": "pickle", "result_summary": "Sent invoice #12; confirmation id INV-77."}}
```
