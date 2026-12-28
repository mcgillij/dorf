"""Shared per-user preferences: timezone, units, and weather location.

The store lives in ``preferences.db`` under ``client/`` (override with the
``PREFERENCES_DB`` environment variable) so existing backup/startup discovery
can find it. Location/country values are also written to the legacy news
``users`` table by ``NewsAgent.update_location``; reads fall back to that table
when a user has no shared row yet.
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from bot import constants
from bot.language import AUTO_LANGUAGE, validate_language_preference
from bot.migrations import Migration, add_column_if_missing, apply_migrations

logger = logging.getLogger(__name__)

PREFERENCES_DB_NAME = "preferences.db"
DEFAULT_PREFERENCES_DB = Path(__file__).resolve().parents[1] / PREFERENCES_DB_NAME
PREFERENCES_DB = DEFAULT_PREFERENCES_DB

UNITS_METRIC = "metric"
UNITS_IMPERIAL = "imperial"
VALID_UNITS = (UNITS_METRIC, UNITS_IMPERIAL)

MAX_LOCATION_LEN = 100
LOCATION_ERROR = (
    "Location/country may only contain letters, numbers, spaces, "
    "and , . ' ( ) - _ characters."
)
_LOCATION_PATTERN = re.compile(r"^[\w\s,.'()\-]+$", re.UNICODE)
_TIMEZONE_PATTERN = re.compile(r"^[A-Za-z0-9_+\-/]+$")
_TIMEZONE_ERROR = (
    "Unknown timezone. Use an IANA name such as Europe/London, or auto."
)

def _add_language_column(conn: sqlite3.Connection) -> None:
    add_column_if_missing(conn, "user_preferences", "language", "TEXT")


PREFERENCES_MIGRATIONS = (
    Migration(
        1,
        "create_user_preferences",
        sql="""\
            CREATE TABLE IF NOT EXISTS user_preferences (
                user_id INTEGER PRIMARY KEY,
                timezone TEXT,
                units TEXT NOT NULL DEFAULT 'metric'
                    CHECK(units IN ('metric', 'imperial')),
                location TEXT,
                country TEXT,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """,
    ),
    Migration(
        2,
        "add_language_preference",
        apply=_add_language_column,
    ),
)


@dataclass(frozen=True)
class UserPreferences:
    """Validated preferences for one user; defaults are safe for chat."""

    user_id: int | None = None
    timezone: str | None = None
    units: str = UNITS_METRIC
    location: str | None = None
    country: str | None = None
    language: str = AUTO_LANGUAGE
    updated_at: str | None = None


def resolve_db_path(db_path=None) -> str:
    """Resolve the active preferences database path (argument, env, default)."""
    if db_path is not None:
        return str(db_path)
    env_path = os.getenv("PREFERENCES_DB", "").strip()
    if env_path:
        return env_path
    return str(PREFERENCES_DB)


def _open_db(path: str) -> sqlite3.Connection:
    # Lazy import avoids a cycle when bot.db registers PREFERENCES_MIGRATIONS.
    from bot.db import open_db

    return open_db(path)


def _connect(db_path=None) -> sqlite3.Connection:
    path = resolve_db_path(db_path)
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = _open_db(path)
    try:
        apply_migrations(
            conn,
            PREFERENCES_MIGRATIONS,
            PREFERENCES_DB_NAME,
            path=path,
        )
    except Exception:
        conn.close()
        raise
    return conn


def init_preferences_db(db_path=None) -> None:
    """Create or migrate the preferences database."""
    with closing(_connect(db_path)):
        pass


def _coerce_user_id(value) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        user_id = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return user_id if user_id > 0 else None


def validate_timezone(value) -> str | None:
    """Validate an IANA timezone name. Empty/None/auto means system local."""
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.casefold() == "auto":
        return None
    if (
        len(text) > 100
        or ".." in text
        or not _TIMEZONE_PATTERN.fullmatch(text)
    ):
        raise ValueError(_TIMEZONE_ERROR)
    try:
        ZoneInfo(text)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise ValueError(_TIMEZONE_ERROR) from None
    return text


def validate_units(value) -> str:
    """Normalize units to metric or imperial (empty resets to metric)."""
    text = "" if value is None else str(value).strip().casefold()
    if text in ("", UNITS_METRIC):
        return UNITS_METRIC
    if text == UNITS_IMPERIAL:
        return UNITS_IMPERIAL
    raise ValueError("Units must be 'metric' or 'imperial'.")


def validate_location(
    value, *, field: str = "Location", allow_empty: bool = True
) -> str | None:
    """Validate a location/country string before URL interpolation."""
    if value is None:
        if allow_empty:
            return None
        raise ValueError(LOCATION_ERROR)
    text = str(value).strip()
    if not text:
        if allow_empty:
            return None
        raise ValueError(LOCATION_ERROR)
    if len(text) > MAX_LOCATION_LEN or not _LOCATION_PATTERN.fullmatch(text):
        raise ValueError(LOCATION_ERROR)
    return text


def validate_country(value, *, allow_empty: bool = True) -> str | None:
    return validate_location(value, field="Country", allow_empty=allow_empty)


def get_legacy_location(user_id, news_db_path=None) -> tuple[str | None, str | None]:
    """Read location/country from the legacy news users table if it exists."""
    uid = _coerce_user_id(user_id)
    if uid is None:
        return (None, None)
    path = str(news_db_path) if news_db_path is not None else str(constants.NEWS_DB)
    if not path or path == ":memory:" or not os.path.isfile(path):
        return (None, None)
    try:
        with closing(_open_db(path)) as conn:
            columns = {
                row[1] for row in conn.execute("PRAGMA table_info(users)").fetchall()
            }
            if not {"location", "country"} <= columns:
                return (None, None)
            row = conn.execute(
                "SELECT location, country FROM users WHERE user_id = ?",
                (uid,),
            ).fetchone()
    except (sqlite3.Error, OSError) as exc:
        logger.warning(
            "preferences.legacy_read_failed error=%s", type(exc).__name__
        )
        return (None, None)
    if not row:
        return (None, None)
    location = str(row[0]).strip() if row[0] else None
    country = str(row[1]).strip() if row[1] else None
    return (location or None, country or None)


def _fetch_row(user_id: int, path: str) -> UserPreferences | None:
    if path != ":memory:" and not os.path.isfile(path):
        return None
    try:
        with closing(_connect(path)) as conn:
            row = conn.execute(
                """SELECT timezone, units, location, country, language, updated_at
                   FROM user_preferences WHERE user_id = ?""",
                (user_id,),
            ).fetchone()
    except (sqlite3.Error, OSError) as exc:
        logger.warning("preferences.read_failed error=%s", type(exc).__name__)
        return None
    if not row:
        return None
    tz_name, units, location, country, language_value, updated_at = row
    try:
        language = validate_language_preference(language_value)
    except ValueError:
        language = AUTO_LANGUAGE
    return UserPreferences(
        user_id=user_id,
        timezone=tz_name or None,
        units=units if units in VALID_UNITS else UNITS_METRIC,
        location=location or None,
        country=country or None,
        language=language,
        updated_at=updated_at or None,
    )


def get_preferences(
    user_id, db_path=None, *, news_db_path=None
) -> UserPreferences:
    """Return a user's preferences, falling back to legacy news location data."""
    uid = _coerce_user_id(user_id)
    if uid is None:
        return UserPreferences()
    path = resolve_db_path(db_path)
    prefs = _fetch_row(uid, path)
    if prefs is None:
        location, country = get_legacy_location(uid, news_db_path)
        return UserPreferences(
            user_id=uid,
            location=location,
            country=country,
        )
    if prefs.location is None and prefs.country is None:
        location, country = get_legacy_location(uid, news_db_path)
        if location is not None or country is not None:
            prefs = replace(prefs, location=location, country=country)
    return prefs


def set_preferences(user_id, db_path=None, **fields) -> UserPreferences:
    """Validate and persist a subset of timezone/units/location/country/language."""
    uid = _coerce_user_id(user_id)
    if uid is None:
        raise ValueError("user_id must be a positive integer")
    allowed = {"timezone", "units", "location", "country", "language"}
    unknown = sorted(set(fields) - allowed)
    if unknown:
        raise ValueError(f"Unknown preference field(s): {', '.join(unknown)}")

    updates = {}
    if "timezone" in fields:
        updates["timezone"] = validate_timezone(fields["timezone"])
    if "units" in fields:
        updates["units"] = validate_units(fields["units"])
    if "location" in fields:
        updates["location"] = validate_location(fields["location"])
    if "country" in fields:
        updates["country"] = validate_country(fields["country"])
    if "language" in fields:
        updates["language"] = validate_language_preference(fields["language"])

    path = resolve_db_path(db_path)
    updated_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    with closing(_connect(path)) as conn:
        conn.execute(
            """INSERT OR IGNORE INTO user_preferences
               (user_id, timezone, units, location, country, language, updated_at)
               VALUES (?, NULL, 'metric', NULL, NULL, 'auto', ?)""",
            (uid, updated_at),
        )
        if updates:
            assignments = ", ".join(f"{name} = ?" for name in updates)
            conn.execute(
                f"UPDATE user_preferences SET {assignments}, updated_at = ? "
                "WHERE user_id = ?",
                (*updates.values(), updated_at, uid),
            )
        else:
            conn.execute(
                "UPDATE user_preferences SET updated_at = ? WHERE user_id = ?",
                (updated_at, uid),
            )
        conn.commit()
    prefs = _fetch_row(uid, path)
    return prefs or UserPreferences(user_id=uid, updated_at=updated_at)
