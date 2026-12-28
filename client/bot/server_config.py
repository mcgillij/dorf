"""Per-server feature ignores, user privacy opt-outs, and retention controls.

Data lives in ``server_config.db`` (override with ``SERVER_CONFIG_DB``). The
schema uses local ordered migrations so this module can evolve independently of
``bot.migrations`` while still recording its schema in the standard ledger.

Ignore rules and user opt-outs are cached in-process for a short TTL because
the message/reaction listeners consult them for every event. Mutations bump
the cache immediately, and a second bot process observes changes within the
TTL (a few seconds). Reads fail open (no rule hides activity) so a damaged
config database cannot silently stop tracking server-wide.
"""

from __future__ import annotations

import importlib
import logging
import os
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from bot import language as language_module
from bot.migrations import Migration, apply_migrations

logger = logging.getLogger(__name__)

SERVER_CONFIG_DB_NAME = "server_config.db"
DEFAULT_SERVER_CONFIG_DB = Path(__file__).resolve().parents[1] / SERVER_CONFIG_DB_NAME
SERVER_CONFIG_DB = DEFAULT_SERVER_CONFIG_DB

CACHE_TTL_SECONDS = 5.0

IGNORE_FEATURES = ("xp", "emoji", "faction", "metrics", "all")
OPT_OUT_FEATURES = ("xp", "emoji", "faction", "metrics", "visibility", "all")
TRACKING_FEATURES = ("xp", "emoji", "faction", "metrics")
SCOPE_TYPES = ("channel", "category")

RETENTION_DEFAULTS = {
    "bot_usage": 90,
    "weekly_metrics": 365,
    "emoji_daily": 180,
    "emoji_daily_user": 180,
    "quotes": 0,
    "macros": 0,
}
RETENTION_DATA_TYPES = tuple(RETENTION_DEFAULTS)
MIN_RETENTION_DAYS = 0
MAX_RETENTION_DAYS = 3650

# How each retention target is located and pruned. Paths are resolved through
# the owning module at call time so tests or callers that repoint a module's DB
# path are respected.
RETENTION_TARGETS = {
    "bot_usage": {
        "module": "bot.metrics",
        "attr": "METRICS_DB",
        "fallback": "metrics.db",
        "table": "bot_usage",
        "column": "timestamp",
        "kind": "datetime",
    },
    "weekly_metrics": {
        "module": "bot.metrics",
        "attr": "METRICS_DB",
        "fallback": "metrics.db",
        "table": "weekly_metrics",
        "column": "created_at",
        "kind": "datetime",
    },
    "emoji_daily": {
        "module": "bot.emoji",
        "attr": "EMOJI_DB",
        "fallback": "emojis.db",
        "table": "emoji_daily",
        "column": "day",
        "kind": "date",
    },
    "emoji_daily_user": {
        "module": "bot.emoji",
        "attr": "EMOJI_DB",
        "fallback": "emojis.db",
        "table": "emoji_daily_user",
        "column": "day",
        "kind": "date",
    },
    "quotes": {
        "module": "bot.quotes",
        "attr": "QUOTE_DB",
        "fallback": "quotes.db",
        "table": "quotes",
        "column": "added_at",
        "kind": "datetime",
    },
    "macros": {
        "module": "bot.macro",
        "attr": "MACRO_DB",
        "fallback": "macros.db",
        "table": "macros",
        "column": "updated_at",
        "kind": "datetime",
    },
}

SERVER_CONFIG_MIGRATIONS = (
    Migration(
        1,
        "create_ignore_rules",
        sql="""
            CREATE TABLE IF NOT EXISTS ignore_rules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                scope_type TEXT NOT NULL
                    CHECK(scope_type IN ('channel', 'category')),
                scope_id INTEGER NOT NULL,
                feature TEXT NOT NULL
                    CHECK(feature IN ('xp', 'emoji', 'faction', 'metrics', 'all')),
                created_by INTEGER,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(guild_id, scope_type, scope_id, feature)
            );
            CREATE INDEX IF NOT EXISTS idx_ignore_rules_guild
                ON ignore_rules(guild_id, scope_type, scope_id)
        """,
    ),
    Migration(
        2,
        "create_user_optouts",
        sql="""
            CREATE TABLE IF NOT EXISTS user_optouts (
                user_id INTEGER NOT NULL,
                guild_id INTEGER NOT NULL,
                feature TEXT NOT NULL CHECK(feature IN
                    ('xp', 'emoji', 'faction', 'metrics', 'visibility', 'all')),
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(user_id, guild_id, feature)
            );
            CREATE INDEX IF NOT EXISTS idx_user_optouts_guild
                ON user_optouts(guild_id, feature)
        """,
    ),
    Migration(
        3,
        "create_retention_settings",
        sql="""
            CREATE TABLE IF NOT EXISTS retention_settings (
                data_type TEXT PRIMARY KEY,
                days INTEGER NOT NULL CHECK(days >= 0),
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_by INTEGER
            )
        """,
    ),
    Migration(
        4,
        "create_guild_settings",
        sql="""
            CREATE TABLE IF NOT EXISTS guild_settings (
                guild_id INTEGER PRIMARY KEY,
                language TEXT NOT NULL DEFAULT 'auto',
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_by INTEGER
            )
        """,
    ),
)


