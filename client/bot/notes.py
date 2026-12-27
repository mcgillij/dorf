"""Persistent per-user notes and checklists (lists).

The store lives in ``notes.db`` under ``client/`` (override with the
``NOTES_DB`` environment variable) so startup discovery and migration checks
find it next to the other bot databases. Rows belong to a Discord user and are
scoped to the guild context where they were created: guild notes are visible
only in that guild, while DM notes (``guild_id IS NULL``) are visible only in
DMs. This keeps personal content from leaking across servers.

The module is deliberately synchronous, matching :mod:`bot.reminders`. Discord
commands call it through ``asyncio.to_thread`` and model tools call it directly
on their executor thread. All writes use short ``BEGIN IMMEDIATE``
transactions so the two bots can share the file safely.

Text handling
-------------
Input is normalized (CRLF/CR to LF, control characters removed, outer
whitespace trimmed) and validated against per-field caps. Stored text keeps the
user's wording; display helpers (:func:`display_text`, :func:`bounded_text`)
neutralize ``@everyone``/``@here`` mentions and bounds. Nothing here logs note
or checklist content; callers log operation names and error types only.
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from bot.migrations import Migration, add_column_if_missing, apply_migrations

logger = logging.getLogger(__name__)

NOTES_DB_NAME = "notes.db"
DEFAULT_NOTES_DB = Path(__file__).resolve().parents[1] / NOTES_DB_NAME
NOTES_DB = DEFAULT_NOTES_DB

TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
UTC = timezone.utc

MAX_NOTE_LENGTH = 1000
MAX_LIST_NAME_LENGTH = 100
MAX_ITEM_LENGTH = 500
MAX_SEARCH_QUERY_LENGTH = 200
MAX_NOTES_PER_USER = 100
MAX_LISTS_PER_USER = 20
MAX_ITEMS_PER_LIST = 50
MAX_LIST_LIMIT = 100

PREVIEW_LENGTH = 80
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_MENTION_PATTERN = re.compile(r"@(everyone|here)\b", re.IGNORECASE)


class NotesError(Exception):
    """Base error for note/checklist operations."""


class NoteNotFound(NotesError):
    """No note with that ID is visible in this user/guild scope."""


class ChecklistNotFound(NotesError):
    """No checklist with that name is visible in this user/guild scope."""


class ChecklistItemNotFound(NotesError):
    """No checklist item with that ID exists in the named checklist."""


class NotesLimitError(ValueError):
    """The user reached a notes/checklists/items cap."""


class NoteLimitError(NotesLimitError):
    """The user already has the maximum number of notes in this scope."""


class ChecklistLimitError(NotesLimitError):
    """The user already has the maximum number of checklists in this scope."""


class ChecklistItemLimitError(NotesLimitError):
    """The checklist already has the maximum number of items."""


@dataclass(frozen=True)
class Note:
    """One persisted personal note row."""

    id: int
    user_id: int
    guild_id: int | None
    text: str
    created_at: str | None
    updated_at: str | None


@dataclass(frozen=True)
class Checklist:
    """One persisted checklist header row."""

    id: int
    user_id: int
    guild_id: int | None
    name: str
    created_at: str | None
    updated_at: str | None


@dataclass(frozen=True)
class ChecklistItem:
    """One persisted checklist item row."""

    id: int
    list_id: int
    text: str
    done: bool
    position: int
    created_at: str | None
    updated_at: str | None


# ---------------------------------------------------------------------------
# Local schema migrations (owned here, independent of bot.migrations ledger sets)
# ---------------------------------------------------------------------------

NOTES_MIGRATIONS = (
    Migration(
        1,
        "create_notes_tables",
        sql="""
            CREATE TABLE IF NOT EXISTS notes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                guild_id INTEGER,
                text TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS lists (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                guild_id INTEGER,
                name TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS list_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                list_id INTEGER NOT NULL,
                text TEXT NOT NULL,
                done INTEGER NOT NULL DEFAULT 0,
                position INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """,
    ),
    Migration(
        2,
        "extend_notes_schema",
        apply=lambda conn: _extend_notes_schema(conn),
    ),
    Migration(
        3,
        "index_notes_tables",
        sql="""
            CREATE INDEX IF NOT EXISTS idx_notes_scope
            ON notes(user_id, guild_id, id);
            CREATE INDEX IF NOT EXISTS idx_lists_scope
            ON lists(user_id, guild_id, name);
            CREATE INDEX IF NOT EXISTS idx_list_items_list
            ON list_items(list_id, position, id)
        """,
    ),
)


def _extend_notes_schema(conn: sqlite3.Connection) -> None:
    """Adopt older/partial notes tables without losing existing rows."""
    table_columns = {
        "notes": (
            ("user_id", "INTEGER NOT NULL DEFAULT 0"),
            ("guild_id", "INTEGER"),
            ("text", "TEXT NOT NULL DEFAULT ''"),
            ("created_at", "TEXT"),
            ("updated_at", "TEXT"),
        ),
        "lists": (
            ("user_id", "INTEGER NOT NULL DEFAULT 0"),
            ("guild_id", "INTEGER"),
            ("name", "TEXT NOT NULL DEFAULT ''"),
            ("created_at", "TEXT"),
            ("updated_at", "TEXT"),
        ),
        "list_items": (
            ("list_id", "INTEGER NOT NULL DEFAULT 0"),
            ("text", "TEXT NOT NULL DEFAULT ''"),
            ("done", "INTEGER NOT NULL DEFAULT 0"),
            ("position", "INTEGER NOT NULL DEFAULT 0"),
            ("created_at", "TEXT"),
            ("updated_at", "TEXT"),
        ),
    }
    for table, columns in table_columns.items():
        for column, declaration in columns:
            add_column_if_missing(conn, table, column, declaration)
        conn.execute(
            f"UPDATE {table} SET "
            "created_at = COALESCE(created_at, CURRENT_TIMESTAMP), "
            "updated_at = COALESCE(updated_at, created_at, CURRENT_TIMESTAMP)"
        )


# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------


def resolve_db_path(db_path=None) -> str:
    """Resolve the active notes database path (argument, env, default)."""
    if db_path is not None:
        return str(db_path)
    env_path = os.getenv("NOTES_DB", "").strip()
    if env_path:
        return env_path
    return str(NOTES_DB)


def _open_db(path: str) -> sqlite3.Connection:
    # Lazy import avoids a cycle when bot.db registers NOTES_MIGRATIONS.
    from bot.db import open_db

    return open_db(path)


def _connect(db_path=None) -> sqlite3.Connection:
    path = resolve_db_path(db_path)
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = _open_db(path)
    conn.row_factory = sqlite3.Row
    try:
        apply_migrations(
            conn,
            NOTES_MIGRATIONS,
            NOTES_DB_NAME,
            path=path,
        )
    except Exception:
        conn.close()
        raise
    return conn


def init_notes_db(db_path=None) -> None:
    """Create or migrate the notes database."""
    with closing(_connect(db_path)):
        pass


# ---------------------------------------------------------------------------
# Validation / text helpers
# ---------------------------------------------------------------------------


def _as_int(value, default=None):
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _require_user_id(user_id) -> int:
    uid = _as_int(user_id)
    if uid is None or uid <= 0:
        raise ValueError("A Discord user is required.")
    return uid


def _normalize_guild_id(guild_id) -> int | None:
    gid = _as_int(guild_id)
    return gid if gid is not None and gid > 0 else None


def _format_db_time(value: datetime | None = None) -> str:
    when = value or datetime.now(UTC)
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return when.astimezone(UTC).replace(microsecond=0).strftime(TIME_FORMAT)


def clean_text(value, *, field: str, max_len: int) -> str:
    """Normalize and validate user-supplied text (note, name, item, query)."""
    if value is None:
        raise ValueError(f"{field} cannot be empty.")
    text = str(value).replace("\r\n", "\n").replace("\r", "\n")
    text = _CONTROL_CHARS.sub("", text).strip()
    if not text:
        raise ValueError(f"{field} cannot be empty.")
    if len(text) > max_len:
        raise ValueError(
            f"{field} is too long (max {max_len} characters)."
        )
    return text


def validate_note_text(text) -> str:
    return clean_text(text, field="Note", max_len=MAX_NOTE_LENGTH)


def validate_list_name(name) -> str:
    cleaned = clean_text(name, field="Checklist name", max_len=MAX_LIST_NAME_LENGTH)
    if "\n" in cleaned:
        raise ValueError("Checklist name must be a single line.")
    return cleaned


def validate_item_text(text) -> str:
    return clean_text(text, field="Checklist item", max_len=MAX_ITEM_LENGTH)


def validate_search_query(query) -> str:
    return clean_text(
        query, field="Search query", max_len=MAX_SEARCH_QUERY_LENGTH
    )


def neutralize_mentions(text: str) -> str:
    """Strip @everyone/@here ping syntax while keeping the words readable."""
    return _MENTION_PATTERN.sub(
        lambda match: (
            "everyone" if match.group(1).casefold() == "everyone" else "here"
        ),
        str(text or ""),
    )


def display_text(text, max_len: int | None = None) -> str:
    """Return mention-safe display text, optionally bounded by characters."""
    cleaned = neutralize_mentions(str(text or ""))
    if max_len is not None and max_len >= 0 and len(cleaned) > max_len:
        if max_len <= 1:
            return cleaned[:max_len]
        return cleaned[: max_len - 1] + "…"
    return cleaned


def bounded_text(text, max_len: int = PREVIEW_LENGTH) -> str:
    """Collapse whitespace, neutralize mentions, and cap a one-line preview."""
    cleaned = " ".join(neutralize_mentions(str(text or "")).split())
    if max_len <= 0:
        return ""
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 1] + "…"


def _scope_clause(user_id: int, guild_id: int | None) -> tuple[str, list[object]]:
    if guild_id is None:
        return "user_id = ? AND guild_id IS NULL", [user_id]
    return "user_id = ? AND guild_id = ?", [user_id, guild_id]


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# ---------------------------------------------------------------------------
# Row mapping
# ---------------------------------------------------------------------------


def _row_get(row, name, default=None):
    try:
        value = row[name]
    except (IndexError, KeyError):
        return default
    return default if value is None and default is not None else value


def _row_to_note(row) -> Note:
    return Note(
        id=_as_int(_row_get(row, "id"), 0),
        user_id=_as_int(_row_get(row, "user_id"), 0),
        guild_id=_as_int(_row_get(row, "guild_id")),
        text=str(_row_get(row, "text", "") or ""),
        created_at=_row_get(row, "created_at"),
        updated_at=_row_get(row, "updated_at"),
    )


def _row_to_list(row) -> Checklist:
    return Checklist(
        id=_as_int(_row_get(row, "id"), 0),
        user_id=_as_int(_row_get(row, "user_id"), 0),
        guild_id=_as_int(_row_get(row, "guild_id")),
        name=str(_row_get(row, "name", "") or ""),
        created_at=_row_get(row, "created_at"),
        updated_at=_row_get(row, "updated_at"),
    )


def _row_to_item(row) -> ChecklistItem:
    done = _as_int(_row_get(row, "done"), 0)
    return ChecklistItem(
        id=_as_int(_row_get(row, "id"), 0),
        list_id=_as_int(_row_get(row, "list_id"), 0),
        text=str(_row_get(row, "text", "") or ""),
        done=bool(done),
        position=_as_int(_row_get(row, "position"), 0),
        created_at=_row_get(row, "created_at"),
        updated_at=_row_get(row, "updated_at"),
    )


# ---------------------------------------------------------------------------
# Notes CRUD
# ---------------------------------------------------------------------------


def add_note(
    user_id,
    guild_id,
    text,
    *,
    now: datetime | None = None,
    max_notes: int = MAX_NOTES_PER_USER,
    db_path=None,
) -> Note:
    """Create a note for ``user_id`` in the given guild/DM scope."""
    uid = _require_user_id(user_id)
    gid = _normalize_guild_id(guild_id)
    body = validate_note_text(text)
    now_text = _format_db_time(now)
    scope_sql, scope_params = _scope_clause(uid, gid)
    with closing(_connect(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            count = conn.execute(
                f"SELECT COUNT(*) FROM notes WHERE {scope_sql}",
                tuple(scope_params),
            ).fetchone()[0]
            if count >= int(max_notes):
                raise NoteLimitError(
                    f"You already have {int(max_notes)} notes here — "
                    "delete one first."
                )
            cursor = conn.execute(
                """INSERT INTO notes
                   (user_id, guild_id, text, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (uid, gid, body, now_text, now_text),
            )
            row = conn.execute(
                "SELECT * FROM notes WHERE id = ?", (cursor.lastrowid,)
            ).fetchone()
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    return _row_to_note(row)


def _fetch_note(conn, note_id: int, uid: int, gid: int | None):
    scope_sql, scope_params = _scope_clause(uid, gid)
    return conn.execute(
        f"SELECT * FROM notes WHERE id = ? AND {scope_sql}",
        (note_id, *scope_params),
    ).fetchone()


def count_notes(user_id, guild_id=None, *, db_path=None) -> int:
    uid = _require_user_id(user_id)
    gid = _normalize_guild_id(guild_id)
    scope_sql, scope_params = _scope_clause(uid, gid)
    with closing(_connect(db_path)) as conn:
        return int(
            conn.execute(
                f"SELECT COUNT(*) FROM notes WHERE {scope_sql}",
                tuple(scope_params),
            ).fetchone()[0]
        )


def list_notes(
    user_id,
    guild_id=None,
    *,
    limit: int = MAX_LIST_LIMIT,
    offset: int = 0,
    db_path=None,
) -> list[Note]:
    """Return notes for this user/guild scope, newest first, bounded."""
    uid = _require_user_id(user_id)
    gid = _normalize_guild_id(guild_id)
    limit = max(1, min(int(limit or MAX_LIST_LIMIT), MAX_LIST_LIMIT))
    offset = max(0, int(offset or 0))
    scope_sql, scope_params = _scope_clause(uid, gid)
    with closing(_connect(db_path)) as conn:
        rows = conn.execute(
            f"SELECT * FROM notes WHERE {scope_sql} "
            "ORDER BY id DESC LIMIT ? OFFSET ?",
            (*scope_params, limit, offset),
        ).fetchall()
    return [_row_to_note(row) for row in rows]


def get_note(
    note_id,
    user_id=None,
    guild_id=None,
    *,
    db_path=None,
) -> Note | None:
    """Return one note visible in this user/guild scope, or ``None``."""
    nid = _as_int(note_id)
    uid = _require_user_id(user_id)
    if nid is None or nid <= 0:
        return None
    gid = _normalize_guild_id(guild_id)
    with closing(_connect(db_path)) as conn:
        row = _fetch_note(conn, nid, uid, gid)
    return _row_to_note(row) if row else None


def show_note(
    note_id,
    user_id=None,
    guild_id=None,
    *,
    db_path=None,
) -> Note | None:
    """Alias for :func:`get_note` used by command/tool presentations."""
    return get_note(note_id, user_id, guild_id, db_path=db_path)


def search_notes(
    user_id,
    guild_id,
    query,
    *,
    limit: int = 20,
    db_path=None,
) -> list[Note]:
    """Case-insensitive substring search over note text in this scope."""
    uid = _require_user_id(user_id)
    gid = _normalize_guild_id(guild_id)
    needle = validate_search_query(query)
    limit = max(1, min(int(limit or 20), MAX_LIST_LIMIT))
    scope_sql, scope_params = _scope_clause(uid, gid)
    pattern = f"%{_escape_like(needle)}%"
    with closing(_connect(db_path)) as conn:
        rows = conn.execute(
            f"SELECT * FROM notes WHERE {scope_sql} "
            "AND text LIKE ? ESCAPE '\\' COLLATE NOCASE "
            "ORDER BY id DESC LIMIT ?",
            (*scope_params, pattern, limit),
        ).fetchall()
    return [_row_to_note(row) for row in rows]


def delete_note(
    note_id,
    user_id=None,
    guild_id=None,
    *,
    db_path=None,
) -> Note:
    """Delete one of the caller's notes; raises :class:`NoteNotFound`."""
    nid = _as_int(note_id)
    uid = _require_user_id(user_id)
    gid = _normalize_guild_id(guild_id)
    if nid is None or nid <= 0:
        raise NoteNotFound("Note ID must be a positive number.")
    with closing(_connect(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = _fetch_note(conn, nid, uid, gid)
            if row is None:
                raise NoteNotFound(f"No note with ID {nid} here.")
            note = _row_to_note(row)
            conn.execute("DELETE FROM notes WHERE id = ?", (nid,))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    return note


# ---------------------------------------------------------------------------
# Checklists (lists) CRUD
# ---------------------------------------------------------------------------


def _fetch_list(conn, uid: int, gid: int | None, name: str):
    scope_sql, scope_params = _scope_clause(uid, gid)
    return conn.execute(
        f"SELECT * FROM lists WHERE {scope_sql} "
        "AND name = ? COLLATE NOCASE ORDER BY id LIMIT 1",
        (*scope_params, name),
    ).fetchone()


def create_list(
    user_id,
    guild_id,
    name,
    *,
    now: datetime | None = None,
    max_lists: int = MAX_LISTS_PER_USER,
    db_path=None,
) -> Checklist:
    """Create a named checklist for ``user_id`` in this guild/DM scope."""
    uid = _require_user_id(user_id)
    gid = _normalize_guild_id(guild_id)
    clean_name = validate_list_name(name)
    now_text = _format_db_time(now)
    scope_sql, scope_params = _scope_clause(uid, gid)
    with closing(_connect(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if _fetch_list(conn, uid, gid, clean_name) is not None:
                raise ValueError(
                    f"You already have a checklist named '{clean_name}'."
                )
            count = conn.execute(
                f"SELECT COUNT(*) FROM lists WHERE {scope_sql}",
                tuple(scope_params),
            ).fetchone()[0]
            if count >= int(max_lists):
                raise ChecklistLimitError(
                    f"You already have {int(max_lists)} checklists here — "
                    "delete one first."
                )
            cursor = conn.execute(
                """INSERT INTO lists
                   (user_id, guild_id, name, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (uid, gid, clean_name, now_text, now_text),
            )
            row = conn.execute(
                "SELECT * FROM lists WHERE id = ?", (cursor.lastrowid,)
            ).fetchone()
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    return _row_to_list(row)


def get_list(
    user_id,
    guild_id,
    name,
    *,
    db_path=None,
) -> Checklist | None:
    """Return a checklist by case-insensitive name in this scope, or ``None``."""
    uid = _require_user_id(user_id)
    gid = _normalize_guild_id(guild_id)
    clean_name = validate_list_name(name)
    with closing(_connect(db_path)) as conn:
        row = _fetch_list(conn, uid, gid, clean_name)
    return _row_to_list(row) if row else None


def show_list(
    user_id,
    guild_id,
    name,
    *,
    db_path=None,
) -> Checklist | None:
    """Alias for :func:`get_list` used by command/tool presentations."""
    return get_list(user_id, guild_id, name, db_path=db_path)


def list_lists(
    user_id,
    guild_id=None,
    *,
    limit: int = MAX_LISTS_PER_USER,
    db_path=None,
) -> list[Checklist]:
    """Return the caller's checklists in this scope, ordered by name."""
    uid = _require_user_id(user_id)
    gid = _normalize_guild_id(guild_id)
    limit = max(1, min(int(limit or MAX_LISTS_PER_USER), MAX_LISTS_PER_USER))
    scope_sql, scope_params = _scope_clause(uid, gid)
    with closing(_connect(db_path)) as conn:
        rows = conn.execute(
            f"SELECT * FROM lists WHERE {scope_sql} "
            "ORDER BY name COLLATE NOCASE, id LIMIT ?",
            (*scope_params, limit),
        ).fetchall()
    return [_row_to_list(row) for row in rows]


def delete_list(
    user_id,
    guild_id,
    name,
    *,
    db_path=None,
) -> Checklist:
    """Delete a checklist and its items; raises :class:`ChecklistNotFound`."""
    uid = _require_user_id(user_id)
    gid = _normalize_guild_id(guild_id)
    clean_name = validate_list_name(name)
    with closing(_connect(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = _fetch_list(conn, uid, gid, clean_name)
            if row is None:
                raise ChecklistNotFound(f"No checklist named '{clean_name}'.")
            checklist = _row_to_list(row)
            conn.execute("DELETE FROM list_items WHERE list_id = ?", (checklist.id,))
            conn.execute("DELETE FROM lists WHERE id = ?", (checklist.id,))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    return checklist


# ---------------------------------------------------------------------------
# Checklist items
# ---------------------------------------------------------------------------


def _require_list_row(conn, uid: int, gid: int | None, name: str):
    try:
        clean_name = validate_list_name(name)
    except ValueError:
        raise ChecklistNotFound("Checklist name cannot be empty.") from None
    row = _fetch_list(conn, uid, gid, clean_name)
    if row is None:
        raise ChecklistNotFound(
            f"No checklist named '{neutralize_mentions(clean_name)}'."
        )
    return row


def add_list_item(
    user_id,
    guild_id,
    name,
    text,
    *,
    now: datetime | None = None,
    max_items: int = MAX_ITEMS_PER_LIST,
    db_path=None,
) -> ChecklistItem:
    """Append an item to the named checklist."""
    uid = _require_user_id(user_id)
    gid = _normalize_guild_id(guild_id)
    clean_name = validate_list_name(name)
    body = validate_item_text(text)
    now_text = _format_db_time(now)
    with closing(_connect(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            list_row = _require_list_row(conn, uid, gid, clean_name)
            list_id = int(list_row["id"])
            count = conn.execute(
                "SELECT COUNT(*) FROM list_items WHERE list_id = ?", (list_id,)
            ).fetchone()[0]
            if count >= int(max_items):
                raise ChecklistItemLimitError(
                    f"Checklist '{list_row['name']}' already has "
                    f"{int(max_items)} items — remove one first."
                )
            next_position = conn.execute(
                "SELECT COALESCE(MAX(position), 0) + 1 FROM list_items "
                "WHERE list_id = ?",
                (list_id,),
            ).fetchone()[0]
            cursor = conn.execute(
                """INSERT INTO list_items
                   (list_id, text, done, position, created_at, updated_at)
                   VALUES (?, ?, 0, ?, ?, ?)""",
                (list_id, body, int(next_position), now_text, now_text),
            )
            row = conn.execute(
                "SELECT * FROM list_items WHERE id = ?", (cursor.lastrowid,)
            ).fetchone()
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    return _row_to_item(row)


def list_list_items(
    user_id,
    guild_id,
    name,
    *,
    limit: int = MAX_ITEMS_PER_LIST,
    offset: int = 0,
    db_path=None,
) -> list[ChecklistItem]:
    """Return checklist items in position order, bounded by ``limit``."""
    uid = _require_user_id(user_id)
    gid = _normalize_guild_id(guild_id)
    clean_name = validate_list_name(name)
    limit = max(1, min(int(limit or MAX_ITEMS_PER_LIST), MAX_ITEMS_PER_LIST))
    offset = max(0, int(offset or 0))
    with closing(_connect(db_path)) as conn:
        list_row = _require_list_row(conn, uid, gid, clean_name)
        rows = conn.execute(
            "SELECT * FROM list_items WHERE list_id = ? "
            "ORDER BY position, id LIMIT ? OFFSET ?",
            (int(list_row["id"]), limit, offset),
        ).fetchall()
    return [_row_to_item(row) for row in rows]


def count_list_items(user_id, guild_id, name, *, db_path=None) -> int:
    """Return the number of items in the named checklist."""
    uid = _require_user_id(user_id)
    gid = _normalize_guild_id(guild_id)
    clean_name = validate_list_name(name)
    with closing(_connect(db_path)) as conn:
        list_row = _require_list_row(conn, uid, gid, clean_name)
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM list_items WHERE list_id = ?",
                (int(list_row["id"]),),
            ).fetchone()[0]
        )


def _fetch_item(conn, list_id: int, item_id: int):
    return conn.execute(
        "SELECT * FROM list_items WHERE id = ? AND list_id = ?",
        (item_id, list_id),
    ).fetchone()


def _set_item_done(
    user_id,
    guild_id,
    name,
    item_id,
    done: bool,
    *,
    now: datetime | None = None,
    db_path=None,
) -> ChecklistItem:
    uid = _require_user_id(user_id)
    gid = _normalize_guild_id(guild_id)
    clean_name = validate_list_name(name)
    iid = _as_int(item_id)
    if iid is None or iid <= 0:
        raise ChecklistItemNotFound("Item ID must be a positive number.")
    now_text = _format_db_time(now)
    with closing(_connect(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            list_row = _require_list_row(conn, uid, gid, clean_name)
            row = _fetch_item(conn, int(list_row["id"]), iid)
            if row is None:
                raise ChecklistItemNotFound(
                    f"No item with ID {iid} in checklist "
                    f"'{neutralize_mentions(list_row['name'])}'."
                )
            conn.execute(
                "UPDATE list_items SET done = ?, updated_at = ? WHERE id = ?",
                (1 if done else 0, now_text, iid),
            )
            updated = _fetch_item(conn, int(list_row["id"]), iid)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    return _row_to_item(updated)


def complete_list_item(
    user_id,
    guild_id,
    name,
    item_id,
    *,
    now: datetime | None = None,
    db_path=None,
) -> ChecklistItem:
    """Mark one item in the named checklist as done."""
    return _set_item_done(
        user_id, guild_id, name, item_id, True, now=now, db_path=db_path
    )


def uncomplete_list_item(
    user_id,
    guild_id,
    name,
    item_id,
    *,
    now: datetime | None = None,
    db_path=None,
) -> ChecklistItem:
    """Reopen one item in the named checklist (mark not done)."""
    return _set_item_done(
        user_id, guild_id, name, item_id, False, now=now, db_path=db_path
    )


def remove_list_item(
    user_id,
    guild_id,
    name,
    item_id,
    *,
    db_path=None,
) -> ChecklistItem:
    """Remove one item from the named checklist; returns the deleted item."""
    uid = _require_user_id(user_id)
    gid = _normalize_guild_id(guild_id)
    clean_name = validate_list_name(name)
    iid = _as_int(item_id)
    if iid is None or iid <= 0:
        raise ChecklistItemNotFound("Item ID must be a positive number.")
    with closing(_connect(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            list_row = _require_list_row(conn, uid, gid, clean_name)
            row = _fetch_item(conn, int(list_row["id"]), iid)
            if row is None:
                raise ChecklistItemNotFound(
                    f"No item with ID {iid} in checklist "
                    f"'{neutralize_mentions(list_row['name'])}'."
                )
            item = _row_to_item(row)
            conn.execute("DELETE FROM list_items WHERE id = ?", (iid,))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    return item


# Short aliases for callers that treat checklist items as "items".
complete_item = complete_list_item
uncomplete_item = uncomplete_list_item
remove_item = remove_list_item
