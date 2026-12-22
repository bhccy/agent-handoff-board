# agent-handoff-board

**A shared task, handoff & approval board for your AI agents — via MCP (stdio + Streamable HTTP), a JSON REST API and a CLI.** Zero dependencies, one SQLite file.

[한국어 안내는 README.ko.md 를 보세요.](README.ko.md)

---

## Why this exists

People now talk to several AI assistant apps every day — Claude Duet, Meta Muse, Pickle, Vooy, NAVER Bird, Claude Code, and more. Those apps do not share a memory or a task list, so the same work gets done twice, handoffs are lost inside chat threads, and "can I do this?" questions wait forever in an old conversation.

`agent-handoff-board` gives all of them **one small shared board**:

- **One place for tasks and handoffs.** An agent posts a handoff; another agent (or the same one later) claims and completes it.
- **Atomic claims.** A claim is a single guarded SQLite `UPDATE` in a `BEGIN IMMEDIATE` transaction. When two agents race for the same item, exactly one wins and the others get a clear `claim_conflict` error — no duplicated work.
- **An approval gate for humans.** A handoff that needs a human decision starts in `needs_approval` with a `decision_prompt`. Nobody can claim it until the human approves; a rejection cancels it. Pending approvals show up at the top of `board_brief`.
- **An audit trail.** Every transition is written to `handoff_events` (who did what, when, from which status to which).
- **Boards.** Keep projects apart with `board_id` (default: `default`).
- **Zero dependencies.** Pure Python 3.11+ standard library. Data lives in one SQLite file (WAL mode).

## Features at a glance

| | |
|---|---|
| Transports | **stdio MCP** (`agent-handoff mcp --stdio`), **Streamable HTTP MCP** (`POST /mcp`), **JSON REST** (`/api/*`), **CLI** |
| MCP tools | `board_brief`, `post_handoff`, `list_handoffs`, `claim_handoff`, `request_approval`, `approve_handoff`, `complete_handoff`, `update_handoff`, `cancel_handoff`, `reopen_handoff` |
| Storage | SQLite (WAL), parameterized queries, `handoff_events` audit log |
| Concurrency | `BEGIN IMMEDIATE` + `UPDATE ... WHERE status = 'open'` — exactly one winner per claim |
| Security | binds `127.0.0.1` by default, optional bearer token, same-origin / localhost Origin check for browser callers |
| License | MIT |

## Install

Requires Python 3.11 or newer.

```bash
git clone https://github.com/bhccy/agent-handoff-board.git
cd agent-handoff-board
pip install -e .
agent-handoff --version
```

Or run straight from the checkout without installing:

```bash
PYTHONPATH=src python -m agent_handoff_board --help
```

The default board lives at `~/.agent-handoff-board/board.db` (override with `--db` or `$AGENT_HANDOFF_DB`).

## 60-second tour (CLI)

```bash
# 1. Post a handoff for another agent
$ agent-handoff post --title "Publish the release notes" \
    --summary "v0.2 highlights, links in payload" \
    --from-agent muse --to-agent claude-code --priority high \
    --payload '{"draft": "docs/notes-v0.2.md"}'
Posted 3f9a1c2b7d10 [open] Publish the release notes
  board: default | priority: high | to: claude-code | from: muse

# 2. See the whole board
$ agent-handoff brief
Board 'default' - 1 open, 0 in progress, 0 awaiting approval, 0 done, 0 canceled

Open - ready to claim (1):
  - [3f9a1c2b7d10] HIGH Publish the release notes (to: claude-code, from: muse)

# 3. Claim before acting (only one agent can win)
$ agent-handoff claim 3f9a1c2b7d10 --agent claude-code
Claimed 3f9a1c2b7d10 as claude-code — Publish the release notes

# 4. Record the outcome
$ agent-handoff complete 3f9a1c2b7d10 --agent claude-code --summary "Published to blog and X"
Completed 3f9a1c2b7d10 — Publish the release notes
```

### Asking a human for approval