# ---------------------------------------------------------------------------
# Path / connection / cache helpers
# ---------------------------------------------------------------------------


def resolve_db_path(db_path=None) -> str:
    """Resolve the active server-config database path (argument, env, default)."""
    if db_path is not None:
        return str(db_path)
    env_path = os.getenv("SERVER_CONFIG_DB", "").strip()
    if env_path:
        return env_path
    return str(SERVER_CONFIG_DB)


def _open_db(path: str) -> sqlite3.Connection:
    # Lazy import avoids a cycle when bot.db registers SERVER_CONFIG_MIGRATIONS.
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
            SERVER_CONFIG_MIGRATIONS,
            SERVER_CONFIG_DB_NAME,
            path=path,
        )
    except Exception:
        conn.close()
        raise
    return conn


def init_server_config_db(db_path=None) -> None:
    """Create or migrate the server-config database."""
    with closing(_connect(db_path)):
        pass


def _cache_key(path: str) -> str:
    if path == ":memory:":
        return path
    return os.path.abspath(path)


_CACHE_LOCK = threading.RLock()
_CACHE: dict[str, tuple[float, "_Snapshot"]] = {}


class _Snapshot:
    __slots__ = ("ignore_channels", "ignore_categories", "optouts", "hidden")

    def __init__(self):
        self.ignore_channels: dict[tuple[int, int], frozenset[str]] = {}
        self.ignore_categories: dict[tuple[int, int], frozenset[str]] = {}
        self.optouts: dict[tuple[int, int], frozenset[str]] = {}
        self.hidden: dict[int, frozenset[int]] = {}


def _empty_snapshot() -> _Snapshot:
    return _Snapshot()


def clear_cache(db_path=None) -> None:
    """Drop cached config snapshots (all paths, or one database path)."""
    with _CACHE_LOCK:
        if db_path is None:
            _CACHE.clear()
        else:
            _CACHE.pop(_cache_key(resolve_db_path(db_path)), None)


def _load_snapshot(path: str) -> _Snapshot:
    if path != ":memory:" and not os.path.isfile(path):
        return _empty_snapshot()
    snapshot = _Snapshot()
    channel_rules: dict[tuple[int, int], set[str]] = {}
    category_rules: dict[tuple[int, int], set[str]] = {}
    optouts: dict[tuple[int, int], set[str]] = {}
    hidden: dict[int, set[int]] = {}
    try:
        with closing(_connect(path)) as conn:
            for guild_id, scope_type, scope_id, feature in conn.execute(
                "SELECT guild_id, scope_type, scope_id, feature FROM ignore_rules"
            ):
                target = (
                    channel_rules if scope_type == "channel" else category_rules
                )
                target.setdefault((int(guild_id), int(scope_id)), set()).add(
                    str(feature).lower()
                )
            for user_id, guild_id, feature in conn.execute(
                "SELECT user_id, guild_id, feature FROM user_optouts"
            ):
                uid = int(user_id)
                gid = int(guild_id)
                normalized = str(feature).lower()
                optouts.setdefault((gid, uid), set()).add(normalized)
                if normalized in ("visibility", "all"):
                    hidden.setdefault(gid, set()).add(uid)
    except (sqlite3.Error, OSError) as exc:
        logger.warning(
            "server_config.read_failed error=%s", type(exc).__name__
        )
        return _empty_snapshot()
    snapshot.ignore_channels = {
        key: frozenset(value) for key, value in channel_rules.items()
    }
    snapshot.ignore_categories = {
        key: frozenset(value) for key, value in category_rules.items()
    }
    snapshot.optouts = {
        key: frozenset(value) for key, value in optouts.items()
    }
    snapshot.hidden = {
        key: frozenset(value) for key, value in hidden.items()
    }
    return snapshot


def _snapshot(db_path=None) -> _Snapshot:
    path = resolve_db_path(db_path)
    key = _cache_key(path)
    now = time.monotonic()
    with _CACHE_LOCK:
        entry = _CACHE.get(key)
        if entry is not None and entry[0] > now:
            return entry[1]
        snapshot = _load_snapshot(path)
        ttl = max(0.0, float(CACHE_TTL_SECONDS))
        _CACHE[key] = (now + ttl, snapshot)
        return snapshot


