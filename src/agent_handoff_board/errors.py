"""Error types for agent-handoff-board.

Every domain error carries a stable machine-readable ``code`` and optional
contextual ``details`` so MCP clients, REST callers and the CLI can all
react to the same failure in the same way.
"""

from __future__ import annotations

from typing import Any


class HandoffError(Exception):
    """Base class for all board errors."""

    code: str = "error"

    def __init__(self, message: str, **details: Any) -> None:
        super().__init__(message)
        self.message = message
        self.details: dict[str, Any] = {k: v for k, v in details.items() if v is not None}

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, **self.details}

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.message


class ValidationError(HandoffError):
    """Raised when an argument is missing, malformed or out of range."""

    code = "validation_error"


class HandoffNotFound(HandoffError):
    """Raised when a handoff id (or unique id prefix) does not exist."""

    code = "not_found"


class AmbiguousId(HandoffError):
    """Raised when a short id prefix matches more than one handoff."""

    code = "ambiguous_id"


class InvalidTransition(HandoffError):
    """Raised when a status change is not allowed from the current status."""

    code = "invalid_transition"


class ClaimConflict(HandoffError):
    """Raised when an agent cannot claim a handoff.

    ``details['reason']`` is one of ``already_claimed``, ``approval_required``,
    ``assigned_to_other`` or ``not_open``.
    """

    code = "claim_conflict"


class AuthorizationError(HandoffError):
    """Raised when an agent acts on a handoff it does not own."""

    code = "forbidden"