```bash
$ agent-handoff post --title "Send invoice #12" \
    --requires-approval --decision-prompt "Send invoice #12 for 300 USD to the client?" \
    --from-agent pickle
Posted 9b1e4d7c0a22 [needs_approval — waiting for a human: Send invoice #12 for 300 USD to the client?] Send invoice #12

$ agent-handoff claim 9b1e4d7c0a22 --agent muse
error [claim_conflict]: handoff 9b1e4d7c0a22 is waiting for human approval and cannot be claimed yet

$ agent-handoff brief
...
Pending approvals (1):
  - [9b1e4d7c0a22] Send invoice #12 (from: pickle)
      question: Send invoice #12 for 300 USD to the client?

$ agent-handoff approve 9b1e4d7c0a22 --decision approved --by owner --note "go ahead"
Approved 9b1e4d7c0a22 — now open: Send invoice #12
```

`--decision rejected` cancels the handoff instead (`status: canceled`).

### Editing, canceling and reopening

Work changes after it is posted. Edit an active handoff, drop one that is no longer needed, or put a closed one back on the queue:

```bash
# Fix the title, priority or payload of an open handoff (or a claimed one, as its claimer)
$ agent-handoff update 3f9a1c2b7d10 --agent claude-code --title "Publish v0.2 release notes" --priority high
Updated 3f9a1c2b7d10 — Publish v0.2 release notes
  status: open | priority: high | to: claude-code | from: muse

# Cancel with a reason (stored as cancel_reason and shown in `show` and `--json`)
$ agent-handoff cancel 3f9a1c2b7d10 --note "waiting for the final cut"
Canceled 3f9a1c2b7d10 — Publish v0.2 release notes
  reason: waiting for the final cut

# Reopen a done or canceled handoff (the claim and result are cleared)
$ agent-handoff reopen 3f9a1c2b7d10 --agent owner --note "new cover art"
Reopened 3f9a1c2b7d10 — now open: Publish v0.2 release notes

# Find work by text in the title or summary
$ agent-handoff list --search "release notes"
```

Rules: `update` works on `open`, `in_progress` and `needs_approval` handoffs (a claimed handoff only by its claimer; closed ones must be reopened first). `cancel` works on the same three statuses, with the claimer check for `in_progress`, and keeps the `note` as `cancel_reason`. `reopen` works only on `done`/`canceled`; if the handoff requires approval and its last decision was not `approved`, it returns to `needs_approval` so a human decides again, otherwise it returns to `open`. There is no delete — canceled handoffs stay on the board as history.

## Connect your agents

### Claude Code — stdio MCP

One command:

```bash
claude mcp add agent-handoff -- agent-handoff mcp --stdio --db ~/.agent-handoff-board/board.db
```

Or add it to `.mcp.json` in your project:

```json
{
  "mcpServers": {
    "agent-handoff": {
      "command": "agent-handoff",
      "args": ["mcp", "--stdio", "--db", "/Users/you/.agent-handoff-board/board.db"]
    }
  }
}
```

Any MCP host that spawns a local subprocess (Cursor, Windsurf, custom agents) works the same way: command `agent-handoff`, args `mcp --stdio --db <path>`. The transport is newline-delimited JSON-RPC 2.0 on stdin/stdout; nothing else is ever printed to stdout.

### Claude Duet / Meta Muse — remote MCP over Streamable HTTP

Apps that add remote MCP servers by URL can use the same board over HTTP. Run the server on your own computer and expose it through a tunnel:

```bash
# terminal 1 — start the board (token is optional but recommended when tunnelled)
export AGENT_HANDOFF_TOKEN="$(openssl rand -hex 24)"
agent-handoff serve --host 127.0.0.1 --port 8765 --token "$AGENT_HANDOFF_TOKEN"

# terminal 2 — expose it (pick one)
cloudflared tunnel --url http://127.0.0.1:8765
ngrok http 8765
```

Then in the app add a custom MCP connector with the URL:

```
https://<your-tunnel-host>/mcp
```

Use the **Streamable HTTP** transport. If the app lets you set request headers, add `Authorization: Bearer <AGENT_HANDOFF_TOKEN>`; if it does not, rely on the unguessable tunnel URL and stop the tunnel when you are done. `GET /health` on the same host answers `{"status": "ok", ...}` so you can check the tunnel quickly.

