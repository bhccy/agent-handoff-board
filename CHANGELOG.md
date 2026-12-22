# Changelog

All notable changes to this project are documented here.

## [0.2.0] - 2026-12-22

### Added

- `update_handoff` (MCP tool, `POST /api/handoffs/{id}/update`, `agent-handoff update`): edit `title`, `summary`, `priority`, `to_agent`, `payload` or `decision_prompt` of an `open`, `in_progress` or `needs_approval` handoff. A claimed handoff can only be edited by its claimer (pass `agent`); closed handoffs must be reopened first. Writes an `updated` audit event listing the changed fields.
- `cancel_handoff` (MCP tool, `POST /api/handoffs/{id}/cancel`, `agent-handoff cancel`): cancel an `open`, `in_progress` or `needs_approval` handoff with an optional `note` stored as the new `cancel_reason` field. A claimed handoff can only be canceled by its claimer. Writes a `canceled` audit event.
- `reopen_handoff` (MCP tool, `POST /api/handoffs/{id}/reopen`, `agent-handoff reopen`): reopen a `done` or `canceled` handoff, clearing the claim, result summary and cancel reason. A handoff that requires approval and was never approved returns to `needs_approval` so a human decides again; otherwise it returns to `open`. Writes a `reopened` audit event.
- `search` filter on `list_handoffs`, `GET /api/handoffs?search=` and `agent-handoff list --search`: case-insensitive substring match on title and summary (`%`, `_` and `\` are matched literally).
- `recent_limit` option on `board_brief`, `GET /api/brief?recent_limit=` and `agent-handoff brief --recent-limit` (0-100, default 5).
- `cancel_reason` column on `handoffs` with an automatic in-place migration for databases created by 0.1.0.
- JSON 405 responses (`method_not_allowed`, with `Allow`) for unsupported HTTP methods, `HEAD` support, and CORS headers (`Access-Control-Allow-Origin` / `Access-Control-Allow-Headers`) on responses and preflight for allowed origins.

### Changed

- `agent-handoff show` prints `cancel_reason` when present.
- `board_brief` validates `recent_limit` (integer 0-100) instead of accepting any value.

### Fixed

- `board_brief` orders `recently_completed` by completion order when two handoffs share the same millisecond `updated_at` (previously the random handoff id decided the order).
- Unsupported HTTP methods (PUT, PATCH, DELETE) and HEAD requests no longer fall through to the standard library's HTML `501` page.
- Browser callers on an allowed origin can now pass the CORS preflight for `Authorization` / `X-API-Key` headers and read the response.

## [0.1.0] - 2026-12-18

### Added

- SQLite-backed `HandoffStore` (WAL mode, parameterized queries) with boards, handoffs and a `handoff_events` audit log.
- Atomic `claim_handoff` (single guarded `UPDATE ... WHERE status = 'open'` inside `BEGIN IMMEDIATE`).
- Approval gate: `needs_approval` status, `decision_prompt`, `decision_result`, `request_approval`.
- MCP server with stdio and Streamable HTTP transports (`POST /mcp`, `GET /health`).
- MCP tools: `board_brief`, `post_handoff`, `list_handoffs`, `claim_handoff`, `request_approval`, `approve_handoff`, `complete_handoff`.
- JSON REST API: `/api/handoffs`, `/api/handoffs/{id}`, `/claim`, `/request-approval`, `/approve`, `/complete`, `/api/brief`, `/api/boards`.
- `agent-handoff` CLI: `post`, `list`, `show`, `claim`, `request-approval`, `approve`, `complete`, `brief`, `boards`, `mcp`, `serve`.
- Optional bearer-token authentication and Origin validation for browser callers.
- Portable agent skill at `skills/agent-handoff-board/SKILL.md`.
- English and Korean documentation, MIT license, pytest suite.