def _invalidate(path: str) -> None:
    with _CACHE_LOCK:
        _CACHE.pop(_cache_key(path), None)


# ---------------------------------------------------------------------------
# Validation / coercion
# ---------------------------------------------------------------------------


def _configured_guild_id() -> int | None:
    try:
        from bot.guild_scope import configured_guild_id

        return configured_guild_id()
    except Exception:
        return None


def _coerce_id(value, name: str, *, allow_none=False) -> int | None:
    if value is None:
        if allow_none:
            return None
        raise ValueError(f"{name} is required.")
    if not isinstance(value, (int, str)) and hasattr(value, "id"):
        value = value.id
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a positive integer.")
    try:
        result = int(str(value).strip())
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{name} must be a positive integer.") from None
    if result <= 0:
        raise ValueError(f"{name} must be a positive integer.")
    return result


def _resolve_guild_id(guild_id) -> int:
    if guild_id is None:
        guild_id = _configured_guild_id()
    if guild_id is None:
        raise ValueError("guild_id is required (or configure GUILD_ID).")
    return _coerce_id(guild_id, "guild_id")


def validate_ignore_feature(feature) -> str:
    text = str(feature or "").strip().lower()
    if text not in IGNORE_FEATURES:
        raise ValueError(
            "Feature must be one of: " + ", ".join(IGNORE_FEATURES) + "."
        )
    return text


def validate_optout_feature(feature) -> str:
    text = str(feature or "").strip().lower()
    if text not in OPT_OUT_FEATURES:
        raise ValueError(
            "Feature must be one of: " + ", ".join(OPT_OUT_FEATURES) + "."
        )
    return text


def validate_scope_type(scope_type) -> str:
    text = str(scope_type or "").strip().lower()
    if text not in SCOPE_TYPES:
        raise ValueError("Scope must be 'channel' or 'category'.")
    return text


def validate_language(value) -> str:
    """Validate a guild default language code (empty/auto resets to auto)."""
    return language_module.validate_language_preference(value)


def get_guild_language(guild_id=None, db_path=None) -> str:
    """Return the guild's default language code, defaulting to auto."""
    try:
        gid = _resolve_guild_id(guild_id)
    except ValueError:
        return language_module.AUTO_LANGUAGE
    path = resolve_db_path(db_path)
    if path != ":memory:" and not os.path.isfile(path):
        return language_module.AUTO_LANGUAGE
    try:
        with closing(_connect(path)) as conn:
            row = conn.execute(
                "SELECT language FROM guild_settings WHERE guild_id = ?",
                (gid,),
            ).fetchone()
    except (sqlite3.Error, OSError) as exc:
        logger.warning(
            "server_config.guild_language_read_failed error=%s", type(exc).__name__
        )
        return language_module.AUTO_LANGUAGE
    if not row or row[0] is None:
        return language_module.AUTO_LANGUAGE
    try:
        return language_module.validate_language_preference(row[0])
    except ValueError:
        return language_module.AUTO_LANGUAGE


def set_guild_language(
    guild_id, value, *, updated_by=None, db_path=None
) -> str:
    """Persist a guild default language and return its canonical code."""
    gid = _resolve_guild_id(guild_id)
    language = validate_language(value)
    updater = _coerce_id(updated_by, "updated_by", allow_none=True)
    path = resolve_db_path(db_path)
    now = _today_text()
    with closing(_connect(path)) as conn, conn:
        conn.execute(
            """
            INSERT INTO guild_settings (guild_id, language, updated_at, updated_by)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                language = excluded.language,
                updated_at = excluded.updated_at,
                updated_by = excluded.updated_by
            """,
            (gid, language, now, updater),
        )
    return language


def validate_retention_type(data_type) -> str:
    text = str(data_type or "").strip().lower()
    if text not in RETENTION_DEFAULTS:
        raise ValueError(
            "Data type must be one of: "
            + ", ".join(RETENTION_DATA_TYPES)
            + "."
        )
    return text


def validate_retention_days(days) -> int:
    if isinstance(days, bool):
        raise ValueError(
            f"Days must be a whole number between {MIN_RETENTION_DAYS} and "
            f"{MAX_RETENTION_DAYS} (0 = keep forever)."
        )
    if isinstance(days, int):
        value = days
    else:
        text = str(days if days is not None else "").strip()
        try:
            value = int(text)
        except (TypeError, ValueError):
            raise ValueError(
                f"Days must be a whole number between {MIN_RETENTION_DAYS} and "
                f"{MAX_RETENTION_DAYS} (0 = keep forever)."
            ) from None
    if value < MIN_RETENTION_DAYS or value > MAX_RETENTION_DAYS:
        raise ValueError(
            f"Days must be between {MIN_RETENTION_DAYS} and "
            f"{MAX_RETENTION_DAYS} (0 = keep forever)."
        )
    return value