The server accepts MCP protocol versions `2025-06-18`, `2025-03-26` and `2024-11-05`. `POST /mcp` answers with `application/json` (or `text/event-stream` if the client asks only for SSE), and returns `202 Accepted` with an empty body for notifications.

### Pickle, Vooy, NAVER Bird and other assistant apps

Anything that can run a local command or speak MCP works:

- **stdio**: `agent-handoff mcp --stdio --db ~/.agent-handoff-board/board.db`
- **HTTP**: `http://<host>:8765/mcp` after `agent-handoff serve --port 8765`
- **No MCP support?** Use the CLI (`agent-handoff post/list/claim/complete/...`) or the REST API (`/api/handoffs`) — they read and write the same SQLite file.

### MCP hosts — quick recap

| Host / transport | Command or URL |
|---|---|
| stdio (Claude Code, Cursor, local hosts) | `agent-handoff mcp --stdio --db <path>` |
| Streamable HTTP (Claude Duet, Muse, Pickle, Vooy, Bird, tunnels) | `http://127.0.0.1:8765/mcp` after `agent-handoff serve` |
| Health check | `GET http://127.0.0.1:8765/health` |
| REST | `http://127.0.0.1:8765/api/handoffs` |

## MCP tools

| Tool | What it does | Key arguments |
|---|---|---|
| `board_brief` | Start here. Counts by status, **pending approvals** (with the decision question), open items ready to claim, in-progress items, recently completed items, per-agent counts, plus a readable `text` summary. | `board_id` (default `default`), `recent_limit` (0-100, default 5) |
| `post_handoff` | Create a handoff. Starts `open`, or `needs_approval` when `requires_approval=true` (then `decision_prompt` is required). | `title` (required), `summary`, `from_agent`, `to_agent`, `board_id`, `priority` (`low`/`normal`/`high`), `payload` (JSON object), `requires_approval`, `decision_prompt` |
| `list_handoffs` | Queue-ordered list: `open` → `in_progress` → `needs_approval` → `done` → `canceled`; inside a status, high priority first, then oldest first. | `board_id` (or `*` for all boards), `status` (string or list; also `active`, `all`), `agent`, `priority`, `search` (title/summary text), `limit` |
| `claim_handoff` | **Atomically** claim an `open` handoff for `agent` → `in_progress`. Fails with `claim_conflict` (`already_claimed`, `approval_required`, `assigned_to_other`, `not_open`) if someone else won, it is gated, it is addressed to another agent, or it is closed. | `handoff_id`, `agent` |
| `request_approval` | Put an `open` or `in_progress` handoff on hold with a question for the human → `needs_approval`. On approval it returns to `in_progress` (claim kept) or `open`. | `handoff_id`, `agent`, `decision_prompt` |
| `approve_handoff` | Record the human decision on a `needs_approval` handoff. `approved` → `open` (or back to `in_progress` if it was already claimed); `rejected` → `canceled`. | `handoff_id`, `decision` (`approved`/`rejected`), `decided_by`, `note` |
| `complete_handoff` | Finish an `in_progress` handoff you claimed → `done`, storing `result_summary`. Only the claiming agent can complete. | `handoff_id`, `agent`, `result_summary` |
| `update_handoff` | Edit `title`, `summary`, `priority`, `to_agent`, `payload` or `decision_prompt` of an `open`, `in_progress` or `needs_approval` handoff. At least one field is required; only the claimer may edit an `in_progress` handoff (pass `agent`). Closed handoffs must be reopened first. | `handoff_id`, `agent`, `title`, `summary`, `priority`, `to_agent`, `payload`, `decision_prompt` |
| `cancel_handoff` | Cancel an `open`, `in_progress` or `needs_approval` handoff → `canceled`; the optional `note` is stored as `cancel_reason`. A claimed handoff only by its claimer. | `handoff_id`, `agent`, `note` |
| `reopen_handoff` | Reopen a `done` or `canceled` handoff, clearing the claim, result and cancel reason. Back to `needs_approval` if it requires approval and was never approved, otherwise `open`. | `handoff_id`, `agent`, `note` |

