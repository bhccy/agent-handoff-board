"""SQLite-backed store for the shared agent handoff & approval board.

Design notes
------------
* Zero external dependencies: only the Python standard library.
* WAL mode + ``BEGIN IMMEDIATE`` transactions so several agent processes
  (MCP stdio servers, an HTTP server, the CLI) can share one database file.
* ``claim_handoff`` is a single atomic UPDATE guarded by ``status = 'open'``,
  so two agents racing for the same item can never both win.
* Every state transition appends a row to ``handoff_events`` (audit log).
* All SQL uses bound parameters; user text is never interpolated.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import uuid
from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .errors import (
    AmbiguousId,
    AuthorizationError,
    ClaimConflict,
    HandoffError,
    HandoffNotFound,
    InvalidTransition,
    ValidationError,
)

__all__ = [
    "ACTIONABLE_STATUSES",
    "DEFAULT_BOARD",
    "PRIORITIES",
    "STATUSES",
    "HandoffStore",
    "render_brief_text",
]

DEFAULT_BOARD = "default"

STATUSES: tuple[str, ...] = ("open", "in_progress", "needs_approval", "done", "canceled")
ACTIONABLE_STATUSES: tuple[str, ...] = ("open", "in_progress", "needs_approval")
CLOSED_STATUSES: tuple[str, ...] = ("done", "canceled")
PRIORITIES: tuple[str, ...] = ("low", "normal", "high")

_DECISION_APPROVED = frozenset({"approved", "approve", "yes", "true", "ok", "allow"})
_DECISION_REJECTED = frozenset({"rejected", "reject", "no", "false", "deny", "denied"})

# to_agent values that mean "anyone may claim this"
_UNASSIGNED = frozenset({"", "*", "any"})

_HEX = frozenset("0123456789abcdef")
_BOARD_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

_ID_LEN = 12
_TITLE_MAX = 200
_SUMMARY_MAX = 8000
_PROMPT_MAX = 2000
_AGENT_MAX = 80
_NOTE_MAX = 2000

_STATUS_RANK_SQL = (
    "CASE status WHEN 'open' THEN 0 WHEN 'in_progress' THEN 1 "
    "WHEN 'needs_approval' THEN 2 WHEN 'done' THEN 3 ELSE 4 END"
)
_PRIORITY_RANK_SQL = (
    "CASE priority WHEN 'high' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END"
)
_QUEUE_ORDER_SQL = f"{_STATUS_RANK_SQL}, {_PRIORITY_RANK_SQL}, created_at ASC, id ASC"

_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS boards (
        board_id   TEXT PRIMARY KEY,
        title      TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS handoffs (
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
        cancel_reason     TEXT,
        result_summary    TEXT,
        claimed_by        TEXT,
        claimed_at        TEXT,
        requires_approval INTEGER NOT NULL DEFAULT 0,
        decided_by        TEXT,
        created_at        TEXT NOT NULL,
        updated_at        TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS handoff_events (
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
    """,
    "CREATE INDEX IF NOT EXISTS idx_handoffs_board_status ON handoffs(board_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_handoffs_board_created ON handoffs(board_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_events_handoff ON handoff_events(handoff_id, id)",
)

# Columns added after 0.1.0. Applied with ``ALTER TABLE`` when an older
# database file is opened, so existing boards keep working after an upgrade.
_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("cancel_reason", "ALTER TABLE handoffs ADD COLUMN cancel_reason TEXT"),
)

_HANDOFF_COLUMNS = (
    "id, board_id, title, summary, from_agent, to_agent, status, priority, payload, "
    "decision_prompt, decision_result, cancel_reason, result_summary, claimed_by, claimed_at, "
    "requires_approval, decided_by, created_at, updated_at"
)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _utc_now() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def default_db_path() -> str:
    """Default database location, honouring ``$AGENT_HANDOFF_DB``."""

    env = os.environ.get("AGENT_HANDOFF_DB")
    if env:
        return env
    return str(Path.home() / ".agent-handoff-board" / "board.db")


def normalize_board_id(board_id: Any, *, required: bool = False) -> str:
    if board_id is None:
        if required:
            raise ValidationError("board_id is required")
        return DEFAULT_BOARD
    if not isinstance(board_id, str):
        raise ValidationError("board_id must be a string")
    value = board_id.strip()
    if not value:
        if required:
            raise ValidationError("board_id is required")
        return DEFAULT_BOARD
    if not _BOARD_RE.match(value):
        raise ValidationError(
            "board_id must be 1-64 characters of letters, digits, '.', '_' or '-' "
            "and start with a letter or digit",
            board_id=value,
        )
    return value


def _clean_text(
    value: Any,
    field: str,
    *,
    required: bool = False,
    max_len: int = _SUMMARY_MAX,
    default: str | None = "",
) -> str | None:
    if value is None:
        if required:
            raise ValidationError(f"{field} is required", field=field)
        return default
    if not isinstance(value, str):
        raise ValidationError(f"{field} must be a string", field=field)
    text = value.strip()
    if required and not text:
        raise ValidationError(f"{field} is required", field=field)
    if len(text) > max_len:
        raise ValidationError(
            f"{field} is too long ({len(text)} > {max_len} characters)", field=field
        )
    return text


def _clean_agent(value: Any, field: str, *, required: bool = True) -> str:
    if value is None:
        if required:
            raise ValidationError(f"{field} is required", field=field)
        return ""
    if not isinstance(value, str):
        raise ValidationError(f"{field} must be a string", field=field)
    text = value.strip()
    if required and not text:
        raise ValidationError(f"{field} is required", field=field)
    if len(text) > _AGENT_MAX:
        raise ValidationError(f"{field} is too long (max {_AGENT_MAX} characters)", field=field)
    return text