# ---------------------------------------------------------------------------
# Ignore rules
# ---------------------------------------------------------------------------


def _channel_id(channel) -> int | None:
    if channel is None:
        return None
    value = channel
    if not isinstance(value, (int, str)) and hasattr(value, "id"):
        value = value.id
    if isinstance(value, bool):
        return None
    try:
        result = int(str(value).strip())
    except (TypeError, ValueError, OverflowError):
        return None
    return result if result > 0 else None


def channel_category_id(channel) -> int | None:
    """Best-effort category ID for a Discord channel-like object."""
    if channel is None or isinstance(channel, (int, str)):
        return None
    try:
        category_id = getattr(channel, "category_id", None)
        if category_id is not None:
            result = int(category_id)
            if result > 0:
                return result
    except (TypeError, ValueError):
        pass
    category = getattr(channel, "category", None)
    if category is not None:
        return _channel_id(category)
    return None


def _feature_matches(features: frozenset[str], feature: str) -> bool:
    if not features:
        return False
    if feature == "all":
        return bool(features)
    return feature in features or "all" in features


def set_ignore_rule(
    guild_id,
    scope_type,
    scope_id,
    feature,
    *,
    created_by=None,
    db_path=None,
) -> bool:
    """Add an ignore rule. Returns True when a new row was inserted."""
    gid = _resolve_guild_id(guild_id)
    scope = validate_scope_type(scope_type)
    sid = _coerce_id(scope_id, "scope_id")
    feat = validate_ignore_feature(feature)
    creator = _coerce_id(created_by, "created_by", allow_none=True)
    path = resolve_db_path(db_path)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    with closing(_connect(path)) as conn, conn:
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO ignore_rules
                (guild_id, scope_type, scope_id, feature, created_by, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (gid, scope, sid, feat, creator, now),
        )
        created = cursor.rowcount > 0
    _invalidate(path)
    return created


def remove_ignore_rule(
    guild_id, scope_type, scope_id, feature, *, db_path=None
) -> bool:
    """Remove one ignore rule. Returns True when a row was deleted."""
    gid = _resolve_guild_id(guild_id)
    scope = validate_scope_type(scope_type)
    sid = _coerce_id(scope_id, "scope_id")
    feat = validate_ignore_feature(feature)
    path = resolve_db_path(db_path)
    with closing(_connect(path)) as conn, conn:
        cursor = conn.execute(
            """
            DELETE FROM ignore_rules
            WHERE guild_id = ? AND scope_type = ? AND scope_id = ? AND feature = ?
            """,
            (gid, scope, sid, feat),
        )
        removed = cursor.rowcount > 0
    _invalidate(path)
    return removed


def list_ignore_rules(guild_id=None, db_path=None) -> list[dict]:
    """List ignore rules, optionally limited to one guild."""
    path = resolve_db_path(db_path)
    if path != ":memory:" and not os.path.isfile(path):
        return []
    gid = None if guild_id is None else _coerce_id(guild_id, "guild_id")
    with closing(_connect(path)) as conn:
        rows = conn.execute(
            """
            SELECT id, guild_id, scope_type, scope_id, feature, created_by, created_at
            FROM ignore_rules
            """
            + ("WHERE guild_id = ? " if gid is not None else "")
            + "ORDER BY guild_id, scope_type, scope_id, feature",
            (gid,) if gid is not None else (),
        ).fetchall()
    return [
        {
            "id": row[0],
            "guild_id": int(row[1]),
            "scope_type": row[2],
            "scope_id": int(row[3]),
            "feature": row[4],
            "created_by": row[5],
            "created_at": row[6],
        }
        for row in rows
    ]


def clear_ignore_rules(guild_id=None, db_path=None) -> int:
    """Remove all ignore rules (for one guild, or every guild)."""
    path = resolve_db_path(db_path)
    if path != ":memory:" and not os.path.isfile(path):
        return 0
    gid = None if guild_id is None else _coerce_id(guild_id, "guild_id")
    with closing(_connect(path)) as conn, conn:
        if gid is None:
            cursor = conn.execute("DELETE FROM ignore_rules")
        else:
            cursor = conn.execute(
                "DELETE FROM ignore_rules WHERE guild_id = ?", (gid,)
            )
        removed = cursor.rowcount if cursor.rowcount > 0 else 0
    _invalidate(path)
    return removed