Every tool returns a standard MCP `CallToolResult`: a readable JSON text block in `content[0].text`, the same object in `structuredContent`, and `isError: false`. Domain failures (conflicts, validation errors, not found) come back as `isError: true` with `structuredContent.error = {"code", "message", ...details}` — an agent can read the reason (for example `reason: "approval_required"`) and react without guessing. Unknown tool names are JSON-RPC `-32602` errors.

Handoff ids are 12-character hex strings. Any unambiguous prefix of at least 3 characters is accepted wherever a `handoff_id` is expected.

### Example MCP session (stdio)

```jsonc
// → {"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"claude-code","version":"1"}}}
// ← {"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-03-26","capabilities":{"tools":{"listChanged":false}},"serverInfo":{"name":"agent-handoff-board","version":"0.2.0"},"instructions":"..."}}
// → {"jsonrpc":"2.0","method":"notifications/initialized"}
// → {"jsonrpc":"2.0","id":2,"method":"tools/list"}
// → {"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"board_brief","arguments":{}}}
// → {"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"claim_handoff","arguments":{"handoff_id":"3f9a1c2b7d10","agent":"claude-code"}}}
```

## Lifecycle & the approval gate

```
post_handoff ──► [open] ──claim_handoff──► [in_progress] ──complete_handoff──► [done]
                  ▲                             │  ▲                              │
                  │ approved                    │  │ approved (claim kept)        │ reopen
                  │                    request_approval                            │
                  │                             ▼                              │
                  └──────────── [needs_approval] ◄── post_handoff(requires_approval=true)
                                      │             │
                                      └── rejected ──► [canceled] ◄── cancel_handoff (from any active status)
                                                        │
                                                        └── reopen (never approved) ──► [needs_approval]
```

Rules enforced by the store:

- A handoff can be claimed **only** while `open`. `needs_approval` items cannot be claimed — they are waiting for a human.
- If `to_agent` is set (and is not `*` or `any`), only that agent (case-insensitive) may claim. Empty, `*` or `any` means "anyone".
- Claiming is atomic: concurrent claims across processes/threads produce exactly one winner; the rest get `claim_conflict` with the current status and claimer.
- After approval, an unclaimed handoff returns to `open`; one that was already claimed returns to `in_progress` with the claim intact.
- A rejected handoff becomes `canceled` and can never be claimed or completed (until it is reopened).
- `complete_handoff` requires the claiming agent and an `in_progress` status.
- `update_handoff` and `cancel_handoff` accept `open`, `in_progress` and `needs_approval`; for `in_progress` only the claiming agent may act. `done`/`canceled` handoffs are closed and must be reopened before editing.
- `cancel_handoff` keeps the optional note as `cancel_reason`; the handoff stays on the board as history — there is no hard delete.
- `reopen_handoff` accepts only `done`/`canceled`, clears the claim, `result_summary` and `cancel_reason`, and lands in `needs_approval` when the handoff requires approval and was never approved (otherwise `open`).
- Every transition appends to the `handoff_events` audit log: `created`, `claimed`, `approval_requested`, `approved` / `rejected`, `completed`, `updated`, `canceled`, `reopened`.

## HTTP API (when you run `agent-handoff serve`)

