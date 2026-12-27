"""Persistent per-user reminders and daily schedules.

The store lives in ``reminders.db`` under ``client/`` (override with the
``REMINDERS_DB`` environment variable) so existing backup/startup discovery can
find it. All timestamps are stored as UTC ``YYYY-MM-DD HH:MM:SS`` strings;
``run_at`` is the next delivery time in UTC and is compared lexically.

The module is deliberately synchronous. Discord commands and the model tool
wrapper call these helpers through ``asyncio.to_thread`` (or directly for tool
callables, which already run on an executor thread). The scheduler uses
:func:`claim_due` with ``BEGIN IMMEDIATE`` so two bots sharing the same
database can never claim the same reminder twice.

API event hook
--------------
Delivery attempts and results are published as bounded JSON strings to the
Redis list ``reminder_events`` (newest first). The list is trimmed to the most
recent 1000 entries. Failures talking to Redis are logged and ignored so
delivery never depends on the API's event stream.

Payload fields (all bounded; message preview is capped at 120 characters)::

    {
      "event": "attempt" | "delivery",
      "reminder_id": int,
      "user_id": int,
      "guild_id": int | null,
      "channel_id": int | null,
      "kind": "once" | "daily",
      "status": str,
      "delivery_status": str | null,
      "run_at": str,
      "attempt": int,
      "result": "delivered" | "retry" | "failed" | null,
      "via": "channel" | "dm" | null,
      "error": str | null,
      "message_preview": str,
      "timestamp": "YYYY-MM-DDTHH:MM:SSZ"
    }
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from bot import preferences
from bot.migrations import Migration, add_column_if_missing, apply_migrations
from bot.redis_client import redis_client

logger = logging.getLogger(__name__)

REMINDERS_DB_NAME = "reminders.db"
DEFAULT_REMINDERS_DB = Path(__file__).resolve().parents[1] / REMINDERS_DB_NAME
REMINDERS_DB = DEFAULT_REMINDERS_DB

TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
UTC = timezone.utc

MIN_RELATIVE_SECONDS = 5
MAX_RELATIVE_SECONDS = 365 * 24 * 60 * 60
MAX_MESSAGE_LENGTH = 500
MAX_REMINDERS_PER_USER = 20
MAX_LIST_LIMIT = 100
DEFAULT_MAX_ATTEMPTS = 3
RETRY_BACKOFF_BASE_SECONDS = 30
MAX_RETRY_BACKOFF_SECONDS = 3600

REMINDER_EVENTS_KEY = "reminder_events"
REMINDER_EVENTS_MAX = 1000
_EVENT_PREVIEW_LEN = 120
_EVENT_ERROR_LEN = 160
_EVENT_MAX_BYTES = 4096

RELATIVE_HINT = "Use a duration like `10m`, `1h30m`, or `2d`."
DAILY_HINT = "Use a daily time like `daily 09:30` or `09:30 daily`."
SCHEDULE_HINT = (
    "Use a duration like `10m` or `1h30m`, or a daily time like "
    "`daily 09:30` or `09:30 daily`."
)

_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
_DURATION_TOKEN = re.compile(r"(\d+)\s*([smhd])", re.IGNORECASE)
_IN_PREFIX = re.compile(r"^in\s+", re.IGNORECASE)
_DAILY_PATTERNS = (
    re.compile(r"^daily(?:\s+at)?\s+(\d{1,2}):(\d{2})$", re.IGNORECASE),
    re.compile(r"^(?:at\s+)?(\d{1,2}):(\d{2})\s+daily$", re.IGNORECASE),
)
_DAILY_LEAD_PATTERNS = (
    re.compile(
        r"^(daily(?:\s+at)?\s+\d{1,2}:\d{2})\s+(.+)$",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"^((?:at\s+)?\d{1,2}:\d{2}\s+daily)\s+(.+)$",
        re.IGNORECASE | re.DOTALL,
    ),
)
_RELATIVE_LEAD = re.compile(
    r"^((?:in\s+)?(?:\d+\s*[smhd]\s*)+)(.*)$",
    re.IGNORECASE | re.DOTALL,
)


class ReminderError(Exception):
    """Base error for reminder operations."""


class ReminderNotFound(ReminderError):
    """No reminder with that ID is visible in this scope."""


class ReminderPermissionError(ReminderError):
    """The caller may not modify someone else's reminder."""


class ReminderNotActive(ReminderError):
    """The reminder is already complete and cannot be cancelled."""


class ReminderLimitError(ValueError):
    """The user already has the maximum number of active reminders."""