def is_feature_ignored(
    guild_id, channel, feature, *, category_id=None, db_path=None
) -> bool:
    """Return True when the channel/category is ignored for one feature.

    ``channel`` may be a channel-like object (with ``id`` and optionally
    ``category_id``/``category``) or a raw channel ID. ``category_id`` can be
    supplied explicitly when the caller already knows it.
    """
    if feature is None:
        return False
    feat = validate_ignore_feature(feature)
    if guild_id is None or channel is None and category_id is None:
        return False
    try:
        gid = int(guild_id) if not hasattr(guild_id, "id") else int(guild_id.id)
    except (TypeError, ValueError):
        return False
    if gid <= 0:
        return False
    channel_id = _channel_id(channel)
    cat_id = (
        _channel_id(category_id)
        if category_id is not None
        else channel_category_id(channel)
    )
    if channel_id is None and cat_id is None:
        return False
    snapshot = _snapshot(db_path)
    if channel_id is not None and _feature_matches(
        snapshot.ignore_channels.get((gid, channel_id), frozenset()), feat
    ):
        return True
    if cat_id is not None and _feature_matches(
        snapshot.ignore_categories.get((gid, cat_id), frozenset()), feat
    ):
        return True
    return False


# ---------------------------------------------------------------------------
# User opt-outs / visibility
# ---------------------------------------------------------------------------


def set_user_optout(user_id, guild_id, feature, *, db_path=None) -> bool:
    """Record one user privacy opt-out. Returns True when newly inserted."""
    uid = _coerce_id(user_id, "user_id")
    gid = _resolve_guild_id(guild_id)
    feat = validate_optout_feature(feature)
    path = resolve_db_path(db_path)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    with closing(_connect(path)) as conn, conn:
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO user_optouts (user_id, guild_id, feature, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (uid, gid, feat, now),
        )
        created = cursor.rowcount > 0
    _invalidate(path)
    return created


def remove_user_optout(user_id, guild_id, feature, *, db_path=None) -> bool:
    """Remove one feature opt-out for a user."""
    uid = _coerce_id(user_id, "user_id")
    gid = _resolve_guild_id(guild_id)
    feat = validate_optout_feature(feature)
    path = resolve_db_path(db_path)
    with closing(_connect(path)) as conn, conn:
        cursor = conn.execute(
            """
            DELETE FROM user_optouts
            WHERE user_id = ? AND guild_id = ? AND feature = ?
            """,
            (uid, gid, feat),
        )
        removed = cursor.rowcount > 0
    _invalidate(path)
    return removed


def clear_user_optouts(user_id, guild_id, *, db_path=None) -> int:
    """Remove every opt-out for one user in one guild. Returns rows removed."""
    uid = _coerce_id(user_id, "user_id")
    gid = _resolve_guild_id(guild_id)
    path = resolve_db_path(db_path)
    if path != ":memory:" and not os.path.isfile(path):
        return 0
    with closing(_connect(path)) as conn, conn:
        cursor = conn.execute(
            "DELETE FROM user_optouts WHERE user_id = ? AND guild_id = ?",
            (uid, gid),
        )
        removed = cursor.rowcount if cursor.rowcount > 0 else 0
    _invalidate(path)
    return removed


def list_user_optouts(user_id=None, guild_id=None, db_path=None) -> list[dict]:
    """List stored user opt-outs, optionally filtered by user and/or guild."""
    path = resolve_db_path(db_path)
    if path != ":memory:" and not os.path.isfile(path):
        return []
    clauses = []
    params = []
    if user_id is not None:
        clauses.append("user_id = ?")
        params.append(_coerce_id(user_id, "user_id"))
    if guild_id is not None:
        clauses.append("guild_id = ?")
        params.append(_resolve_guild_id(guild_id))
    where = ("WHERE " + " AND ".join(clauses) + " ") if clauses else ""
    with closing(_connect(path)) as conn:
        rows = conn.execute(
            "SELECT user_id, guild_id, feature, created_at FROM user_optouts "
            + where
            + "ORDER BY guild_id, user_id, feature",
            tuple(params),
        ).fetchall()
    return [
        {
            "user_id": int(row[0]),
            "guild_id": int(row[1]),
            "feature": row[2],
            "created_at": row[3],
        }
        for row in rows
    ]