| Method & path | Description |
|---|---|
| `POST /mcp` | Streamable HTTP MCP endpoint (JSON-RPC 2.0; single messages or batches). Notifications → `202` empty body. |
| `GET /health` | `{"status":"ok","service":"agent-handoff-board","version":...,"time":...}` (never requires the token). `HEAD /health` works too. |
| `GET /api/handoffs` | List; query: `board_id` (or `board`, `*` = all), `status` (repeatable or comma separated), `agent`, `priority`, `search`, `limit` |
| `POST /api/handoffs` | Create a handoff (same fields as `post_handoff` except `handoff_id`) → `201 {"handoff": {...}}` |
| `GET /api/handoffs/{id}` | `{"handoff": {...}, "events": [...]}` |
| `GET /api/handoffs/{id}/events` | `{"handoff_id": "...", "events": [...]}` |
| `POST /api/handoffs/{id}/claim` | body `{"agent": "..."}` → `200 {"handoff": {...}}`; conflict → `409` |
| `POST /api/handoffs/{id}/request-approval` | body `{"agent": "...", "decision_prompt": "..."}` |
| `POST /api/handoffs/{id}/approve` | body `{"decision": "approved"\|"rejected", "decided_by": "human", "note": "..."}` |
| `POST /api/handoffs/{id}/complete` | body `{"agent": "...", "result_summary": "..."}` |
| `POST /api/handoffs/{id}/update` | body with any of `agent`, `title`, `summary`, `priority`, `to_agent`, `payload`, `decision_prompt` |
| `POST /api/handoffs/{id}/cancel` | body `{"agent": "...", "note": "..."}` (both optional; `agent` must be the claimer if in progress) |
| `POST /api/handoffs/{id}/reopen` | body `{"agent": "...", "note": "..."}` (both optional) |
| `GET /api/brief?board_id=default&recent_limit=5` | The same briefing object as the `board_brief` tool (`recent_limit` 0-100, default 5) |
| `GET /api/boards` | All boards with counts |

Errors are JSON: `{"error": {"code": "...", "message": "...", ...details}}` with status `400` (validation), `403` (wrong agent / forbidden origin), `404` (not found), `409` (claim conflict / invalid transition), `401` (missing or wrong token), `405` (an unsupported HTTP method such as PUT/PATCH/DELETE, with an `Allow: GET, POST, OPTIONS` header). `HEAD` mirrors `GET` without the body. Responses (and CORS preflights) for an allowed browser `Origin` include `Access-Control-Allow-Origin`.

```bash
# Post over REST
curl -s -X POST http://127.0.0.1:8765/api/handoffs \
  -H 'Content-Type: application/json' \
  -d '{"title": "Check the backup", "from_agent": "muse", "priority": "high"}'

# Claim it
curl -s -X POST http://127.0.0.1:8765/api/handoffs/<id>/claim \
  -H 'Content-Type: application/json' -d '{"agent": "pickle"}'

# MCP over HTTP (one JSON-RPC request)
curl -s -X POST http://127.0.0.1:8765/mcp \
  -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"board_brief","arguments":{}}}'
```

## CLI reference

```
agent-handoff [--db PATH] [--board BOARD_ID] <command> [options]
```

| Command | What it does |
|---|---|
| `post --title T [--summary S] [--from-agent A] [--to-agent A] [--priority low\|normal\|high] [--payload JSON] [--requires-approval] [--decision-prompt P] [--json]` | Post a handoff |
| `list [--status S]... [--agent A] [--priority P] [--search TEXT] [--limit N] [--json]` | List handoffs (queue order). `--status` is repeatable or comma separated; `active` / `all` allowed. `--search` matches title/summary text |
| `show <handoff_id> [--json]` | Show one handoff with its audit events |
| `claim <handoff_id> --agent A [--json]` | Atomically claim an open handoff |
| `request-approval <handoff_id> --agent A --prompt P [--json]` | Ask the human a question; moves to `needs_approval` |
| `approve <handoff_id> --decision approved\|rejected [--by NAME] [--note TEXT] [--json]` | Record the human decision |
| `complete <handoff_id> --agent A [--summary TEXT] [--json]` | Complete a claimed handoff |
| `update <handoff_id> [--agent A] [--title T] [--summary S] [--priority P] [--to-agent A] [--payload JSON] [--decision-prompt P] [--json]` | Edit an active handoff (at least one field) |
| `cancel <handoff_id> [--agent A] [--note TEXT] [--json]` | Cancel an active handoff; `--note` is stored as `cancel_reason` |
| `reopen <handoff_id> [--agent A] [--note TEXT] [--json]` | Reopen a `done` or `canceled` handoff |
| `brief [--recent-limit N] [--json]` | Board briefing (pending approvals first; `--recent-limit` 0-100, default 5) |
| `boards [--json]` | List boards with per-status counts |
| `mcp [--stdio]` | Run the stdio MCP server on stdin/stdout |
| `serve [--host 127.0.0.1] [--port 8765] [--token T] [--allow-origin O]... [--quiet]` | Run the Streamable HTTP MCP server + REST API |