def _clean_priority(value: Any) -> str:
    if value is None:
        return "normal"
    if not isinstance(value, str):
        raise ValidationError("priority must be one of: low, normal, high")
    text = value.strip().lower()
    if not text:
        return "normal"
    if text not in PRIORITIES:
        raise ValidationError(
            f"priority must be one of: {', '.join(PRIORITIES)}", priority=value
        )
    return text


def _normalize_decision(decision: Any) -> str:
    if not isinstance(decision, str) or not decision.strip():
        raise ValidationError('decision must be "approved" or "rejected"')
    key = decision.strip().lower()
    if key in _DECISION_APPROVED:
        return "approved"
    if key in _DECISION_REJECTED:
        return "rejected"
    raise ValidationError('decision must be "approved" or "rejected"', decision=decision)


def _normalize_status_filter(status: Any) -> list[str] | None:
    """Return a list of statuses to match, or ``None`` for 'all'."""

    if status is None:
        return None
    if isinstance(status, str):
        raw_items: Iterable[Any] = [part for part in status.split(",")]
    elif isinstance(status, Iterable) and not isinstance(status, (bytes, Mapping)):
        raw_items = status
    else:
        raise ValidationError("status filter must be a string or a list of strings")

    wanted: list[str] = []
    for item in raw_items:
        if item is None:
            continue
        if not isinstance(item, str):
            raise ValidationError("status filter values must be strings")
        key = item.strip().lower()
        if not key:
            continue
        if key in ("all", "*", "any"):
            return None
        if key == "active":
            for s in ACTIONABLE_STATUSES:
                if s not in wanted:
                    wanted.append(s)
            continue
        if key not in STATUSES:
            raise ValidationError(
                f"unknown status '{item}'; valid: {', '.join(STATUSES)}, active, all",
                status=item,
            )
        if key not in wanted:
            wanted.append(key)
    if not wanted:
        return None
    return wanted


def _is_unassigned(to_agent: str | None) -> bool:
    return (to_agent or "").strip().lower() in _UNASSIGNED