def is_user_opted_out(
    user_id, guild_id, feature=None, *, db_path=None
) -> bool:
    """Return True when a user has opted out of tracking/visibility.

    A rule for ``all`` applies to every tracking feature and to visibility.
    With ``feature=None`` any stored opt-out returns True.
    """
    if feature is not None:
        feat = validate_optout_feature(feature)
    else:
        feat = None
    try:
        uid = _coerce_id(user_id, "user_id")
        gid = int(guild_id) if not hasattr(guild_id, "id") else int(guild_id.id)
    except (TypeError, ValueError):
        return False
    if gid <= 0:
        return False
    features = _snapshot(db_path).optouts.get((gid, uid), frozenset())
    if not features:
        return False
    if feat is None:
        return True
    if feat == "all":
        return "all" in features
    return feat in features or "all" in features


def is_user_hidden(user_id, guild_id, *, db_path=None) -> bool:
    """Return True when a user's visibility is hidden from public rankings."""
    return is_user_opted_out(user_id, guild_id, "visibility", db_path=db_path)


def hidden_user_ids(guild_id, *, db_path=None) -> frozenset[int]:
    """User IDs hidden from leaderboards/top lists for a guild."""
    if guild_id is None:
        return frozenset()
    try:
        gid = int(guild_id) if not hasattr(guild_id, "id") else int(guild_id.id)
    except (TypeError, ValueError):
        return frozenset()
    if gid <= 0:
        return frozenset()
    return _snapshot(db_path).hidden.get(gid, frozenset())


def user_optout_features(user_id, guild_id, *, db_path=None) -> frozenset[str]:
    """Return the raw stored opt-out features for a user in one guild."""
    try:
        uid = _coerce_id(user_id, "user_id")
        gid = int(guild_id) if not hasattr(guild_id, "id") else int(guild_id.id)
    except (TypeError, ValueError):
        return frozenset()
    if gid <= 0:
        return frozenset()
    return _snapshot(db_path).optouts.get((gid, uid), frozenset())


# ---------------------------------------------------------------------------
# Retention settings and sweep
# ---------------------------------------------------------------------------


def _today_text() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def get_retention_overrides(db_path=None) -> dict[str, int]:
    """Return only explicitly configured retention overrides."""
    path = resolve_db_path(db_path)
    if path != ":memory:" and not os.path.isfile(path):
        return {}
    try:
        with closing(_connect(path)) as conn:
            rows = conn.execute(
                "SELECT data_type, days FROM retention_settings"
            ).fetchall()
    except (sqlite3.Error, OSError) as exc:
        logger.warning(
            "server_config.retention_read_failed error=%s", type(exc).__name__
        )
        return {}
    overrides = {}
    for data_type, days in rows:
        key = str(data_type).lower()
        if key in RETENTION_DEFAULTS:
            overrides[key] = int(days)
    return overrides


def get_retention_settings(db_path=None) -> dict[str, int]:
    """Effective retention days per data type (defaults + overrides)."""
    settings = dict(RETENTION_DEFAULTS)
    settings.update(get_retention_overrides(db_path))
    return settings


def get_retention_days(data_type, db_path=None) -> int:
    """Effective retention days for one data type (0 = keep forever)."""
    key = validate_retention_type(data_type)
    return get_retention_settings(db_path).get(key, RETENTION_DEFAULTS[key])


def set_retention_days(
    data_type, days, *, updated_by=None, db_path=None
) -> int:
    """Persist a retention override and return the validated day count."""
    key = validate_retention_type(data_type)
    value = validate_retention_days(days)
    updater = _coerce_id(updated_by, "updated_by", allow_none=True)
    path = resolve_db_path(db_path)
    now = _today_text()
    with closing(_connect(path)) as conn, conn:
        conn.execute(
            """
            INSERT INTO retention_settings (data_type, days, updated_at, updated_by)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(data_type) DO UPDATE SET
                days = excluded.days,
                updated_at = excluded.updated_at,
                updated_by = excluded.updated_by
            """,
            (key, value, now, updater),
        )
    return value


def reset_retention_days(data_type=None, db_path=None) -> int:
    """Remove one override (or all overrides when data_type is None)."""
    path = resolve_db_path(db_path)
    if path != ":memory:" and not os.path.isfile(path):
        return 0
    if data_type is None:
        with closing(_connect(path)) as conn, conn:
            cursor = conn.execute("DELETE FROM retention_settings")
            return cursor.rowcount if cursor.rowcount > 0 else 0
    key = validate_retention_type(data_type)
    with closing(_connect(path)) as conn, conn:
        cursor = conn.execute(
            "DELETE FROM retention_settings WHERE data_type = ?", (key,)
        )
        return cursor.rowcount if cursor.rowcount > 0 else 0


def _target_path(target: dict) -> str:
    try:
        module = importlib.import_module(target["module"])
        value = getattr(module, target["attr"], target["fallback"])
        if value is not None and str(value).strip():
            return str(value)
    except Exception:
        pass
    return str(target["fallback"])