@dataclass(frozen=True)
class ParsedSchedule:
    """A parsed relative duration or daily wall-clock time."""

    kind: str
    seconds: int | None = None
    hour: int | None = None
    minute: int | None = None


@dataclass(frozen=True)
class Reminder:
    """One persisted reminder row."""

    id: int
    user_id: int
    guild_id: int | None
    channel_id: int | None
    message: str
    kind: str
    run_at: str
    timezone: str
    hour: int | None
    minute: int | None
    status: str
    attempts: int
    max_attempts: int
    last_attempt: str | None
    last_run: str | None
    delivery_status: str | None
    created_at: str | None
    updated_at: str | None

    @property
    def run_at_datetime(self) -> datetime:
        return parse_db_datetime(self.run_at) or datetime.now(UTC)

    @property
    def schedule_label(self) -> str:
        if self.kind == "daily":
            return f"daily {int(self.hour or 0):02d}:{int(self.minute or 0):02d}"
        return "once"

    @property
    def active(self) -> bool:
        return self.status in ACTIVE_STATUSES


ACTIVE_STATUSES = ("pending", "running", "paused")
VALID_KINDS = ("once", "daily")
VALID_STATUSES = (
    "pending",
    "running",
    "paused",
    "done",
    "failed",
    "cancelled",
)


# ---------------------------------------------------------------------------
# Local schema migrations (owned here so D6 can evolve migrations.py safely)
# ---------------------------------------------------------------------------

REMINDERS_MIGRATIONS = (
    Migration(
        1,
        "create_reminders",
        sql="""
            CREATE TABLE IF NOT EXISTS reminders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                guild_id INTEGER,
                channel_id INTEGER,
                message TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'once'
                    CHECK(kind IN ('once', 'daily')),
                run_at TEXT NOT NULL,
                timezone TEXT NOT NULL DEFAULT 'UTC',
                hour INTEGER,
                minute INTEGER,
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK(status IN ('pending', 'running', 'paused',
                                     'done', 'failed', 'cancelled')),
                attempts INTEGER NOT NULL DEFAULT 0,
                max_attempts INTEGER NOT NULL DEFAULT 3,
                last_attempt TEXT,
                last_run TEXT,
                delivery_status TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """,
    ),
    Migration(
        2,
        "extend_reminders_schema",
        apply=lambda conn: _extend_reminders_schema(conn),
    ),
    Migration(
        3,
        "index_reminders",
        sql="""
            CREATE INDEX IF NOT EXISTS idx_reminders_due
            ON reminders(status, run_at);
            CREATE INDEX IF NOT EXISTS idx_reminders_user
            ON reminders(user_id, status)
        """,
    ),
)


def _extend_reminders_schema(conn: sqlite3.Connection) -> None:
    """Adopt older/partial reminder tables without losing existing rows."""
    columns = (
        ("guild_id", "INTEGER"),
        ("channel_id", "INTEGER"),
        ("message", "TEXT NOT NULL DEFAULT ''"),
        ("kind", "TEXT NOT NULL DEFAULT 'once'"),
        ("run_at", "TEXT NOT NULL DEFAULT ''"),
        ("timezone", "TEXT NOT NULL DEFAULT 'UTC'"),
        ("hour", "INTEGER"),
        ("minute", "INTEGER"),
        ("status", "TEXT NOT NULL DEFAULT 'pending'"),
        ("attempts", "INTEGER NOT NULL DEFAULT 0"),
        ("max_attempts", "INTEGER NOT NULL DEFAULT 3"),
        ("last_attempt", "TEXT"),
        ("last_run", "TEXT"),
        ("delivery_status", "TEXT"),
        ("created_at", "TEXT"),
        ("updated_at", "TEXT"),
    )
    for column, declaration in columns:
        add_column_if_missing(conn, "reminders", column, declaration)
    conn.execute(
        "UPDATE reminders SET created_at = COALESCE(created_at, CURRENT_TIMESTAMP), "
        "updated_at = COALESCE(updated_at, created_at, CURRENT_TIMESTAMP)"
    )


# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------


def resolve_db_path(db_path=None) -> str:
    """Resolve the active reminders database path (argument, env, default)."""
    if db_path is not None:
        return str(db_path)
    env_path = os.getenv("REMINDERS_DB", "").strip()
    if env_path:
        return env_path
    return str(REMINDERS_DB)


def _open_db(path: str) -> sqlite3.Connection:
    # Lazy import avoids a cycle when bot.db registers REMINDERS_MIGRATIONS.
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
            REMINDERS_MIGRATIONS,
            REMINDERS_DB_NAME,
            path=path,
        )
    except Exception:
        conn.close()
        raise
    return conn