def _escape_like(text: str) -> str:
    """Escape ``%``, ``_`` and the escape character itself for LIKE."""

    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _row_to_handoff(row: sqlite3.Row) -> dict[str, Any]:
    payload_raw = row["payload"]
    try:
        payload = json.loads(payload_raw) if payload_raw else {}
    except (TypeError, ValueError):  # pragma: no cover - defensive
        payload = {}
    decision_raw = row["decision_result"]
    if decision_raw:
        try:
            decision_result: Any = json.loads(decision_raw)
        except (TypeError, ValueError):
            decision_result = {"decision": decision_raw}
    else:
        decision_result = None
    return {
        "id": row["id"],
        "board_id": row["board_id"],
        "title": row["title"],
        "summary": row["summary"],
        "from_agent": row["from_agent"],
        "to_agent": row["to_agent"],
        "status": row["status"],
        "priority": row["priority"],
        "payload": payload,
        "decision_prompt": row["decision_prompt"],
        "decision_result": decision_result,
        "cancel_reason": row["cancel_reason"],
        "result_summary": row["result_summary"],
        "claimed_by": row["claimed_by"],
        "claimed_at": row["claimed_at"],
        "requires_approval": bool(row["requires_approval"]),
        "decided_by": row["decided_by"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _row_to_event(row: sqlite3.Row) -> dict[str, Any]:
    data_raw = row["data"]
    if data_raw:
        try:
            data: Any = json.loads(data_raw)
        except (TypeError, ValueError):  # pragma: no cover - defensive
            data = None
    else:
        data = None
    return {
        "id": row["id"],
        "handoff_id": row["handoff_id"],
        "board_id": row["board_id"],
        "event": row["event"],
        "from_status": row["from_status"],
        "to_status": row["to_status"],
        "agent": row["agent"],
        "note": row["note"],
        "data": data,
        "created_at": row["created_at"],
    }


def _claim_conflict(row: sqlite3.Row) -> ClaimConflict:
    hid = row["id"]
    status = row["status"]
    if status == "needs_approval":
        return ClaimConflict(
            f"handoff {hid} is waiting for human approval and cannot be claimed yet",
            handoff_id=hid,
            reason="approval_required",
            current_status=status,
            claimed_by=row["claimed_by"],
            decision_prompt=row["decision_prompt"],
        )
    if status == "open":  # lost an atomic race
        return ClaimConflict(
            f"handoff {hid} was claimed by another agent first",
            handoff_id=hid,
            reason="already_claimed",
            current_status="in_progress",
            claimed_by=row["claimed_by"],
        )
    if status == "in_progress":
        return ClaimConflict(
            f"handoff {hid} is already in progress (claimed by {row['claimed_by'] or 'another agent'})",
            handoff_id=hid,
            reason="already_claimed",
            current_status=status,
            claimed_by=row["claimed_by"],
        )
    return ClaimConflict(
        f"handoff {hid} is {status} and can no longer be claimed",
        handoff_id=hid,
        reason="not_open",
        current_status=status,
        claimed_by=row["claimed_by"],
    )


# ---------------------------------------------------------------------------
# store
# ---------------------------------------------------------------------------


class HandoffStore:
    """SQLite-backed handoff board store.

    ``path`` may be a file path (created with its parent directories if
    needed) or ``":memory:"`` for an ephemeral in-process board.
    """

    def __init__(self, path: str | os.PathLike[str] | None = None, *, timeout: float = 5.0) -> None:
        self.path = str(path) if path is not None else default_db_path()
        self.timeout = timeout
        self._is_memory = self.path == ":memory:" or self.path.startswith("file::memory:")
        self._lock = threading.RLock()
        self._shared: sqlite3.Connection | None = None

        if self._is_memory:
            self._shared = self._open_connection()
        else:
            parent = Path(self.path).expanduser().parent
            if str(parent) not in ("", "."):
                parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    # -- connection management ------------------------------------------------

    def _open_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self.path,
            timeout=self.timeout,
            isolation_level=None,  # autocommit; we manage transactions explicitly
            check_same_thread=not self._is_memory,
        )
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {int(self.timeout * 1000)}")
        conn.execute("PRAGMA foreign_keys = ON")
        if not self._is_memory:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
        return conn

    @contextmanager
    def _connection(self):
        if self._shared is not None:
            with self._lock:
                yield self._shared
            return
        conn = self._open_connection()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _transaction(self):
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:  # pragma: no cover - defensive
                    pass
                raise
            else:
                conn.execute("COMMIT")

    def close(self) -> None:
        """Close the shared connection (only used for in-memory boards)."""

        if self._shared is not None:
            with self._lock:
                self._shared.close()
                self._shared = None

    def _init_schema(self) -> None:
        with self._transaction() as conn:
            for statement in _SCHEMA_STATEMENTS:
                conn.execute(statement)
            columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(handoffs)").fetchall()
            }
            for column, statement in _MIGRATIONS:
                if column not in columns:
                    conn.execute(statement)
            conn.execute(
                "INSERT OR IGNORE INTO boards (board_id, title, created_at) VALUES (?, ?, ?)",
                (DEFAULT_BOARD, "", _utc_now()),
            )

    # -- internal helpers -----------------------------------------------------

    @staticmethod
    def _ensure_board(conn: sqlite3.Connection, board_id: str, now: str) -> None:
        conn.execute(
            "INSERT OR IGNORE INTO boards (board_id, title, created_at) VALUES (?, '', ?)",
            (board_id, now),
        )

    @staticmethod
    def _resolve_row(conn: sqlite3.Connection, handoff_id: Any) -> sqlite3.Row:
        if not isinstance(handoff_id, str) or not handoff_id.strip():
            raise ValidationError("handoff_id is required", field="handoff_id")
        hid = handoff_id.strip()
        row = conn.execute(
            f"SELECT {_HANDOFF_COLUMNS} FROM handoffs WHERE id = ?", (hid,)
        ).fetchone()
        if row is not None:
            return row
        lowered = hid.lower()
        if len(lowered) >= 3 and all(ch in _HEX for ch in lowered):
            rows = conn.execute(
                f"SELECT {_HANDOFF_COLUMNS} FROM handoffs WHERE id LIKE ? ORDER BY id LIMIT 3",
                (lowered + "%",),
            ).fetchall()
            if len(rows) == 1:
                return rows[0]
            if len(rows) > 1:
                raise AmbiguousId(
                    f"handoff id prefix '{hid}' matches more than one handoff; use more characters",
                    handoff_id=hid,
                    matches=[r["id"] for r in rows],
                )
        raise HandoffNotFound(f"handoff '{hid}' not found", handoff_id=hid)

    @staticmethod
    def _add_event(
        conn: sqlite3.Connection,
        *,
        handoff_id: str,
        board_id: str,
        event: str,
        from_status: str | None,
        to_status: str | None,
        agent: str | None,
        note: str | None,
        now: str,
        data: Mapping[str, Any] | None = None,
    ) -> None:
        conn.execute(
            "INSERT INTO handoff_events "
            "(handoff_id, board_id, event, from_status, to_status, agent, note, data, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                handoff_id,
                board_id,
                event,
                from_status,
                to_status,
                agent,
                note,
                json.dumps(data, ensure_ascii=False) if data is not None else None,
                now,
            ),
        )

    @staticmethod
    def _new_id(conn: sqlite3.Connection) -> str:
        for _ in range(10):
            candidate = uuid.uuid4().hex[:_ID_LEN]
            exists = conn.execute(
                "SELECT 1 FROM handoffs WHERE id = ?", (candidate,)
            ).fetchone()
            if exists is None:
                return candidate
        raise HandoffError("could not allocate a unique handoff id")  # pragma: no cover

    # -- boards ---------------------------------------------------------------

    def create_board(self, board_id: str, title: str = "") -> dict[str, Any]:
        board_id = normalize_board_id(board_id, required=True)
        title_text = _clean_text(title, "title", required=False, max_len=_TITLE_MAX) or ""
        now = _utc_now()
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT board_id, title, created_at FROM boards WHERE board_id = ?", (board_id,)
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO boards (board_id, title, created_at) VALUES (?, ?, ?)",
                    (board_id, title_text, now),
                )
            elif title_text:
                conn.execute(
                    "UPDATE boards SET title = ? WHERE board_id = ?", (title_text, board_id)
                )
            row = conn.execute(
                "SELECT board_id, title, created_at FROM boards WHERE board_id = ?", (board_id,)
            ).fetchone()
        return {"board_id": row["board_id"], "title": row["title"], "created_at": row["created_at"]}

    def list_boards(self) -> list[dict[str, Any]]:
        with self._connection() as conn:
            boards = conn.execute(
                "SELECT board_id, title, created_at FROM boards ORDER BY board_id"
            ).fetchall()
            counts_rows = conn.execute(
                "SELECT board_id, status, COUNT(*) AS n FROM handoffs GROUP BY board_id, status"
            ).fetchall()
        counts: dict[str, dict[str, int]] = {}
        for r in counts_rows:
            entry = counts.setdefault(r["board_id"], {s: 0 for s in STATUSES})
            entry[r["status"]] = r["n"]
        result: list[dict[str, Any]] = []
        for b in boards:
            c = counts.get(b["board_id"], {s: 0 for s in STATUSES})
            result.append(
                {
                    "board_id": b["board_id"],
                    "title": b["title"],
                    "created_at": b["created_at"],
                    "counts": {**c, "total": sum(c.values())},
                }
            )
        return result

    # -- create / read --------------------------------------------------------

    def post_handoff(
        self,
        *,
        title: str,
        summary: str = "",
        from_agent: str = "",
        to_agent: str = "",
        board_id: str = DEFAULT_BOARD,
        priority: str = "normal",
        payload: Mapping[str, Any] | None = None,
        requires_approval: bool = False,
        decision_prompt: str | None = None,
    ) -> dict[str, Any]:
        title_text = _clean_text(title, "title", required=True, max_len=_TITLE_MAX)
        assert title_text is not None
        summary_text = _clean_text(summary, "summary", required=False, max_len=_SUMMARY_MAX) or ""
        from_text = _clean_agent(from_agent, "from_agent", required=False)
        to_text = _clean_agent(to_agent, "to_agent", required=False)
        board = normalize_board_id(board_id)
        priority_text = _clean_priority(priority)

        if payload is None:
            payload_obj: dict[str, Any] = {}
        elif isinstance(payload, Mapping):
            payload_obj = dict(payload)
        else:
            raise ValidationError("payload must be a JSON object (dictionary)", field="payload")
        try:
            payload_json = json.dumps(payload_obj, ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            raise ValidationError(
                f"payload is not JSON-serialisable: {exc}", field="payload"
            ) from exc

        if not isinstance(requires_approval, bool):
            raise ValidationError("requires_approval must be a boolean", field="requires_approval")

        prompt_text = _clean_text(
            decision_prompt, "decision_prompt", required=False, max_len=_PROMPT_MAX
        )
        if requires_approval and not prompt_text:
            raise ValidationError(
                "decision_prompt is required when requires_approval is true",
                field="decision_prompt",
            )

        initial_status = "needs_approval" if requires_approval else "open"
        now = _utc_now()

        with self._transaction() as conn:
            self._ensure_board(conn, board, now)
            hid = self._new_id(conn)
            conn.execute(
                "INSERT INTO handoffs (id, board_id, title, summary, from_agent, to_agent, "
                "status, priority, payload, decision_prompt, requires_approval, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    hid,
                    board,
                    title_text,
                    summary_text,
                    from_text,
                    to_text,
                    initial_status,
                    priority_text,
                    payload_json,
                    prompt_text or None,
                    1 if requires_approval else 0,
                    now,
                    now,
                ),
            )
            self._add_event(
                conn,
                handoff_id=hid,
                board_id=board,
                event="created",
                from_status=None,
                to_status=initial_status,
                agent=from_text or None,
                note=prompt_text if requires_approval else None,
                now=now,
                data={"priority": priority_text, "to_agent": to_text, "requires_approval": bool(requires_approval)},
            )
            row = conn.execute(
                f"SELECT {_HANDOFF_COLUMNS} FROM handoffs WHERE id = ?", (hid,)
            ).fetchone()
        return _row_to_handoff(row)

    def get_handoff(self, handoff_id: str, *, include_events: bool = False) -> dict[str, Any]:
        with self._connection() as conn:
            row = self._resolve_row(conn, handoff_id)
            handoff = _row_to_handoff(row)
            if include_events:
                events = conn.execute(
                    "SELECT * FROM handoff_events WHERE handoff_id = ? ORDER BY id ASC",
                    (handoff["id"],),
                ).fetchall()
                handoff["events"] = [_row_to_event(e) for e in events]
        return handoff

    def get_events(self, handoff_id: str) -> list[dict[str, Any]]:
        with self._connection() as conn:
            row = self._resolve_row(conn, handoff_id)
            events = conn.execute(
                "SELECT * FROM handoff_events WHERE handoff_id = ? ORDER BY id ASC",
                (row["id"],),
            ).fetchall()
        return [_row_to_event(e) for e in events]

    def list_handoffs(
        self,
        board_id: str | None = DEFAULT_BOARD,
        *,
        status: str | Iterable[str] | None = None,
        agent: str | None = None,
        priority: str | None = None,
        search: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []

        if board_id is not None and (
            not isinstance(board_id, str) or board_id.strip().lower() not in ("*", "all", "")
        ):
            where.append("board_id = ?")
            params.append(normalize_board_id(board_id))
        elif isinstance(board_id, str) and board_id.strip().lower() in ("*", "all", ""):
            pass  # all boards

        statuses = _normalize_status_filter(status)
        if statuses is not None:
            where.append(f"status IN ({','.join('?' for _ in statuses)})")
            params.extend(statuses)

        if agent is not None:
            agent_text = _clean_agent(agent, "agent", required=True)
            where.append(
                "(lower(from_agent) = lower(?) OR lower(to_agent) = lower(?) "
                "OR lower(coalesce(claimed_by, '')) = lower(?))"
            )
            params.extend([agent_text, agent_text, agent_text])

        if priority is not None:
            if not isinstance(priority, str) or priority.strip().lower() not in PRIORITIES:
                raise ValidationError(
                    f"priority must be one of: {', '.join(PRIORITIES)}", priority=priority
                )
            where.append("priority = ?")
            params.append(priority.strip().lower())

        if search is not None:
            if not isinstance(search, str):
                raise ValidationError("search must be a string", field="search")
            needle = search.strip()
            if len(needle) > _TITLE_MAX:
                raise ValidationError(
                    f"search is too long ({len(needle)} > {_TITLE_MAX} characters)", field="search"
                )
            if needle:
                pattern = "%" + _escape_like(needle.lower()) + "%"
                where.append(
                    "(lower(title) LIKE ? ESCAPE '\\' OR lower(summary) LIKE ? ESCAPE '\\')"
                )
                params.extend([pattern, pattern])

        if isinstance(limit, bool) or not isinstance(limit, int):
            raise ValidationError("limit must be an integer", field="limit")
        if limit < 1:
            raise ValidationError("limit must be >= 1", field="limit")
        effective_limit = min(limit, 500)

        sql = f"SELECT {_HANDOFF_COLUMNS} FROM handoffs"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += f" ORDER BY {_QUEUE_ORDER_SQL} LIMIT ?"
        params.append(effective_limit)

        with self._connection() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_row_to_handoff(r) for r in rows]

    # -- state transitions ----------------------------------------------------

    def claim_handoff(self, handoff_id: str, agent: str) -> dict[str, Any]:
        agent_text = _clean_agent(agent, "agent", required=True)
        with self._transaction() as conn:
            row = self._resolve_row(conn, handoff_id)
            hid = row["id"]
            if row["status"] != "open":
                raise _claim_conflict(row)
            if not _is_unassigned(row["to_agent"]) and row["to_agent"].strip().lower() != agent_text.lower():
                raise ClaimConflict(
                    f"handoff {hid} is addressed to '{row['to_agent']}', not '{agent_text}'",
                    handoff_id=hid,
                    reason="assigned_to_other",
                    current_status=row["status"],
                    assigned_to=row["to_agent"],
                )
            now = _utc_now()
            cur = conn.execute(
                "UPDATE handoffs SET status = 'in_progress', claimed_by = ?, claimed_at = ?, "
                "updated_at = ? WHERE id = ? AND status = 'open'",
                (agent_text, now, now, hid),
            )
            if cur.rowcount != 1:  # pragma: no cover - defensive; BEGIN IMMEDIATE serialises writers
                fresh = conn.execute(
                    f"SELECT {_HANDOFF_COLUMNS} FROM handoffs WHERE id = ?", (hid,)
                ).fetchone()
                raise _claim_conflict(fresh)
            self._add_event(
                conn,
                handoff_id=hid,
                board_id=row["board_id"],
                event="claimed",
                from_status="open",
                to_status="in_progress",
                agent=agent_text,
                note=None,
                now=now,
            )
            updated = conn.execute(
                f"SELECT {_HANDOFF_COLUMNS} FROM handoffs WHERE id = ?", (hid,)
            ).fetchone()
        return _row_to_handoff(updated)

    def request_approval(self, handoff_id: str, agent: str, decision_prompt: str) -> dict[str, Any]:
        agent_text = _clean_agent(agent, "agent", required=True)
        prompt_text = _clean_text(
            decision_prompt, "decision_prompt", required=True, max_len=_PROMPT_MAX
        )
        assert prompt_text is not None
        with self._transaction() as conn:
            row = self._resolve_row(conn, handoff_id)
            hid = row["id"]
            status = row["status"]
            if status not in ("open", "in_progress"):
                raise InvalidTransition(
                    f"handoff {hid} is {status}; only open or in_progress handoffs can request approval",
                    handoff_id=hid,
                    current_status=status,
                )
            if status == "in_progress" and (row["claimed_by"] or "").lower() != agent_text.lower():
                raise AuthorizationError(
                    f"handoff {hid} is claimed by '{row['claimed_by']}', not '{agent_text}'",
                    handoff_id=hid,
                    current_status=status,
                    claimed_by=row["claimed_by"],
                )
            now = _utc_now()
            conn.execute(
                "UPDATE handoffs SET status = 'needs_approval', decision_prompt = ?, "
                "requires_approval = 1, updated_at = ? WHERE id = ? AND status = ?",
                (prompt_text, now, hid, status),
            )
            self._add_event(
                conn,
                handoff_id=hid,
                board_id=row["board_id"],
                event="approval_requested",
                from_status=status,
                to_status="needs_approval",
                agent=agent_text,
                note=prompt_text,
                now=now,
            )
            updated = conn.execute(
                f"SELECT {_HANDOFF_COLUMNS} FROM handoffs WHERE id = ?", (hid,)
            ).fetchone()
        return _row_to_handoff(updated)

    def approve_handoff(
        self,
        handoff_id: str,
        decision: str,
        *,
        decided_by: str = "human",
        note: str | None = None,
    ) -> dict[str, Any]:
        normalized = _normalize_decision(decision)
        decider = _clean_agent(decided_by, "decided_by", required=False) or "human"
        note_text = _clean_text(note, "note", required=False, max_len=_NOTE_MAX) or None

        with self._transaction() as conn:
            row = self._resolve_row(conn, handoff_id)
            hid = row["id"]
            if row["status"] != "needs_approval":
                raise InvalidTransition(
                    f"handoff {hid} is {row['status']}; only needs_approval handoffs have a decision to make",
                    handoff_id=hid,
                    current_status=row["status"],
                )
            now = _utc_now()
            if normalized == "approved":
                target_status = "in_progress" if row["claimed_by"] else "open"
            else:
                target_status = "canceled"
            result = {
                "decision": normalized,
                "decided_by": decider,
                "note": note_text,
                "decided_at": now,
            }
            conn.execute(
                "UPDATE handoffs SET status = ?, decision_result = ?, decided_by = ?, "
                "updated_at = ? WHERE id = ? AND status = 'needs_approval'",
                (
                    target_status,
                    json.dumps(result, ensure_ascii=False),
                    decider,
                    now,
                    hid,
                ),
            )
            self._add_event(
                conn,
                handoff_id=hid,
                board_id=row["board_id"],
                event=normalized,  # "approved" or "rejected"
                from_status="needs_approval",
                to_status=target_status,
                agent=decider,
                note=note_text,
                now=now,
                data={"decision": normalized},
            )
            updated = conn.execute(
                f"SELECT {_HANDOFF_COLUMNS} FROM handoffs WHERE id = ?", (hid,)
            ).fetchone()
        return _row_to_handoff(updated)

    # -- editing / cancel / reopen -------------------------------------------

    def update_handoff(
        self,
        handoff_id: str,
        *,
        agent: str | None = None,
        title: str | None = None,
        summary: str | None = None,
        priority: str | None = None,
        to_agent: str | None = None,
        payload: Mapping[str, Any] | None = None,
        decision_prompt: str | None = None,
    ) -> dict[str, Any]:
        """Edit an open, in-progress or needs-approval handoff.

        Only the fields given (not ``None``) are considered. Closed handoffs
        cannot be edited. While a handoff is ``in_progress`` only the claiming
        agent may edit it (``agent`` must be passed and match the claimer).
        """

        if all(
            value is None
            for value in (title, summary, priority, to_agent, payload, decision_prompt)
        ):
            raise ValidationError(
                "no fields to update; provide at least one of: "
                "title, summary, priority, to_agent, payload, decision_prompt"
            )
        agent_text = None
        if agent is not None:
            agent_text = _clean_agent(agent, "agent", required=False) or None

        new_title = (
            _clean_text(title, "title", required=True, max_len=_TITLE_MAX)
            if title is not None
            else None
        )
        new_summary = (
            _clean_text(summary, "summary", required=False, max_len=_SUMMARY_MAX)
            if summary is not None
            else None
        )
        new_priority = _clean_priority(priority) if priority is not None else None
        new_to_agent = (
            _clean_agent(to_agent, "to_agent", required=False) if to_agent is not None else None
        )
        new_prompt = (
            _clean_text(decision_prompt, "decision_prompt", required=False, max_len=_PROMPT_MAX)
            if decision_prompt is not None
            else None
        )
        new_payload: dict[str, Any] | None = None
        if payload is not None:
            if not isinstance(payload, Mapping):
                raise ValidationError("payload must be a JSON object (dictionary)", field="payload")
            new_payload = dict(payload)
            try:
                json.dumps(new_payload, ensure_ascii=False)
            except (TypeError, ValueError) as exc:
                raise ValidationError(
                    f"payload is not JSON-serialisable: {exc}", field="payload"
                ) from exc

        with self._transaction() as conn:
            row = self._resolve_row(conn, handoff_id)
            hid = row["id"]
            status = row["status"]
            if status in CLOSED_STATUSES:
                raise InvalidTransition(
                    f"handoff {hid} is {status}; closed handoffs cannot be edited (reopen it first)",
                    handoff_id=hid,
                    current_status=status,
                )
            if status == "in_progress":
                claimer = row["claimed_by"]
                if agent_text is None:
                    raise AuthorizationError(
                        f"handoff {hid} is claimed by '{claimer}'; pass agent='{claimer}' to edit it",
                        handoff_id=hid,
                        current_status=status,
                        claimed_by=claimer,
                    )
                if claimer and claimer.lower() != agent_text.lower():
                    raise AuthorizationError(
                        f"handoff {hid} is claimed by '{claimer}', not '{agent_text}'",
                        handoff_id=hid,
                        current_status=status,
                        claimed_by=claimer,
                    )

            changes: dict[str, Any] = {}
            if new_title is not None and new_title != row["title"]:
                changes["title"] = new_title
            if new_summary is not None and new_summary != row["summary"]:
                changes["summary"] = new_summary
            if new_priority is not None and new_priority != row["priority"]:
                changes["priority"] = new_priority
            if new_to_agent is not None and new_to_agent != row["to_agent"]:
                changes["to_agent"] = new_to_agent
            if new_payload is not None:
                try:
                    current_payload = json.loads(row["payload"] or "{}")
                except (TypeError, ValueError):  # pragma: no cover - defensive
                    current_payload = {}
                if new_payload != current_payload:
                    changes["payload"] = json.dumps(new_payload, ensure_ascii=False)
            if new_prompt is not None:
                prompt_value = new_prompt or None
                if prompt_value is None and row["requires_approval"]:
                    raise ValidationError(
                        "decision_prompt is required when requires_approval is true",
                        field="decision_prompt",
                    )
                if prompt_value != row["decision_prompt"]:
                    changes["decision_prompt"] = prompt_value

            if not changes:
                return _row_to_handoff(row)

            now = _utc_now()
            assignments = ", ".join(f"{column} = ?" for column in changes)
            conn.execute(
                f"UPDATE handoffs SET {assignments}, updated_at = ? WHERE id = ?",
                (*changes.values(), now, hid),
            )
            fields = sorted(changes)
            self._add_event(
                conn,
                handoff_id=hid,
                board_id=row["board_id"],
                event="updated",
                from_status=status,
                to_status=status,
                agent=agent_text,
                note="updated: " + ", ".join(fields),
                now=now,
                data={"fields": fields},
            )
            updated = conn.execute(
                f"SELECT {_HANDOFF_COLUMNS} FROM handoffs WHERE id = ?", (hid,)
            ).fetchone()
        return _row_to_handoff(updated)

    def cancel_handoff(
        self, handoff_id: str, agent: str = "", *, note: str | None = None
    ) -> dict[str, Any]:
        """Cancel an open, in-progress or needs-approval handoff.

        A claimed (``in_progress``) handoff can only be canceled by its claimer.
        ``note`` is stored as ``cancel_reason``.
        """

        agent_text = _clean_agent(agent, "agent", required=False)
        note_text = _clean_text(note, "note", required=False, max_len=_NOTE_MAX) or None
        with self._transaction() as conn:
            row = self._resolve_row(conn, handoff_id)
            hid = row["id"]
            status = row["status"]
            if status not in ("open", "in_progress", "needs_approval"):
                raise InvalidTransition(
                    f"handoff {hid} is {status}; only open, in_progress or needs_approval "
                    "handoffs can be canceled",
                    handoff_id=hid,
                    current_status=status,
                )
            if status == "in_progress" and row["claimed_by"]:
                claimer = row["claimed_by"]
                if not agent_text or claimer.lower() != agent_text.lower():
                    raise AuthorizationError(
                        f"handoff {hid} is claimed by '{claimer}'; only the claiming agent can "
                        "cancel it",
                        handoff_id=hid,
                        current_status=status,
                        claimed_by=claimer,
                    )
            now = _utc_now()
            conn.execute(
                "UPDATE handoffs SET status = 'canceled', cancel_reason = ?, updated_at = ? "
                "WHERE id = ? AND status = ?",
                (note_text, now, hid, status),
            )
            self._add_event(
                conn,
                handoff_id=hid,
                board_id=row["board_id"],
                event="canceled",
                from_status=status,
                to_status="canceled",
                agent=agent_text or None,
                note=note_text,
                now=now,
            )
            updated = conn.execute(
                f"SELECT {_HANDOFF_COLUMNS} FROM handoffs WHERE id = ?", (hid,)
            ).fetchone()
        return _row_to_handoff(updated)

    def reopen_handoff(
        self, handoff_id: str, agent: str = "", *, note: str | None = None
    ) -> dict[str, Any]:
        """Reopen a ``done`` or ``canceled`` handoff.

        The claim and the recorded result are cleared. A handoff that still has
        an approval gate that was never granted (requires approval and its last
        decision is not ``approved``) returns to ``needs_approval`` so a human
        decides again; everything else returns to ``open``.
        """

        agent_text = _clean_agent(agent, "agent", required=False)
        note_text = _clean_text(note, "note", required=False, max_len=_NOTE_MAX) or None
        with self._transaction() as conn:
            row = self._resolve_row(conn, handoff_id)
            hid = row["id"]
            status = row["status"]
            if status not in CLOSED_STATUSES:
                raise InvalidTransition(
                    f"handoff {hid} is {status}; only done or canceled handoffs can be reopened",
                    handoff_id=hid,
                    current_status=status,
                )
            decision: Any = None
            if row["decision_result"]:
                try:
                    decision = json.loads(row["decision_result"])
                except (TypeError, ValueError):  # pragma: no cover - defensive
                    decision = None
            approved = isinstance(decision, Mapping) and decision.get("decision") == "approved"
            gated = bool(row["requires_approval"]) and not approved
            target_status = "needs_approval" if gated else "open"
            now = _utc_now()
            if gated:
                conn.execute(
                    "UPDATE handoffs SET status = ?, claimed_by = NULL, claimed_at = NULL, "
                    "result_summary = NULL, cancel_reason = NULL, decision_result = NULL, "
                    "decided_by = NULL, updated_at = ? WHERE id = ?",
                    (target_status, now, hid),
                )
            else:
                conn.execute(
                    "UPDATE handoffs SET status = ?, claimed_by = NULL, claimed_at = NULL, "
                    "result_summary = NULL, cancel_reason = NULL, updated_at = ? WHERE id = ?",
                    (target_status, now, hid),
                )
            self._add_event(
                conn,
                handoff_id=hid,
                board_id=row["board_id"],
                event="reopened",
                from_status=status,
                to_status=target_status,
                agent=agent_text or None,
                note=note_text,
                now=now,
                data={"to_status": target_status},
            )
            updated = conn.execute(
                f"SELECT {_HANDOFF_COLUMNS} FROM handoffs WHERE id = ?", (hid,)
            ).fetchone()
        return _row_to_handoff(updated)

    def complete_handoff(
        self, handoff_id: str, agent: str, result_summary: str = ""
    ) -> dict[str, Any]:
        agent_text = _clean_agent(agent, "agent", required=True)
        summary_text = (
            _clean_text(result_summary, "result_summary", required=False, max_len=_SUMMARY_MAX)
            or ""
        )
        with self._transaction() as conn:
            row = self._resolve_row(conn, handoff_id)
            hid = row["id"]
            if row["status"] != "in_progress":
                raise InvalidTransition(
                    f"handoff {hid} is {row['status']}; only claimed (in_progress) handoffs can be completed",
                    handoff_id=hid,
                    current_status=row["status"],
                )
            if (row["claimed_by"] or "").lower() != agent_text.lower():
                raise AuthorizationError(
                    f"handoff {hid} is claimed by '{row['claimed_by']}', not '{agent_text}'",
                    handoff_id=hid,
                    current_status=row["status"],
                    claimed_by=row["claimed_by"],
                )
            now = _utc_now()
            conn.execute(
                "UPDATE handoffs SET status = 'done', result_summary = ?, updated_at = ? "
                "WHERE id = ? AND status = 'in_progress'",
                (summary_text, now, hid),
            )
            self._add_event(
                conn,
                handoff_id=hid,
                board_id=row["board_id"],
                event="completed",
                from_status="in_progress",
                to_status="done",
                agent=agent_text,
                note=summary_text or None,
                now=now,
            )
            updated = conn.execute(
                f"SELECT {_HANDOFF_COLUMNS} FROM handoffs WHERE id = ?", (hid,)
            ).fetchone()
        return _row_to_handoff(updated)

    # -- brief ----------------------------------------------------------------

    def board_brief(self, board_id: str = DEFAULT_BOARD, *, recent_limit: int = 5) -> dict[str, Any]:
        board = normalize_board_id(board_id)
        if isinstance(recent_limit, bool) or not isinstance(recent_limit, int):
            raise ValidationError("recent_limit must be an integer", field="recent_limit")
        if recent_limit < 0 or recent_limit > 100:
            raise ValidationError(
                "recent_limit must be between 0 and 100", field="recent_limit"
            )
        with self._connection() as conn:
            rows = conn.execute(
                f"SELECT {_HANDOFF_COLUMNS} FROM handoffs WHERE board_id = ? "
                f"ORDER BY {_QUEUE_ORDER_SQL}",
                (board,),
            ).fetchall()
            completed_rows = conn.execute(
                "SELECT handoff_id, MAX(id) AS event_id FROM handoff_events "
                "WHERE event = 'completed' GROUP BY handoff_id"
            ).fetchall()
        handoffs = [_row_to_handoff(r) for r in rows]
        completed_event = {r["handoff_id"]: r["event_id"] for r in completed_rows}

        counts = {s: 0 for s in STATUSES}
        for h in handoffs:
            counts[h["status"]] += 1
        counts["total"] = len(handoffs)

        pending = [h for h in handoffs if h["status"] == "needs_approval"]
        open_items = [h for h in handoffs if h["status"] == "open"]
        in_progress = [h for h in handoffs if h["status"] == "in_progress"]
        done_items = [h for h in handoffs if h["status"] == "done"]
        # Newest completion first. The completion event id breaks ties when two
        # handoffs share the same millisecond timestamp, so the order is stable.
        done_items.sort(
            key=lambda h: (h["updated_at"], completed_event.get(h["id"], 0), h["id"]),
            reverse=True,
        )
        recently_completed = done_items[:recent_limit]

        agents: dict[str, dict[str, Any]] = {}
        for h in handoffs:
            names: dict[str, str] = {}
            for key in ("from_agent", "to_agent", "claimed_by"):
                value = (h[key] or "").strip()
                if value and value.lower() not in _UNASSIGNED:
                    names.setdefault(value.lower(), value)
            for lowered, display in names.items():
                entry = agents.get(lowered)
                if entry is None:
                    entry = {"agent": display, **{s: 0 for s in STATUSES}, "total": 0}
                    agents[lowered] = entry
                entry[h["status"]] += 1
                entry["total"] += 1

        brief: dict[str, Any] = {
            "board_id": board,
            "generated_at": _utc_now(),
            "counts": counts,
            "pending_approvals": pending,
            "open": open_items,
            "in_progress": in_progress,
            "recently_completed": recently_completed,
            "agents": sorted(agents.values(), key=lambda a: a["agent"].lower()),
        }
        brief["text"] = render_brief_text(brief)
        return brief


