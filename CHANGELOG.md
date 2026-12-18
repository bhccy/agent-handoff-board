# Changelog

All notable changes to this project are documented here.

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