def init_reminders_db(db_path=None) -> None:
    """Create or migrate the reminders database."""
    with closing(_connect(db_path)):
        pass


# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------


def _as_utc(value: datetime | None = None) -> datetime:
    if value is None:
        return datetime.now(UTC)
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _format_db_time(value: datetime) -> str:
    return _as_utc(value).replace(microsecond=0).strftime(TIME_FORMAT)


def parse_db_datetime(value) -> datetime | None:
    """Parse a stored UTC timestamp, tolerating ISO variants from legacy rows."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.strptime(text, TIME_FORMAT)
    except ValueError:
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def system_timezone_name() -> str:
    """Best-effort system IANA name, falling back to ``local`` or ``UTC``."""
    local = datetime.now().astimezone()
    tz = local.tzinfo
    key = getattr(tz, "key", None)
    if key:
        try:
            validated = preferences.validate_timezone(key)
            if validated:
                return validated
        except ValueError:
            pass
    env_tz = os.getenv("TZ", "").strip()
    if env_tz:
        try:
            validated = preferences.validate_timezone(env_tz)
            if validated:
                return validated
        except ValueError:
            pass
    try:
        target = os.path.realpath("/etc/localtime")
        marker = "/zoneinfo/"
        if marker in target:
            validated = preferences.validate_timezone(target.split(marker, 1)[1])
            if validated:
                return validated
    except (OSError, ValueError):
        pass
    tzname = local.tzname()
    if tzname and tzname.upper() in ("UTC", "GMT"):
        return "UTC"
    if tz is not None:
        return "local"
    return "UTC"


def resolve_timezone_info(name: str | None):
    """Return a tzinfo for an IANA name, ``local``/``None``, or safe UTC fallback."""
    if name is None:
        return _local_tzinfo()
    text = str(name).strip()
    if not text or text.casefold() in ("local", "auto"):
        return _local_tzinfo()
    try:
        return ZoneInfo(text)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        logger.warning("reminders.invalid_timezone name=%r fallback=UTC", name)
        return UTC


def _local_tzinfo():
    tz = datetime.now().astimezone().tzinfo
    return tz if tz is not None else UTC


def resolve_user_timezone(user_id=None, preferred: str | None = None) -> str:
    """Resolve the display/daily timezone: request context -> prefs -> system."""
    if preferred is not None and str(preferred).strip():
        validated = preferences.validate_timezone(preferred)
        if validated:
            return validated
    if user_id is not None:
        try:
            prefs = preferences.get_preferences(user_id)
            validated = preferences.validate_timezone(prefs.timezone)
            if validated:
                return validated
        except Exception as exc:
            logger.warning(
                "reminders.preferences_timezone_failed error=%s", type(exc).__name__
            )
    return system_timezone_name()


def _coerce_timezone_name(name: str) -> str:
    """Validate an explicit timezone name, preserving ``local``/``auto``."""
    if name is None:
        return system_timezone_name()
    text = str(name).strip()
    if not text or text.casefold() in ("local", "auto"):
        return system_timezone_name()
    validated = preferences.validate_timezone(text)
    if validated is None:
        return system_timezone_name()
    return validated


def next_daily_run(
    hour: int,
    minute: int,
    tz_name: str | None,
    after: datetime | None = None,
) -> datetime:
    """Return the next future UTC occurrence of a local daily wall-clock time.

    The candidate is rebuilt from the local calendar date every time instead of
    adding 24 hours in UTC, so DST transitions keep the local wall-clock time.
    Nonexistent spring-forward times use the post-gap offset produced by
    ``ZoneInfo`` (e.g. 02:30 becomes 03:30 local); ambiguous fall-back times
    pick the first occurrence.
    """
    tzinfo = resolve_timezone_info(tz_name)
    after_utc = _as_utc(after).replace(microsecond=0)
    local_now = after_utc.astimezone(tzinfo)
    candidate_date: date = local_now.date()
    candidate_utc = _local_candidate_utc(candidate_date, hour, minute, tzinfo)
    if candidate_utc <= after_utc:
        candidate_date += timedelta(days=1)
        candidate_utc = _local_candidate_utc(candidate_date, hour, minute, tzinfo)
    return candidate_utc


def _local_candidate_utc(
    day: date, hour: int, minute: int, tzinfo
) -> datetime:
    local = datetime.combine(day, dt_time(hour, minute), tzinfo=tzinfo)
    return local.astimezone(UTC)


def format_local_time(when: datetime | str, tz_name: str | None) -> str:
    """Format a UTC instant in the given timezone for user-facing replies."""
    parsed = parse_db_datetime(when) if isinstance(when, str) else _as_utc(when)
    if parsed is None:
        return str(when)
    local = parsed.astimezone(resolve_timezone_info(tz_name))
    label = tz_name or "local"
    return f"{local.strftime('%Y-%m-%d %H:%M')} ({label})"


def bounded_text(text, max_len: int) -> str:
    """Collapse whitespace and cap user text for previews/events."""
    cleaned = " ".join(str(text or "").split())
    if max_len <= 0:
        return ""
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 1] + "…"


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------


def parse_duration(text: str) -> int:
    """Parse a relative duration such as ``10m``, ``in 1h30m``, or ``2d``."""
    raw = str(text or "").strip()
    if not raw:
        raise ValueError(f"Missing duration. {RELATIVE_HINT}")
    raw = _IN_PREFIX.sub("", raw, count=1).strip()
    if not raw:
        raise ValueError(f"Missing duration. {RELATIVE_HINT}")
    total = 0
    count = 0
    pos = 0
    for match in _DURATION_TOKEN.finditer(raw):
        gap = raw[pos : match.start()]
        if gap.strip():
            raise ValueError(f"Could not understand that duration. {RELATIVE_HINT}")
        amount = int(match.group(1))
        unit = match.group(2).lower()
        total += amount * _UNITS[unit]
        count += 1
        pos = match.end()
    tail = raw[pos:]
    if count == 0 or tail.strip():
        raise ValueError(f"Could not understand that duration. {RELATIVE_HINT}")
    if total < MIN_RELATIVE_SECONDS:
        raise ValueError(
            f"Duration is too short; the minimum is {MIN_RELATIVE_SECONDS} seconds."
        )
    if total > MAX_RELATIVE_SECONDS:
        raise ValueError("Duration is too long; the maximum is 365 days.")
    return total


def parse_daily_time(text: str) -> tuple[int, int]:
    """Parse a daily wall-clock time in one of the accepted forms."""
    raw = str(text or "").strip()
    for pattern in _DAILY_PATTERNS:
        match = pattern.fullmatch(raw)
        if not match:
            continue
        hour = int(match.group(1))
        minute = int(match.group(2))
        if hour > 23 or minute > 59:
            raise ValueError("Time must be 24-hour HH:MM (00:00-23:59).")
        return hour, minute
    raise ValueError(f"Could not understand that daily time. {DAILY_HINT}")


def parse_schedule(text: str) -> ParsedSchedule:
    """Parse either a relative duration or a daily wall-clock time."""
    raw = str(text or "").strip()
    if not raw:
        raise ValueError(f"Missing time. {SCHEDULE_HINT}")
    if "daily" in raw.casefold() or re.search(r"\d{1,2}:\d{2}", raw):
        try:
            hour, minute = parse_daily_time(raw)
        except ValueError:
            if "daily" in raw.casefold() or ":" in raw:
                raise
        else:
            return ParsedSchedule(kind="daily", hour=hour, minute=minute)
    try:
        seconds = parse_duration(raw)
    except ValueError:
        if ":" in raw or "daily" in raw.casefold():
            raise ValueError(
                f"Could not understand that time. {SCHEDULE_HINT}"
            ) from None
        raise
    return ParsedSchedule(kind="once", seconds=seconds)


def split_schedule_and_message(text: str) -> tuple[str, str]:
    """Split ``<when> <message>`` text from a chat command.

    Returns ``(schedule_text, message)``. Raises ``ValueError`` with a short
    usage hint when the schedule is missing or unrecognized.
    """
    raw = str(text or "").strip()
    if not raw:
        raise ValueError(f"Missing time and message. {SCHEDULE_HINT}")
    for pattern in _DAILY_LEAD_PATTERNS:
        match = pattern.match(raw)
        if match:
            schedule_text = match.group(1).strip()
            message = match.group(2).strip()
            if not message:
                raise ValueError("Add a message for the reminder.")
            parse_daily_time(schedule_text)
            return schedule_text, message
    match = _RELATIVE_LEAD.match(raw)
    if match:
        schedule_text = match.group(1).strip()
        message = match.group(2).strip()
        if not message:
            raise ValueError("Add a message for the reminder.")
        parse_duration(schedule_text)
        return schedule_text, message
    # If it looked like a daily request with a typo, surface the daily error.
    if "daily" in raw.casefold():
        tokens = raw.split()
        if len(tokens) == 1:
            raise ValueError("Add a time and message for the daily reminder.")
        raise ValueError(
            "Could not understand that daily reminder. "
            "Try `daily 09:30 Standup` or `09:30 daily Standup`."
        )
    raise ValueError(
        "Could not understand that reminder time. "
        "Try `10m Take meds` or `daily 09:30 Standup`."
    )


# ---------------------------------------------------------------------------
# Row mapping and CRUD
# ---------------------------------------------------------------------------


def _row_get(row, name, default=None):
    try:
        value = row[name]
    except (IndexError, KeyError):
        return default
    return default if value is None and default is not None else value


def _as_int(value, default=None):
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _row_to_reminder(row) -> Reminder:
    return Reminder(
        id=_as_int(_row_get(row, "id"), 0),
        user_id=_as_int(_row_get(row, "user_id"), 0),
        guild_id=_as_int(_row_get(row, "guild_id")),
        channel_id=_as_int(_row_get(row, "channel_id")),
        message=str(_row_get(row, "message", "") or ""),
        kind=str(_row_get(row, "kind", "once") or "once"),
        run_at=str(_row_get(row, "run_at", "") or ""),
        timezone=str(_row_get(row, "timezone", "UTC") or "UTC"),
        hour=_as_int(_row_get(row, "hour")),
        minute=_as_int(_row_get(row, "minute")),
        status=str(_row_get(row, "status", "pending") or "pending"),
        attempts=_as_int(_row_get(row, "attempts"), 0),
        max_attempts=max(1, _as_int(_row_get(row, "max_attempts"), DEFAULT_MAX_ATTEMPTS)),
        last_attempt=_row_get(row, "last_attempt"),
        last_run=_row_get(row, "last_run"),
        delivery_status=_row_get(row, "delivery_status"),
        created_at=_row_get(row, "created_at"),
        updated_at=_row_get(row, "updated_at"),
    )


def _fetch_row(conn: sqlite3.Connection, reminder_id: int):
    return conn.execute("SELECT * FROM reminders WHERE id = ?", (reminder_id,)).fetchone()


def validate_message(message) -> str:
    """Validate and normalize a reminder message."""
    if message is None:
        raise ValueError("Reminder message cannot be empty.")
    text = str(message).strip()
    if not text:
        raise ValueError("Reminder message cannot be empty.")
    if len(text) > MAX_MESSAGE_LENGTH:
        raise ValueError(
            f"Reminder message is too long (max {MAX_MESSAGE_LENGTH} characters)."
        )
    return text


def create_reminder(
    user_id,
    guild_id,
    channel_id,
    when: str,
    message: str,
    *,
    timezone_name: str | None = None,
    now: datetime | None = None,
    max_per_user: int = MAX_REMINDERS_PER_USER,
    db_path=None,
) -> Reminder:
    """Parse ``when`` and persist a new reminder for ``user_id``.

    ``timezone_name`` overrides the user's saved preference when provided.
    Raises ``ValueError`` for invalid schedule/message and
    ``ReminderLimitError`` when the user is at the active reminder cap.
    """
    uid = _as_int(user_id)
    if uid is None or uid <= 0:
        raise ValueError("A Discord user is required to create a reminder.")
    gid = _as_int(guild_id) if guild_id is not None else None
    cid = _as_int(channel_id) if channel_id is not None else None
    text = validate_message(message)
    schedule = parse_schedule(when)

    if timezone_name is not None:
        tz_name = _coerce_timezone_name(timezone_name)
    else:
        tz_name = resolve_user_timezone(uid)
    tzinfo = resolve_timezone_info(tz_name)

    now_utc = _as_utc(now).replace(microsecond=0)
    if schedule.kind == "daily":
        assert schedule.hour is not None and schedule.minute is not None
        run_at_dt = next_daily_run(schedule.hour, schedule.minute, tzinfo, now_utc)
        run_at = _format_db_time(run_at_dt)
        hour, minute = schedule.hour, schedule.minute
    else:
        assert schedule.seconds is not None
        run_at_dt = now_utc + timedelta(seconds=schedule.seconds)
        run_at = _format_db_time(run_at_dt)
        hour = minute = None

    now_text = _format_db_time(now_utc)
    with closing(_connect(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            active = conn.execute(
                "SELECT COUNT(*) FROM reminders WHERE user_id = ? "
                "AND status IN ('pending', 'running', 'paused')",
                (uid,),
            ).fetchone()[0]
            if active >= max_per_user:
                raise ReminderLimitError(
                    f"You already have {max_per_user} active reminders — "
                    "cancel one first."
                )
            cursor = conn.execute(
                """INSERT INTO reminders
                   (user_id, guild_id, channel_id, message, kind, run_at,
                    timezone, hour, minute, status, attempts, max_attempts,
                    delivery_status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 0, ?, NULL, ?, ?)""",
                (
                    uid,
                    gid,
                    cid,
                    text,
                    schedule.kind,
                    run_at,
                    tz_name,
                    hour,
                    minute,
                    DEFAULT_MAX_ATTEMPTS,
                    now_text,
                    now_text,
                ),
            )
            reminder_id = cursor.lastrowid
            row = _fetch_row(conn, reminder_id)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    return _row_to_reminder(row)


_UNSET = object()


def list_reminders(
    user_id=None,
    *,
    guild_id=_UNSET,
    include_inactive: bool = False,
    limit: int = MAX_LIST_LIMIT,
    db_path=None,
) -> list[Reminder]:
    """Return active (or recent all-status) reminders, bounded and ordered.

    ``user_id=None`` lists for the whole guild and is for moderator commands
    only. Passing ``guild_id`` filters to that Discord server; omitting it
    lists across servers. Active reminders are ordered by next run time.
    """
    uid = _as_int(user_id) if user_id is not None else None
    gid = _as_int(guild_id) if guild_id is not _UNSET and guild_id is not None else None
    limit = max(1, min(int(limit or MAX_LIST_LIMIT), MAX_LIST_LIMIT))
    clauses = []
    params: list[object] = []
    if user_id is not None:
        if uid is None or uid <= 0:
            return []
        clauses.append("user_id = ?")
        params.append(uid)
    if guild_id is not _UNSET:
        if gid is None:
            clauses.append("guild_id IS NULL")
        else:
            clauses.append("guild_id = ?")
            params.append(gid)
    if not include_inactive:
        clauses.append("status IN ('pending', 'running', 'paused')")
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    order = (
        " ORDER BY CASE status "
        "WHEN 'pending' THEN 0 WHEN 'running' THEN 0 WHEN 'paused' THEN 1 "
        "WHEN 'failed' THEN 2 WHEN 'cancelled' THEN 3 ELSE 4 END, "
        "run_at, id LIMIT ?"
    )
    params.append(limit)
    with closing(_connect(db_path)) as conn:
        rows = conn.execute(
            f"SELECT * FROM reminders{where}{order}", tuple(params)
        ).fetchall()
    return [_row_to_reminder(row) for row in rows]


def get_reminder(reminder_id, *, db_path=None) -> Reminder | None:
    rid = _as_int(reminder_id)
    if rid is None:
        return None
    with closing(_connect(db_path)) as conn:
        row = _fetch_row(conn, rid)
    return _row_to_reminder(row) if row else None


def cancel_reminder(
    reminder_id,
    *,
    user_id,
    guild_id=None,
    is_moderator: bool = False,
    db_path=None,
    now: datetime | None = None,
) -> Reminder:
    """Cancel a reminder owned by ``user_id`` (or any owner for moderators).

    Guild scoping is strict: a reminder from another guild (or a guild
    reminder from a DM context) is reported as not found rather than leaking
    its existence. Cancel is idempotent for already cancelled rows.
    """
    rid = _as_int(reminder_id)
    owner_id = _as_int(user_id)
    if owner_id is None or owner_id <= 0:
        raise ReminderPermissionError("A Discord user is required.")
    if rid is None:
        raise ReminderNotFound("Reminder ID must be a positive number.")
    scope_guild = _as_int(guild_id) if guild_id is not None else None
    now_text = _format_db_time(_as_utc(now))
    with closing(_connect(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = _fetch_row(conn, rid)
            if row is None:
                raise ReminderNotFound(f"No reminder with ID {rid}.")
            reminder = _row_to_reminder(row)
            if reminder.guild_id != scope_guild:
                raise ReminderNotFound(f"No reminder with ID {rid}.")
            if reminder.user_id != owner_id and not is_moderator:
                raise ReminderPermissionError(
                    "You can only cancel your own reminders."
                )
            if reminder.status == "done":
                raise ReminderNotActive(
                    f"Reminder #{rid} has already been delivered."
                )
            if reminder.status != "cancelled":
                conn.execute(
                    "UPDATE reminders SET status = 'cancelled', updated_at = ? "
                    "WHERE id = ?",
                    (now_text, rid),
                )
            row = _fetch_row(conn, rid)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    return _row_to_reminder(row)


# ---------------------------------------------------------------------------
# Scheduler helpers
# ---------------------------------------------------------------------------


def recover_stale_running(*, db_path=None, now: datetime | None = None) -> int:
    """Return interrupted ``running`` rows to ``pending`` after a restart."""
    now_text = _format_db_time(_as_utc(now))
    with closing(_connect(db_path)) as conn:
        cursor = conn.execute(
            """UPDATE reminders
               SET status = 'pending',
                   delivery_status = 'interrupted',
                   updated_at = ?
               WHERE status = 'running'""",
            (now_text,),
        )
        conn.commit()
        return cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0


def _event_payload(reminder: Reminder, *, event: str, result=None, via=None,
                   error=None, timestamp=None) -> dict:
    return {
        "event": event,
        "reminder_id": reminder.id,
        "user_id": reminder.user_id,
        "guild_id": reminder.guild_id,
        "channel_id": reminder.channel_id,
        "kind": reminder.kind,
        "status": reminder.status,
        "delivery_status": reminder.delivery_status,
        "run_at": reminder.run_at,
        "attempt": reminder.attempts,
        "result": result,
        "via": via,
        "error": bounded_text(error, _EVENT_ERROR_LEN) if error else None,
        "message_preview": bounded_text(reminder.message, _EVENT_PREVIEW_LEN),
        "timestamp": timestamp
        or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def publish_reminder_event(event: dict, *, redis=None) -> bool:
    """LPUSH a bounded JSON event to ``reminder_events`` and trim to 1000.

    Never raises: Redis outages or unusual test doubles are logged and
    reported as ``False`` so reminder delivery is unaffected.
    """
    client = redis if redis is not None else redis_client
    if client is None:
        return False
    try:
        sanitized = dict(event) if isinstance(event, dict) else {"event": event}
        if "message_preview" in sanitized:
            sanitized["message_preview"] = bounded_text(
                sanitized.get("message_preview"), _EVENT_PREVIEW_LEN
            )
        if sanitized.get("error"):
            sanitized["error"] = bounded_text(
                sanitized.get("error"), _EVENT_ERROR_LEN
            )
        for key, value in list(sanitized.items()):
            if isinstance(value, str) and key not in (
                "event", "message_preview", "error", "timestamp", "run_at",
                "status", "delivery_status", "kind", "result", "via",
            ):
                sanitized[key] = bounded_text(value, 128)
        payload = json.dumps(sanitized, default=str, separators=(",", ":"))
        if len(payload.encode("utf-8")) > _EVENT_MAX_BYTES:
            trimmed = dict(sanitized)
            trimmed["message_preview"] = bounded_text(
                trimmed.get("message_preview", ""), 60
            )
            trimmed["error"] = bounded_text(trimmed.get("error") or "", 60) or None
            payload = json.dumps(trimmed, default=str, separators=(",", ":"))
        client.lpush(REMINDER_EVENTS_KEY, payload)
        try:
            client.ltrim(REMINDER_EVENTS_KEY, 0, REMINDER_EVENTS_MAX - 1)
        except Exception:
            # Test doubles or older clients may lack LTRIM; keep the bound
            # with RPOP when possible.
            try:
                for _ in range(REMINDER_EVENTS_MAX + 16):
                    if client.llen(REMINDER_EVENTS_KEY) <= REMINDER_EVENTS_MAX:
                        break
                    if client.rpop(REMINDER_EVENTS_KEY) is None:
                        break
            except Exception:
                pass
        return True
    except Exception as exc:
        logger.warning(
            "reminders.event_publish_failed error=%s", type(exc).__name__
        )
        return False


def claim_due(
    now: datetime | None = None,
    *,
    limit: int = 1,
    db_path=None,
    publish: bool = True,
) -> list[Reminder]:
    """Atomically claim due ``pending`` reminders for delivery.

    Uses ``BEGIN IMMEDIATE`` so concurrent schedulers (both bots) serialize
    selecting and marking rows ``running``; a row can only be claimed once.
    Attempts are incremented at claim time so a crash still counts as an
    attempt and the startup stale-run recovery cannot loop forever.
    """
    now_dt = _as_utc(now).replace(microsecond=0)
    now_text = _format_db_time(now_dt)
    limit = max(1, min(int(limit or 1), 100))
    claimed_rows = []
    with closing(_connect(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            due = conn.execute(
                """SELECT id FROM reminders
                   WHERE status = 'pending' AND run_at <= ?
                   ORDER BY run_at, id LIMIT ?""",
                (now_text, limit),
            ).fetchall()
            for (reminder_id,) in due:
                cursor = conn.execute(
                    """UPDATE reminders
                       SET status = 'running',
                           attempts = attempts + 1,
                           last_attempt = ?,
                           delivery_status = 'sending',
                           updated_at = ?
                       WHERE id = ? AND status = 'pending' AND run_at <= ?""",
                    (now_text, now_text, reminder_id, now_text),
                )
                if not cursor.rowcount:
                    continue
                row = _fetch_row(conn, reminder_id)
                if row is not None:
                    claimed_rows.append(row)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    claimed = [_row_to_reminder(row) for row in claimed_rows]
    if publish:
        timestamp = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        for reminder in claimed:
            publish_reminder_event(
                _event_payload(
                    reminder, event="attempt", timestamp=timestamp
                )
            )
    return claimed


def _retry_backoff_seconds(attempt: int) -> int:
    attempt = max(1, attempt)
    return min(
        RETRY_BACKOFF_BASE_SECONDS * (2 ** (attempt - 1)),
        MAX_RETRY_BACKOFF_SECONDS,
    )


def record_delivery(
    reminder_id,
    *,
    delivered: bool,
    via: str | None = None,
    error: str | None = None,
    now: datetime | None = None,
    db_path=None,
    publish: bool = True,
) -> Reminder | None:
    """Record a delivery result and advance/retry/fail the reminder.

    Successful one-off reminders become ``done``. Successful daily reminders
    advance to the next local occurrence. Failed one-offs retry with
    exponential backoff until ``max_attempts`` then become ``failed``. Failed
    daily reminders still advance to the next occurrence and record the
    failure in ``delivery_status`` so one bad occurrence cannot wedge the
    schedule.
    """
    rid = _as_int(reminder_id)
    if rid is None:
        return None
    now_dt = _as_utc(now).replace(microsecond=0)
    now_text = _format_db_time(now_dt)
    event_result = None
    error_text = bounded_text(error, _EVENT_ERROR_LEN) if error else None
    with closing(_connect(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = _fetch_row(conn, rid)
            if row is None:
                conn.rollback()
                return None
            reminder = _row_to_reminder(row)
            already_cancelled = reminder.status == "cancelled"
            if delivered:
                if reminder.kind == "daily" and not already_cancelled:
                    next_run = next_daily_run(
                        int(reminder.hour or 0),
                        int(reminder.minute or 0),
                        reminder.timezone,
                        now_dt,
                    )
                    conn.execute(
                        """UPDATE reminders
                           SET status = 'pending', run_at = ?, attempts = 0,
                               delivery_status = 'delivered', last_run = ?,
                               last_attempt = ?, updated_at = ?
                           WHERE id = ?""",
                        (_format_db_time(next_run), now_text, now_text,
                         now_text, rid),
                    )
                else:
                    conn.execute(
                        """UPDATE reminders
                           SET status = CASE WHEN status = 'cancelled'
                                             THEN 'cancelled' ELSE 'done' END,
                               delivery_status = 'delivered', last_run = ?,
                               last_attempt = ?, updated_at = ?
                           WHERE id = ?""",
                        (now_text, now_text, now_text, rid),
                    )
                event_result = "delivered"
            elif reminder.kind == "daily":
                next_run = next_daily_run(
                    int(reminder.hour or 0),
                    int(reminder.minute or 0),
                    reminder.timezone,
                    now_dt,
                )
                conn.execute(
                    """UPDATE reminders
                       SET status = 'pending', run_at = ?, attempts = 0,
                           delivery_status = 'failed', last_attempt = ?,
                           updated_at = ?
                       WHERE id = ?""",
                    (_format_db_time(next_run), now_text, now_text, rid),
                )
                event_result = "failed"
            else:
                attempt_num = (
                    reminder.attempts
                    if reminder.status == "running"
                    else reminder.attempts + 1
                )
                if attempt_num >= reminder.max_attempts:
                    conn.execute(
                        """UPDATE reminders
                           SET status = 'failed', attempts = ?,
                               delivery_status = 'failed', last_attempt = ?,
                               updated_at = ?
                           WHERE id = ?""",
                        (attempt_num, now_text, now_text, rid),
                    )
                    event_result = "failed"
                else:
                    retry_at = now_dt + timedelta(
                        seconds=_retry_backoff_seconds(attempt_num)
                    )
                    conn.execute(
                        """UPDATE reminders
                           SET status = 'pending', attempts = ?, run_at = ?,
                               delivery_status = 'failed', last_attempt = ?,
                               updated_at = ?
                           WHERE id = ?""",
                        (
                            attempt_num,
                            _format_db_time(retry_at),
                            now_text,
                            now_text,
                            rid,
                        ),
                    )
                    event_result = "retry"
            row = _fetch_row(conn, rid)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    updated = _row_to_reminder(row)
    if publish and updated is not None:
        timestamp = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        publish_reminder_event(
            _event_payload(
                updated,
                event="delivery",
                result=event_result,
                via=via,
                error=None if delivered else error_text,
                timestamp=timestamp,
            )
        )
    return updated