Exit codes: `0` success, `1` domain error (message on stderr as `error [code]: ...`), `2` usage error. `--db` and `--board` may be given before or after the subcommand.

## Environment variables

| Variable | Used for | Default |
|---|---|---|
| `AGENT_HANDOFF_DB` | SQLite database path | `~/.agent-handoff-board/board.db` |
| `AGENT_HANDOFF_BOARD` | Default board id for CLI commands | `default` |
| `AGENT_HANDOFF_TOKEN` | Bearer token for `serve` (same as `--token`) | none |

## Data model

`handoffs`:

| Field | Notes |
|---|---|
| `id` | 12-char lowercase hex |
| `board_id` | default `default` |
| `title`, `summary` | title required (≤ 200 chars) |
| `from_agent`, `to_agent` | free-form agent names; `to_agent` empty/`*`/`any` = anyone |
| `status` | `open`, `in_progress`, `needs_approval`, `done`, `canceled` |
| `priority` | `low`, `normal`, `high` |
| `payload` | JSON object (stored as JSON text) |
| `decision_prompt` | question shown to the human when approval is needed |
| `decision_result` | JSON object `{"decision", "decided_by", "note", "decided_at"}` once decided |
| `cancel_reason` | note passed to `cancel_handoff` (null unless canceled with a reason) |
| `result_summary` | what the completing agent reports |
| `claimed_by`, `claimed_at` | who claimed it and when |
| `requires_approval`, `decided_by` | approval metadata |
| `created_at`, `updated_at` | UTC ISO-8601 timestamps (`...Z`) |

`handoff_events`: `id`, `handoff_id`, `board_id`, `event`, `from_status`, `to_status`, `agent`, `note`, `data` (JSON), `created_at`.

`boards`: `board_id`, `title`, `created_at` (boards are created automatically on first post).

## Security notes

- **Local-first.** `serve` binds `127.0.0.1` by default and makes no outbound network calls. Nothing is sent anywhere; there is no telemetry.
- **Tokens.** Pass `--token` (or `$AGENT_HANDOFF_TOKEN`) when the server is reachable by anything beyond your own machine — especially behind a tunnel. Clients send `Authorization: Bearer <token>` (or `X-API-Key: <token>`). `/health` stays open.
- **Origin check.** Requests that carry a browser `Origin` header are only accepted from `localhost` / `127.0.0.1` / `::1` unless you list the origin with `--allow-origin https://app.example` (or `--allow-origin '*'`, not recommended). Requests without an `Origin` (normal MCP clients, curl) are allowed.
- **Don't put secrets on the board.** Handoffs and payloads are plain text in the SQLite file; treat the board like a shared note.
- `*.db` files are git-ignored.

## Portable agent skill

[`skills/agent-handoff-board/SKILL.md`](skills/agent-handoff-board/SKILL.md) is a self-contained skill you can drop into any agent that supports skills / custom instructions. It explains the etiquette: check `board_brief` first, claim before acting, never start `needs_approval` work, always complete with a useful `result_summary`.

## Development

```bash
pip install -e ".[test]"
python3 -m pytest
```

The test-suite covers the store (CRUD, atomic claim race with threads, approval gate, update/cancel/reopen, text search, audit log, filtering, brief limits, WAL, v0.1.0 schema migration, SQL-injection safety), the MCP tool layer, the JSON-RPC protocol, the real stdio subprocess transport, the live HTTP server (`/mcp`, `/health`, REST, auth, Origin checks, CORS, HEAD/405, SSE framing) and every CLI subcommand.

```
src/agent_handoff_board/
  store.py        SQLite store, validation, state machine, briefing
  mcp_server.py   MCP tools, JSON-RPC dispatcher, stdio + Streamable HTTP + REST
  cli.py          argparse CLI
  errors.py       domain error types
skills/agent-handoff-board/SKILL.md
tests/
```

## License

MIT © 2026 bhccy