def _normalize_now(now=None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, datetime):
        value = now
    else:
        text = str(now).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        value = datetime.fromisoformat(text)
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _parse_stored_timestamp(value) -> datetime | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        if len(text) == 10 and text[4] == "-" and text[7] == "-":
            parsed = datetime.fromisoformat(text)
        else:
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


class _TableInspector:
    """Small cache of table/column existence checks for one database path."""

    def __init__(self):
        self._tables: dict[str, dict[str, set[str]]] = {}

    def columns(self, path: str, table: str) -> set[str] | None:
        if path != ":memory:" and not os.path.isfile(path):
            return None
        if path not in self._tables:
            tables = {}
            try:
                with closing(_open_db(path)) as conn:
                    names = conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    ).fetchall()
                    for (name,) in names:
                        info = conn.execute(
                            f"PRAGMA table_info({name})"
                        ).fetchall()
                        tables[str(name)] = {str(row[1]) for row in info}
            except (sqlite3.Error, OSError):
                tables = {}
            self._tables[path] = tables
        table_columns = self._tables[path].get(table)
        return table_columns


def _timestamp_predicate(column: str, kind: str) -> str:
    if kind == "date":
        return (
            f"{column} IS NOT NULL AND TRIM(CAST({column} AS TEXT)) != '' "
            f"AND date({column}) IS NOT NULL AND date({column}) < date(?)"
        )
    return (
        f"{column} IS NOT NULL AND TRIM(CAST({column} AS TEXT)) != '' "
        f"AND datetime({column}) IS NOT NULL AND datetime({column}) < datetime(?)"
    )


def _cutoff_text(cutoff: datetime) -> str:
    return cutoff.strftime("%Y-%m-%d %H:%M:%S")


