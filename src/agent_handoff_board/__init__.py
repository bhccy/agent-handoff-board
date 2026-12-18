"""agent-handoff-board — a shared task, handoff and approval board for multi-agent apps.

One small SQLite board that several AI assistants (Claude Duet, Muse, Pickle,
Vooy, NAVER Bird, Claude Code, ...) can read and write through MCP (stdio or
Streamable HTTP), a JSON REST API, or the ``agent-handoff`` CLI.

Public API::

    from agent_handoff_board import HandoffStore

    store = HandoffStore("board.db")
    h = store.post_handoff(title="Publish release notes", from_agent="muse")
    store.claim_handoff(h["id"], "claude-code")
    store.complete_handoff(h["id"], "claude-code", result_summary="Done: ...")
"""

from __future__ import annotations

from .errors import (
    AmbiguousId,
    AuthorizationError,
    ClaimConflict,
    HandoffError,
    HandoffNotFound,
    InvalidTransition,
    ValidationError,
)
from .store import (
    ACTIONABLE_STATUSES,
    DEFAULT_BOARD,
    PRIORITIES,
    STATUSES,
    HandoffStore,
    render_brief_text,
)

__version__ = "0.1.0"

__all__ = [
    "ACTIONABLE_STATUSES",
    "DEFAULT_BOARD",
    "PRIORITIES",
    "STATUSES",
    "__version__",
    "AmbiguousId",
    "AuthorizationError",
    "ClaimConflict",
    "HandoffError",
    "HandoffNotFound",
    "HandoffStore",
    "InvalidTransition",
    "ValidationError",
    "render_brief_text",
]