# ---------------------------------------------------------------------------
# human/LLM readable brief
# ---------------------------------------------------------------------------


def _brief_item_line(h: Mapping[str, Any]) -> str:
    bits = [f"[{h['id']}]"]
    if h.get("priority") and h["priority"] != "normal":
        bits.append(h["priority"].upper())
    bits.append(h["title"])
    meta: list[str] = []
    if h.get("to_agent"):
        meta.append(f"to: {h['to_agent']}")
    if h.get("from_agent"):
        meta.append(f"from: {h['from_agent']}")
    if h.get("claimed_by"):
        meta.append(f"claimed by: {h['claimed_by']}")
    if meta:
        bits.append("(" + ", ".join(meta) + ")")
    return " ".join(bits)


def render_brief_text(brief: Mapping[str, Any]) -> str:
    counts = brief["counts"]
    lines: list[str] = [
        f"Board '{brief['board_id']}' - {counts['open']} open, {counts['in_progress']} in progress, "
        f"{counts['needs_approval']} awaiting approval, {counts['done']} done, {counts['canceled']} canceled"
    ]

    pending = brief.get("pending_approvals") or []
    if pending:
        lines.append("")
        lines.append(f"Pending approvals ({len(pending)}):")
        for h in pending:
            lines.append(f"  - {_brief_item_line(h)}")
            lines.append(f"      question: {h.get('decision_prompt') or '(no prompt given)'}")

    open_items = brief.get("open") or []
    if open_items:
        lines.append("")
        lines.append(f"Open - ready to claim ({len(open_items)}):")
        for h in open_items:
            lines.append(f"  - {_brief_item_line(h)}")

    in_progress = brief.get("in_progress") or []
    if in_progress:
        lines.append("")
        lines.append(f"In progress ({len(in_progress)}):")
        for h in in_progress:
            lines.append(f"  - {_brief_item_line(h)}")

    recent = brief.get("recently_completed") or []
    if recent:
        lines.append("")
        lines.append(f"Recently completed ({len(recent)}):")
        for h in recent:
            result = (h.get("result_summary") or "").strip().replace("\n", " ")
            if len(result) > 120:
                result = result[:117] + "..."
            suffix = f" - {result}" if result else ""
            lines.append(f"  - {_brief_item_line(h)}{suffix}")

    if not pending and not open_items and not in_progress and not recent:
        lines.append("")
        lines.append("The board is empty.")

    return "\n".join(lines)
