"""Persistent voice operations controls, runtime settings, metrics and transcripts.

The store lives in ``voice_ops.db`` under ``client/`` (override with the
``VOICE_OPS_DB`` environment variable) and uses the shared migration ledger
from :mod:`bot.migrations` for ordered schema updates and pre-migration
backups. It holds:

- ``voice_user_controls``: per-user voice opt-out / mute flags.
- ``voice_settings``: bounded runtime overrides for voice behaviour. Environment
  variables remain the defaults (``VOICE_RELAY_ENABLED``, ``VOICE_MUTED``,
  ``VOICE_SESSION_TTL_S``, ``VOICE_SPEECH_MAX_AGE_S``,
  ``VOICE_BARGE_IN_MODE`` and the optional
  ``VOICE_WAKE_ALIASES_DERF`` / ``VOICE_WAKE_ALIASES_NIC``).
- ``voice_metrics``: lifetime counters incremented by the voice workers.

Transcript pagination reads ``voice_responses.db`` (override with
``VOICE_RESPONSES_DB``) without writing to it. The module is synchronous so
Discord commands can call it through ``asyncio.to_thread`` and the separate
whisper process can call it directly. Database errors are logged by type only;
no audio or transcript content is ever logged here.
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
from typing import Any

from bot.migrations import Migration, add_column_if_missing, apply_migrations

logger = logging.getLogger(__name__)

VOICE_OPS_DB_NAME = "voice_ops.db"
DEFAULT_VOICE_OPS_DB = Path(__file__).resolve().parents[1] / VOICE_OPS_DB_NAME
VOICE_OPS_DB = DEFAULT_VOICE_OPS_DB

TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
UTC = timezone.utc

MAX_WAKE_ALIASES = 8
MAX_WAKE_ALIAS_LENGTH = 24
_WAKE_ALIAS_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,23}$")
_METRIC_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_.:-]{0,63}$")
MAX_METRIC_INCREMENT = 1000

DEFAULT_TRANSCRIPT_PAGE_SIZE = 10
MAX_TRANSCRIPT_PAGE_SIZE = 25
TRANSCRIPT_PREVIEW_LENGTH = 120

BARGE_IN_MODE_STOP_PHRASE_ONLY = "stop_phrase_only"
BARGE_IN_MODE_BARGE_IN = "barge_in"
BARGE_IN_MODE_DEFAULT = BARGE_IN_MODE_STOP_PHRASE_ONLY
BARGE_IN_MODES = (BARGE_IN_MODE_STOP_PHRASE_ONLY, BARGE_IN_MODE_BARGE_IN)
_BARGE_IN_MODE_ALIASES = {
    "stop_phrase": BARGE_IN_MODE_STOP_PHRASE_ONLY,
    "stop_only": BARGE_IN_MODE_STOP_PHRASE_ONLY,
    "off": BARGE_IN_MODE_STOP_PHRASE_ONLY,
    "false": BARGE_IN_MODE_STOP_PHRASE_ONLY,
    "0": BARGE_IN_MODE_STOP_PHRASE_ONLY,
    "bargein": BARGE_IN_MODE_BARGE_IN,
    "barge": BARGE_IN_MODE_BARGE_IN,
    "on": BARGE_IN_MODE_BARGE_IN,
    "true": BARGE_IN_MODE_BARGE_IN,
    "1": BARGE_IN_MODE_BARGE_IN,
}

BASE_WAKE_NAMES = {
    "derf": ("derf", "derfbot", "dorf", "dwarf"),
    "nic": ("nic", "nick", "nicole", "nikky", "nik"),
}

VOICE_OPS_MIGRATIONS = (
    Migration(
        1,
        "create_voice_user_controls",
        sql="""
            CREATE TABLE IF NOT EXISTS voice_user_controls (
                user_id INTEGER PRIMARY KEY,
                opted_out INTEGER NOT NULL DEFAULT 0
            )
        """,
    ),
    Migration(
        2,
        "add_voice_control_flags",
        apply=lambda conn: (
            add_column_if_missing(
                conn, "voice_user_controls", "muted", "INTEGER NOT NULL DEFAULT 0"
            ),
            add_column_if_missing(conn, "voice_user_controls", "updated_by", "INTEGER"),
            add_column_if_missing(conn, "voice_user_controls", "updated_at", "TEXT"),
        ),
    ),
    Migration(
        3,
        "create_voice_settings",
        sql="""
            CREATE TABLE IF NOT EXISTS voice_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_by INTEGER,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """,
    ),
    Migration(
        4,
        "create_voice_metrics",
        sql="""
            CREATE TABLE IF NOT EXISTS voice_metrics (
                metric TEXT PRIMARY KEY,
                count INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """,
    ),
)


@dataclass(frozen=True)
class SettingSpec:
    key: str
    kind: str
    env_var: str | None
    default: str
    description: str
    min_value: int | None = None
    max_value: int | None = None
    choices: tuple[str, ...] | None = None


SETTING_SPECS: tuple[SettingSpec, ...] = (
    SettingSpec(
        "relay_enabled",
        "bool",
        "VOICE_RELAY_ENABLED",
        "true",
        "Relay Discord text replies into the voice channel",
    ),
    SettingSpec(
        "muted",
        "bool",
        "VOICE_MUTED",
        "false",
        "Mute all voice playback and relay output",
    ),
    SettingSpec(
        "session_ttl_s",
        "int",
        "VOICE_SESSION_TTL_S",
        "60",
        "Follow-up routing session TTL in seconds",
        min_value=1,
        max_value=3600,
    ),
    SettingSpec(
        "speech_max_age_s",
        "int",
        "VOICE_SPEECH_MAX_AGE_S",
        "300",
        "Maximum age in seconds before queued speech expires",
        min_value=1,
        max_value=86400,
    ),
    SettingSpec(
        "barge_in_mode",
        "choice",
        "VOICE_BARGE_IN_MODE",
        BARGE_IN_MODE_DEFAULT,
        "Playback interruption mode: stop_phrase_only or barge_in",
        choices=BARGE_IN_MODES,
    ),
    SettingSpec(
        "derf_wake_aliases",
        "aliases",
        "VOICE_WAKE_ALIASES_DERF",
        "",
        "Extra comma-separated wake names for Derf",
    ),
    SettingSpec(
        "nic_wake_aliases",
        "aliases",
        "VOICE_WAKE_ALIASES_NIC",
        "",
        "Extra comma-separated wake names for Nic",
    ),
)
SETTING_SPECS_BY_KEY = {spec.key: spec for spec in SETTING_SPECS}


@dataclass(frozen=True)
class UserVoiceControl:
    user_id: int
    opted_out: bool = False
    muted: bool = False
    updated_by: int | None = None
    updated_at: str | None = None


@dataclass(frozen=True)
class TranscriptEntry:
    id: int
    user_id: str
    message: str
    datetime: str
    trace_id: str | None = None


@dataclass(frozen=True)
class TranscriptPage:
    page: int
    page_size: int
    total: int
    entries: tuple[TranscriptEntry, ...]

    @property
    def total_pages(self) -> int:
        return max(1, (self.total + self.page_size - 1) // self.page_size)


# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------


def resolve_db_path(db_path=None) -> str:
    """Resolve the active voice operations database path."""
    if db_path is not None:
        return str(db_path)
    env_path = os.getenv("VOICE_OPS_DB", "").strip()
    if env_path:
        return env_path
    return str(VOICE_OPS_DB)


def resolve_transcripts_db_path(db_path=None) -> str:
    """Resolve the voice_responses database path for transcript browsing."""
    if db_path is not None:
        return str(db_path)
    env_path = os.getenv("VOICE_RESPONSES_DB", "").strip()
    if env_path:
        return env_path
    return "voice_responses.db"


def _connect(db_path=None) -> sqlite3.Connection:
    # Lazy import avoids a cycle when bot.db registers VOICE_OPS_MIGRATIONS.
    from bot.db import open_db

    path = resolve_db_path(db_path)
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = open_db(path)
    conn.row_factory = sqlite3.Row
    try:
        apply_migrations(
            conn,
            VOICE_OPS_MIGRATIONS,
            VOICE_OPS_DB_NAME,
            path=path,
        )
    except Exception:
        conn.close()
        raise
    return conn


def init_voice_ops_db(db_path=None) -> None:
    """Create or migrate the voice operations database."""
    with closing(_connect(db_path)):
        pass


def _now_text() -> str:
    return datetime.now(UTC).strftime(TIME_FORMAT)


def _coerce_user_id(value) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        user_id = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return user_id if user_id > 0 else None


def _coerce_optional_id(value) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if parsed > 0 else None


# ---------------------------------------------------------------------------
# Per-user controls
# ---------------------------------------------------------------------------


def get_user_control(user_id, *, db_path=None) -> UserVoiceControl | None:
    """Return the stored voice control row for ``user_id``, if any."""
    uid = _coerce_user_id(user_id)
    if uid is None:
        return None
    try:
        with closing(_connect(db_path)) as conn:
            row = conn.execute(
                "SELECT user_id, opted_out, muted, updated_by, updated_at "
                "FROM voice_user_controls WHERE user_id = ?",
                (uid,),
            ).fetchone()
    except Exception as exc:
        logger.warning("voice_ops.user_control_read_failed error=%s", type(exc).__name__)
        return None
    if row is None:
        return None
    return UserVoiceControl(
        user_id=int(row["user_id"]),
        opted_out=bool(row["opted_out"]),
        muted=bool(row["muted"]),
        updated_by=_coerce_optional_id(row["updated_by"]),
        updated_at=row["updated_at"],
    )


def set_user_control(
    user_id,
    *,
    opted_out: bool | None = None,
    muted: bool | None = None,
    updated_by=None,
    db_path=None,
) -> UserVoiceControl:
    """Update one or both per-user flags, preserving unspecified values."""
    uid = _coerce_user_id(user_id)
    if uid is None:
        raise ValueError("A valid Discord user ID is required.")
    if opted_out is None and muted is None:
        raise ValueError("Specify opted_out and/or muted.")
    existing = get_user_control(uid, db_path=db_path)
    current_opted_out = existing.opted_out if existing else False
    current_muted = existing.muted if existing else False
    new_opted_out = current_opted_out if opted_out is None else bool(opted_out)
    new_muted = current_muted if muted is None else bool(muted)
    actor = _coerce_optional_id(updated_by)
    updated_at = _now_text()
    with closing(_connect(db_path)) as conn:
        conn.execute(
            """
            INSERT INTO voice_user_controls
                (user_id, opted_out, muted, updated_by, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                opted_out = excluded.opted_out,
                muted = excluded.muted,
                updated_by = excluded.updated_by,
                updated_at = excluded.updated_at
            """,
            (
                uid,
                1 if new_opted_out else 0,
                1 if new_muted else 0,
                actor,
                updated_at,
            ),
        )
        conn.commit()
    return UserVoiceControl(
        user_id=uid,
        opted_out=new_opted_out,
        muted=new_muted,
        updated_by=actor,
        updated_at=updated_at,
    )


def set_user_optout(
    user_id, opted_out: bool, *, updated_by=None, db_path=None
) -> UserVoiceControl:
    """Set or clear full voice opt-out for one user."""
    return set_user_control(
        user_id,
        opted_out=bool(opted_out),
        updated_by=updated_by,
        db_path=db_path,
    )


def set_user_muted(
    user_id, muted: bool, *, updated_by=None, db_path=None
) -> UserVoiceControl:
    """Set or clear the per-user relay mute flag."""
    return set_user_control(
        user_id,
        muted=bool(muted),
        updated_by=updated_by,
        db_path=db_path,
    )


def is_user_opted_out(user_id, *, db_path=None) -> bool:
    """True when this user asked voice capture/transcripts/replies to ignore them."""
    control = get_user_control(user_id, db_path=db_path)
    return bool(control and control.opted_out)


def is_user_relay_suppressed(user_id, *, db_path=None) -> bool:
    """True when this user opted out or muted per-user voice relay."""
    control = get_user_control(user_id, db_path=db_path)
    return bool(control and (control.opted_out or control.muted))


# ---------------------------------------------------------------------------
# Runtime settings
# ---------------------------------------------------------------------------


def _parse_bool(value, *, key: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if not isinstance(value, str):
        raise ValueError(f"{key} must be a boolean (on/off, true/false).")
    text = value.strip().lower()
    if text in ("1", "true", "on", "yes", "enable", "enabled"):
        return True
    if text in ("0", "false", "off", "no", "disable", "disabled"):
        return False
    raise ValueError(f"{key} must be a boolean (on/off, true/false).")


def _normalize_aliases(value, *, key: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{key} must be a comma-separated list of names.")
    raw = value.strip()
    if not raw:
        return ""
    aliases: list[str] = []
    seen: set[str] = set()
    for part in raw.split(","):
        name = part.strip()
        if not name:
            continue
        if (
            len(name) > MAX_WAKE_ALIAS_LENGTH
            or not _WAKE_ALIAS_PATTERN.fullmatch(name)
        ):
            raise ValueError(
                f"{key} entries must be 1-{MAX_WAKE_ALIAS_LENGTH} letters, digits, "
                "underscores or hyphens and start with a letter."
            )
        lowered = name.casefold()
        if lowered in seen:
            continue
        seen.add(lowered)
        aliases.append(name)
    if len(aliases) > MAX_WAKE_ALIASES:
        raise ValueError(f"{key} allows at most {MAX_WAKE_ALIASES} names.")
    return ",".join(aliases)


def validate_setting(key: str, value: Any) -> str:
    """Validate a setting value and return its canonical string form."""
    spec = SETTING_SPECS_BY_KEY.get(str(key or "").strip())
    if spec is None:
        available = ", ".join(SETTING_SPECS_BY_KEY)
        raise ValueError(f"Unknown setting '{key}'. Available: {available}.")
    if spec.kind == "bool":
        return "true" if _parse_bool(value, key=spec.key) else "false"
    if spec.kind == "int":
        if isinstance(value, bool):
            raise ValueError(f"{spec.key} must be an integer.")
        if isinstance(value, int):
            parsed = value
        elif isinstance(value, str):
            text = value.strip()
            try:
                parsed = int(text)
            except ValueError:
                raise ValueError(f"{spec.key} must be an integer.") from None
        else:
            raise ValueError(f"{spec.key} must be an integer.")
        if spec.min_value is not None and parsed < spec.min_value:
            raise ValueError(f"{spec.key} must be >= {spec.min_value}.")
        if spec.max_value is not None and parsed > spec.max_value:
            raise ValueError(f"{spec.key} must be <= {spec.max_value}.")
        return str(parsed)
    if spec.kind == "choice":
        if isinstance(value, bool):
            if spec.key == "barge_in_mode":
                return BARGE_IN_MODE_BARGE_IN if value else BARGE_IN_MODE_STOP_PHRASE_ONLY
            raise ValueError(f"{spec.key} must be one of: {', '.join(spec.choices or ())}.")
        if not isinstance(value, str):
            raise ValueError(f"{spec.key} must be one of: {', '.join(spec.choices or ())}.")
        normalized = value.strip().lower().replace("-", "_").replace(" ", "_")
        normalized = _BARGE_IN_MODE_ALIASES.get(normalized, normalized)
        choices = spec.choices or ()
        if normalized not in choices:
            raise ValueError(f"{spec.key} must be one of: {', '.join(choices)}.")
        return normalized
    if spec.kind == "aliases":
        return _normalize_aliases(value, key=spec.key)
    raise ValueError(f"Unsupported setting type for '{spec.key}'.")


def _env_default(key: str) -> tuple[str, str]:
    """Return (validated value, source) for a setting's environment default."""
    spec = SETTING_SPECS_BY_KEY[key]
    raw = os.getenv(spec.env_var, "").strip() if spec.env_var else ""
    if raw:
        try:
            return validate_setting(key, raw), "env"
        except ValueError:
            logger.warning("voice_ops.invalid_env_default key=%s", key)
    return validate_setting(key, spec.default), "default"


def _stored_setting(key: str, *, db_path=None) -> str | None:
    try:
        with closing(_connect(db_path)) as conn:
            row = conn.execute(
                "SELECT value FROM voice_settings WHERE key = ?", (key,)
            ).fetchone()
    except Exception as exc:
        logger.warning("voice_ops.setting_read_failed key=%s error=%s", key, type(exc).__name__)
        return None
    if row is None:
        return None
    try:
        return validate_setting(key, row["value"])
    except ValueError:
        logger.warning("voice_ops.invalid_stored_setting key=%s", key)
        return None


def get_setting(key: str, *, db_path=None) -> str:
    """Return the effective value for ``key`` (DB override, env, then default)."""
    if key not in SETTING_SPECS_BY_KEY:
        available = ", ".join(SETTING_SPECS_BY_KEY)
        raise ValueError(f"Unknown setting '{key}'. Available: {available}.")
    stored = _stored_setting(key, db_path=db_path)
    if stored is not None:
        return stored
    return _env_default(key)[0]


def get_setting_with_source(key: str, *, db_path=None) -> tuple[str, str]:
    """Return ``(value, source)`` where source is override/env/default."""
    if key not in SETTING_SPECS_BY_KEY:
        raise ValueError(f"Unknown setting '{key}'.")
    stored = _stored_setting(key, db_path=db_path)
    if stored is not None:
        return stored, "override"
    return _env_default(key)


def set_setting(key: str, value: Any, *, updated_by=None, db_path=None) -> str:
    """Validate and persist a runtime override. Returns the canonical value."""
    canonical = validate_setting(key, value)
    actor = _coerce_optional_id(updated_by)
    updated_at = _now_text()
    with closing(_connect(db_path)) as conn:
        conn.execute(
            """
            INSERT INTO voice_settings (key, value, updated_by, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_by = excluded.updated_by,
                updated_at = excluded.updated_at
            """,
            (key, canonical, actor, updated_at),
        )
        conn.commit()
    return canonical


def reset_setting(key: str, *, updated_by=None, db_path=None) -> str:
    """Remove any stored override, returning the restored effective value."""
    if key not in SETTING_SPECS_BY_KEY:
        raise ValueError(f"Unknown setting '{key}'.")
    with closing(_connect(db_path)) as conn:
        conn.execute("DELETE FROM voice_settings WHERE key = ?", (key,))
        conn.commit()
    return get_setting(key, db_path=db_path)


def describe_settings(*, db_path=None) -> list[dict[str, Any]]:
    """Return effective settings with source and default for admin display."""
    described: list[dict[str, Any]] = []
    for spec in SETTING_SPECS:
        value, source = get_setting_with_source(spec.key, db_path=db_path)
        default_value, _default_source = _env_default(spec.key)
        described.append(
            {
                "key": spec.key,
                "value": value,
                "source": source,
                "default": spec.default,
                "env_default": default_value,
                "env_var": spec.env_var,
                "description": spec.description,
                "min": spec.min_value,
                "max": spec.max_value,
                "choices": list(spec.choices) if spec.choices else None,
            }
        )
    return described


def _get_bool_setting(key: str, *, db_path=None) -> bool:
    try:
        value = get_setting(key, db_path=db_path)
    except Exception as exc:
        logger.warning("voice_ops.setting_fallback key=%s error=%s", key, type(exc).__name__)
        value = _env_default(key)[0]
    return value == "true"


def get_relay_enabled(*, db_path=None) -> bool:
    """Whether Discord text replies are relayed to voice."""
    return _get_bool_setting("relay_enabled", db_path=db_path)


def get_muted(*, db_path=None) -> bool:
    """Whether global voice output is muted."""
    return _get_bool_setting("muted", db_path=db_path)


def get_session_ttl_s(*, default=None, db_path=None) -> int:
    """Effective follow-up routing session TTL in seconds."""
    stored = _stored_setting("session_ttl_s", db_path=db_path)
    if stored is not None:
        return int(stored)
    if default is not None:
        try:
            return max(1, min(int(default), 3600))
        except (TypeError, ValueError):
            pass
    return int(get_setting("session_ttl_s", db_path=db_path))


def get_speech_max_age_s(*, default=None, db_path=None) -> int:
    """Effective maximum speech age in seconds."""
    stored = _stored_setting("speech_max_age_s", db_path=db_path)
    if stored is not None:
        return int(stored)
    if default is not None:
        try:
            return max(1, min(int(default), 86400))
        except (TypeError, ValueError):
            pass
    return int(get_setting("speech_max_age_s", db_path=db_path))


def get_speech_max_age_us(*, default=None, db_path=None) -> int:
    """Effective maximum speech age in microseconds."""
    if default is not None and _stored_setting("speech_max_age_s", db_path=db_path) is None:
        try:
            return max(1, int(default))
        except (TypeError, ValueError):
            pass
    return get_speech_max_age_s(db_path=db_path) * 1_000_000


def get_barge_in_mode(*, db_path=None) -> str:
    """Effective playback interruption mode (``stop_phrase_only`` or ``barge_in``)."""
    try:
        return get_setting("barge_in_mode", db_path=db_path)
    except Exception as exc:
        logger.warning("voice_ops.barge_in_mode_failed error=%s", type(exc).__name__)
        return BARGE_IN_MODE_DEFAULT


def get_barge_in_enabled(*, db_path=None) -> bool:
    """Boolean alias for ``get_barge_in_mode(...) == 'barge_in'``."""
    return get_barge_in_mode(db_path=db_path) == BARGE_IN_MODE_BARGE_IN


def barge_in_enabled(*, db_path=None) -> bool:
    """Short boolean alias used by callers and tests."""
    return get_barge_in_enabled(db_path=db_path)


def get_wake_aliases(persona: str, *, db_path=None) -> tuple[str, ...]:
    """Extra wake names configured for ``persona`` (derf/nic)."""
    key = f"{str(persona or '').strip().lower()}_wake_aliases"
    if key not in SETTING_SPECS_BY_KEY:
        return ()
    try:
        value = get_setting(key, db_path=db_path)
    except Exception as exc:
        logger.warning("voice_ops.wake_aliases_failed persona=%s error=%s", persona, type(exc).__name__)
        return ()
    if not value:
        return ()
    return tuple(part for part in value.split(",") if part)


def effective_wake_names(persona: str, *, db_path=None) -> tuple[str, ...]:
    """Return built-in wake names plus configured aliases for one persona."""
    name = str(persona or "").strip().lower()
    base = BASE_WAKE_NAMES.get(name, ())
    aliases = get_wake_aliases(name, db_path=db_path)
    result: list[str] = []
    seen: set[str] = set()
    for item in (*base, *aliases):
        lowered = item.casefold()
        if lowered not in seen:
            seen.add(lowered)
            result.append(item)
    return tuple(result)


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------


def increment_metric(metric: str, amount: int = 1, *, db_path=None) -> bool:
    """Atomically add to a persisted voice counter; never raises."""
    if not isinstance(metric, str) or not _METRIC_NAME_PATTERN.fullmatch(metric):
        logger.warning("voice_ops.invalid_metric_name")
        return False
    if isinstance(amount, bool) or not isinstance(amount, int) or not (1 <= amount <= MAX_METRIC_INCREMENT):
        logger.warning("voice_ops.invalid_metric_amount metric=%s", metric)
        return False
    try:
        with closing(_connect(db_path)) as conn:
            conn.execute(
                """
                INSERT INTO voice_metrics (metric, count, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(metric) DO UPDATE SET
                    count = count + excluded.count,
                    updated_at = excluded.updated_at
                """,
                (metric, amount, _now_text()),
            )
            conn.commit()
        return True
    except Exception as exc:
        logger.warning(
            "voice_ops.metric_increment_failed metric=%s error=%s",
            metric,
            type(exc).__name__,
        )
        return False


def get_metrics(*, db_path=None) -> dict[str, int]:
    """Return persisted counters as ``{metric: count}``; never raises."""
    try:
        with closing(_connect(db_path)) as conn:
            rows = conn.execute(
                "SELECT metric, count FROM voice_metrics ORDER BY metric"
            ).fetchall()
    except Exception as exc:
        logger.warning("voice_ops.metrics_read_failed error=%s", type(exc).__name__)
        return {}
    return {str(row["metric"]): int(row["count"] or 0) for row in rows}


# ---------------------------------------------------------------------------
# Transcript browsing
# ---------------------------------------------------------------------------


def _mention_safe_preview(text: str, max_len: int = TRANSCRIPT_PREVIEW_LENGTH) -> str:
    from bot.notes import bounded_text

    return bounded_text(text, max_len)


def format_transcript_entry(
    entry: TranscriptEntry, *, max_message_len: int = TRANSCRIPT_PREVIEW_LENGTH
) -> str:
    """Render one transcript row with neutralized mentions and bounded text."""
    timestamp = _mention_safe_preview(entry.datetime, 32) or "?"
    raw_user = str(entry.user_id or "").strip()
    user_token = (
        f"<@{raw_user}>"
        if raw_user.isdigit()
        else f"user:{_mention_safe_preview(raw_user, 32)}"
    )
    preview = _mention_safe_preview(entry.message, max_message_len)
    return f"#{entry.id} | {timestamp} UTC | {user_token} | {preview}"


def get_transcripts_page(
    page: int = 1,
    page_size: int = DEFAULT_TRANSCRIPT_PAGE_SIZE,
    *,
    user_id=None,
    db_path=None,
) -> TranscriptPage:
    """Read one bounded, newest-first page from ``voice_responses.db``."""
    if isinstance(page, bool) or not isinstance(page, int) or page < 1:
        raise ValueError("Page must be a positive integer.")
    if isinstance(page_size, bool) or not isinstance(page_size, int):
        page_size = DEFAULT_TRANSCRIPT_PAGE_SIZE
    page_size = max(1, min(page_size, MAX_TRANSCRIPT_PAGE_SIZE))
    params: list[object] = []
    where = ""
    if user_id is not None:
        uid = _coerce_user_id(user_id)
        if uid is None:
            return TranscriptPage(page=page, page_size=page_size, total=0, entries=())
        where = " WHERE CAST(user_id AS TEXT) = ?"
        params.append(str(uid))

    path = resolve_transcripts_db_path(db_path)
    if path != ":memory:" and not Path(path).is_file():
        return TranscriptPage(page=page, page_size=page_size, total=0, entries=())
    try:
        from bot.db import open_db

        with closing(open_db(path)) as conn:
            conn.row_factory = sqlite3.Row
            total = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM voice_responses{where}", tuple(params)
                ).fetchone()[0]
            )
            rows = conn.execute(
                "SELECT id, user_id, message, datetime, trace_id "
                f"FROM voice_responses{where} ORDER BY id DESC LIMIT ? OFFSET ?",
                (*params, page_size, (page - 1) * page_size),
            ).fetchall()
    except Exception as exc:
        logger.warning(
            "voice_ops.transcripts_read_failed error=%s", type(exc).__name__
        )
        return TranscriptPage(page=page, page_size=page_size, total=0, entries=())

    entries = tuple(
        TranscriptEntry(
            id=int(row["id"]),
            user_id=str(row["user_id"]) if row["user_id"] is not None else "",
            message=str(row["message"]) if row["message"] is not None else "",
            datetime=str(row["datetime"]) if row["datetime"] is not None else "",
            trace_id=str(row["trace_id"]) if row["trace_id"] is not None else None,
        )
        for row in rows
    )
    return TranscriptPage(
        page=page,
        page_size=page_size,
        total=total,
        entries=entries,
    )