def _sweep_backup_dir(backup_dir=None) -> Path:
    if backup_dir is not None:
        return Path(backup_dir)
    env_dir = os.getenv("DORF_SWEEP_BACKUP_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    return Path(__file__).resolve().parents[1] / "backups" / "pre-sweep"


def _backup_database(path: str, backup_dir: Path, stamp: str) -> str:
    backup_dir.mkdir(parents=True, exist_ok=True)
    source_path = Path(path)
    safe_stem = source_path.stem.replace(" ", "_") or "database"
    destination = backup_dir / f"{safe_stem}-{stamp}.db"
    counter = 1
    while destination.exists():
        destination = backup_dir / f"{safe_stem}-{stamp}-{counter}.db"
        counter += 1
    with closing(_open_db(path)) as source:
        with closing(sqlite3.connect(destination)) as target:
            source.backup(target)
            target.commit()
    return str(destination)


def sweep(
    dry_run: bool = False,
    now=None,
    *,
    data_types=None,
    db_path=None,
    backup: bool = True,
    backup_dir=None,
) -> dict:
    """Prune old rows for configured data types.

    Returns ``{"dry_run", "now", "types": {data_type: {...}}, "candidates",
    "deleted"}``. ``dry_run`` counts matching rows without deleting or writing
    a backup. Each database is swept in its own transaction and, before a
    destructive sweep, copied with SQLite's online backup API. Rows with NULL
    or unparseable timestamps are always preserved.
    """
    now_dt = _normalize_now(now)
    if data_types is None:
        selected = list(RETENTION_DATA_TYPES)
    elif isinstance(data_types, str):
        selected = [validate_retention_type(data_types)]
    else:
        selected = []
        for item in data_types:
            key = validate_retention_type(item)
            if key not in selected:
                selected.append(key)
    settings = get_retention_settings(db_path)
    now_text = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    inspector = _TableInspector()
    per_type: dict[str, dict] = {}
    groups: dict[str, list[tuple[str, dict, str]]] = {}

    for data_type in selected:
        target = RETENTION_TARGETS[data_type]
        days = int(settings[data_type])
        path = _target_path(target)
        entry = {
            "data_type": data_type,
            "days": days,
            "cutoff": None,
            "candidates": 0,
            "deleted": 0,
            "backup": None,
            "error": None,
        }
        per_type[data_type] = entry
        if days <= 0:
            continue
        cutoff_dt = now_dt - timedelta(days=days)
        cutoff_text = _cutoff_text(cutoff_dt)
        entry["cutoff"] = cutoff_text
        columns = inspector.columns(path, target["table"])
        column = target["column"]
        if not columns or column not in columns:
            continue
        predicate = _timestamp_predicate(column, target["kind"])
        try:
            with closing(_open_db(path)) as conn:
                count = conn.execute(
                    f"SELECT COUNT(*) FROM {target['table']} WHERE {predicate}",
                    (cutoff_text,),
                ).fetchone()[0]
        except (sqlite3.Error, OSError) as exc:
            entry["error"] = type(exc).__name__
            logger.warning(
                "retention_sweep.count_failed type=%s error=%s",
                data_type,
                type(exc).__name__,
            )
            continue
        entry["candidates"] = int(count or 0)
        if entry["candidates"]:
            groups.setdefault(path, []).append(
                (data_type, target, cutoff_text)
            )

    if not dry_run:
        stamp = now_dt.strftime("%Y%m%dT%H%M%SZ")
        for path, items in groups.items():
            backup_path = None
            if backup and path != ":memory:":
                try:
                    backup_path = _backup_database(
                        path, _sweep_backup_dir(backup_dir), stamp
                    )
                except (sqlite3.Error, OSError) as exc:
                    for data_type, _target, _cutoff_text_value in items:
                        per_type[data_type]["error"] = (
                            f"backup:{type(exc).__name__}"
                        )
                    logger.warning(
                        "retention_sweep.backup_failed db=%s error=%s",
                        Path(path).name,
                        type(exc).__name__,
                    )
                    continue
            if backup_path is not None:
                for data_type, _target, _cutoff_text_value in items:
                    per_type[data_type]["backup"] = backup_path
            conn = None
            try:
                conn = _open_db(path)
                conn.execute("BEGIN IMMEDIATE")
                deleted: dict[str, int] = {}
                for data_type, target, cutoff_text in items:
                    column = target["column"]
                    predicate = _timestamp_predicate(column, target["kind"])
                    cursor = conn.execute(
                        f"DELETE FROM {target['table']} WHERE {predicate}",
                        (cutoff_text,),
                    )
                    deleted[data_type] = (
                        cursor.rowcount if cursor.rowcount > 0 else 0
                    )
                conn.commit()
                for data_type, count in deleted.items():
                    per_type[data_type]["deleted"] = count
            except (sqlite3.Error, OSError) as exc:
                if conn is not None:
                    try:
                        conn.rollback()
                    except sqlite3.Error:
                        pass
                for data_type, _target, _cutoff_text_value in items:
                    per_type[data_type]["deleted"] = 0
                    per_type[data_type]["error"] = type(exc).__name__
                logger.warning(
                    "retention_sweep.delete_failed db=%s error=%s",
                    Path(path).name,
                    type(exc).__name__,
                )
            finally:
                if conn is not None:
                    conn.close()

    total_candidates = sum(item["candidates"] for item in per_type.values())
    total_deleted = sum(item["deleted"] for item in per_type.values())
    return {
        "dry_run": bool(dry_run),
        "now": now_text,
        "types": per_type,
        "candidates": total_candidates,
        "deleted": total_deleted,
    }


def retention_status(now=None, *, db_path=None) -> dict[str, dict]:
    """Effective settings plus row counts, oldest age, and due candidates."""
    now_dt = _normalize_now(now)
    settings = get_retention_settings(db_path)
    overrides = get_retention_overrides(db_path)
    sweep_preview = sweep(dry_run=True, now=now_dt, db_path=db_path)
    inspector = _TableInspector()
    status: dict[str, dict] = {}
    for data_type in RETENTION_DATA_TYPES:
        target = RETENTION_TARGETS[data_type]
        path = _target_path(target)
        rows_count = 0
        oldest = None
        oldest_age_days = None
        columns = inspector.columns(path, target["table"])
        if columns:
            try:
                with closing(_open_db(path)) as conn:
                    rows_count = int(
                        conn.execute(
                            f"SELECT COUNT(*) FROM {target['table']}"
                        ).fetchone()[0]
                        or 0
                    )
                    column = target["column"]
                    if column in columns:
                        oldest = conn.execute(
                            f"SELECT MIN({column}) FROM {target['table']} "
                            f"WHERE {column} IS NOT NULL "
                            f"AND TRIM(CAST({column} AS TEXT)) != ''"
                        ).fetchone()[0]
            except (sqlite3.Error, OSError) as exc:
                logger.warning(
                    "retention_status.failed type=%s error=%s",
                    data_type,
                    type(exc).__name__,
                )
        parsed_oldest = _parse_stored_timestamp(oldest)
        if parsed_oldest is not None:
            oldest_age_days = max(
                0, int((now_dt - parsed_oldest).total_seconds() // 86400)
            )
        entry = sweep_preview["types"][data_type]
        status[data_type] = {
            "data_type": data_type,
            "days": settings[data_type],
            "default_days": RETENTION_DEFAULTS[data_type],
            "is_override": data_type in overrides,
            "rows": rows_count,
            "oldest": None if oldest is None else str(oldest),
            "oldest_age_days": oldest_age_days,
            "candidates": entry["candidates"],
        }
    return status
