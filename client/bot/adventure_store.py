"""Persistent adventure state and history.

The store lives in ``adventure.db`` under ``client/`` (override with the
``ADVENTURE_DB`` environment variable).  Active quests are stored per user so
an adventure can be resumed after a bot restart.  Finished, cancelled and
timed-out quests are copied into ``adventure_history`` for stats.

The module is synchronous.  Async callers run these helpers through
``asyncio.to_thread``; mutations use ``BEGIN IMMEDIATE`` so concurrent starts
for the same user cannot create two active quests.

Prompts and narrative text are never logged.  A bounded chat state is stored
in SQLite so a resumed quest can rebuild its LM Studio chat.
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from bot.migrations import Migration, add_column_if_missing, apply_migrations

ADVENTURE_DB_NAME = "adventure.db"
DEFAULT_ADVENTURE_DB = Path(__file__).resolve().parents[1] / ADVENTURE_DB_NAME
ADVENTURE_DB = DEFAULT_ADVENTURE_DB

TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
UTC = timezone.utc

DEFAULT_SCENARIO = "classic"
DEFAULT_DIFFICULTY = "normal"

QUEST_TIMEOUT_SECONDS = 120.0
ACTIVE_QUEST_TTL_SECONDS = 24 * 60 * 60
FINISHED_RETENTION_DAYS = 7
HISTORY_RETENTION_DAYS = 180
MAX_ACTIVE_QUESTS = 500
MAX_HISTORY_PER_USER = 100
STATS_HISTORY_LIMIT = 50
MAX_CHAT_MESSAGES = 24
MAX_CHAT_MESSAGE_CHARS = 2000
MAX_LAST_PROMPT_CHARS = 4000
MAX_CHAT_STATE_CHARS = 16000

SCENARIOS = {
    "classic": {
        "label": "Classic Quest",
        "prompt": "a classic heroic quest through villages, ruins and guarded roads",
        "modifiers": {"Run away": 0.0, "Stealth": 0.0, "Fight": 0.0},
        "reward_multiplier": 1.0,
    },
    "dungeon": {
        "label": "Dungeon Crawl",
        "prompt": "a dark dungeon crawl through trap-filled halls and monster lairs",
        "modifiers": {"Run away": 0.05, "Stealth": 0.05, "Fight": -0.10},
        "reward_multiplier": 1.10,
    },
    "wilds": {
        "label": "Wildwood Expedition",
        "prompt": "a wild woodland expedition across rivers, thickets and beast trails",
        "modifiers": {"Run away": 0.05, "Stealth": 0.0, "Fight": -0.05},
        "reward_multiplier": 1.05,
    },
}

DIFFICULTIES = {
    "easy": {
        "label": "Easy",
        "modifier": 0.15,
        "win_xp": (80, 120),
        "loss_xp": (24, 40),
    },
    "normal": {
        "label": "Normal",
        "modifier": 0.0,
        "win_xp": (100, 150),
        "loss_xp": (30, 50),
    },
    "hard": {
        "label": "Hard",
        "modifier": -0.15,
        "win_xp": (140, 210),
        "loss_xp": (39, 65),
    },
}

BASE_SUCCESS_CHANCES = {
    "Run away": 0.80,
    "Stealth": 0.65,
    "Fight": 0.50,
}

VALID_OUTCOMES = ("victory", "defeat", "cancelled", "timeout", "error")
_STATUS_BY_OUTCOME = {
    "victory": "completed",
    "defeat": "completed",
    "cancelled": "cancelled",
    "timeout": "timed_out",
    "error": "failed",
}


def _adopt_legacy_quest_columns(conn: sqlite3.Connection) -> None:
    columns = (
        ("guild_id", "INTEGER"),
        ("channel_id", "INTEGER"),
        ("message_id", "INTEGER"),
        ("scenario", "TEXT NOT NULL DEFAULT 'classic'"),
        ("difficulty", "TEXT NOT NULL DEFAULT 'normal'"),
        ("wins", "INTEGER NOT NULL DEFAULT 0"),
        ("losses", "INTEGER NOT NULL DEFAULT 0"),
        ("turns", "INTEGER NOT NULL DEFAULT 0"),
        ("status", "TEXT NOT NULL DEFAULT 'active'"),
        ("chat_state", "TEXT"),
        ("last_prompt", "TEXT"),
        ("xp_earned", "INTEGER NOT NULL DEFAULT 0"),
        ("created_at", "TEXT"),
        ("updated_at", "TEXT"),
        ("finished_at", "TEXT"),
    )
    for column, declaration in columns:
        add_column_if_missing(conn, "adventure_quests", column, declaration)
    conn.execute(
        "UPDATE adventure_quests SET "
        "created_at = COALESCE(created_at, CURRENT_TIMESTAMP), "
        "updated_at = COALESCE(updated_at, created_at, CURRENT_TIMESTAMP), "
        "scenario = COALESCE(NULLIF(scenario, ''), 'classic'), "
        "difficulty = COALESCE(NULLIF(difficulty, ''), 'normal'), "
        "status = COALESCE(NULLIF(status, ''), 'active')"
    )
    history_columns = (
        ("guild_id", "INTEGER"),
        ("channel_id", "INTEGER"),
        ("scenario", "TEXT NOT NULL DEFAULT 'classic'"),
        ("difficulty", "TEXT NOT NULL DEFAULT 'normal'"),
        ("outcome", "TEXT NOT NULL DEFAULT 'error'"),
        ("wins", "INTEGER NOT NULL DEFAULT 0"),
        ("losses", "INTEGER NOT NULL DEFAULT 0"),
        ("xp_granted", "INTEGER NOT NULL DEFAULT 0"),
        ("started_at", "TEXT"),
        ("finished_at", "TEXT"),
    )
    for column, declaration in history_columns:
        add_column_if_missing(conn, "adventure_history", column, declaration)
    conn.execute(
        "UPDATE adventure_history SET "
        "started_at = COALESCE(started_at, finished_at), "
        "finished_at = COALESCE(finished_at, CURRENT_TIMESTAMP), "
        "scenario = COALESCE(NULLIF(scenario, ''), 'classic'), "
        "difficulty = COALESCE(NULLIF(difficulty, ''), 'normal'), "
        "outcome = COALESCE(NULLIF(outcome, ''), 'error')"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_adventure_active_user "
        "ON adventure_quests(user_id, status, updated_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_adventure_history_user "
        "ON adventure_history(user_id, id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_adventure_history_finished "
        "ON adventure_history(finished_at)"
    )


ADVENTURE_MIGRATIONS = (
    Migration(
        1,
        "create_adventure_quests",
        sql="""
            CREATE TABLE IF NOT EXISTS adventure_quests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                guild_id INTEGER,
                channel_id INTEGER,
                message_id INTEGER,
                scenario TEXT NOT NULL DEFAULT 'classic',
                difficulty TEXT NOT NULL DEFAULT 'normal',
                wins INTEGER NOT NULL DEFAULT 0,
                losses INTEGER NOT NULL DEFAULT 0,
                turns INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'active',
                chat_state TEXT,
                last_prompt TEXT,
                xp_earned INTEGER NOT NULL DEFAULT 0,
                created_at TEXT,
                updated_at TEXT,
                finished_at TEXT
            )
        """,
    ),
    Migration(
        2,
        "create_adventure_history",
        sql="""
            CREATE TABLE IF NOT EXISTS adventure_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                guild_id INTEGER,
                channel_id INTEGER,
                scenario TEXT NOT NULL DEFAULT 'classic',
                difficulty TEXT NOT NULL DEFAULT 'normal',
                outcome TEXT NOT NULL,
                wins INTEGER NOT NULL DEFAULT 0,
                losses INTEGER NOT NULL DEFAULT 0,
                xp_granted INTEGER NOT NULL DEFAULT 0,
                started_at TEXT,
                finished_at TEXT
            )
        """,
    ),
    Migration(
        3,
        "adopt_legacy_adventure_schema",
        apply=_adopt_legacy_quest_columns,
    ),
)

# Historical alias used by older tests or callers.
ADVENTURE_DB_MIGRATIONS = ADVENTURE_MIGRATIONS


# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------


def resolve_db_path(db_path=None) -> str:
    """Resolve the active adventure database path (argument, env, default)."""
    if db_path is not None:
        return str(db_path)
    env_path = os.getenv("ADVENTURE_DB", "").strip()
    if env_path:
        return env_path
    return str(ADVENTURE_DB)


def _open_db(path: str) -> sqlite3.Connection:
    # Lazy import avoids a cycle when bot.db registers ADVENTURE_MIGRATIONS.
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
            ADVENTURE_MIGRATIONS,
            ADVENTURE_DB_NAME,
            path=path,
        )
    except Exception:
        conn.close()
        raise
    return conn


def init_db(db_path=None) -> None:
    """Create or migrate the adventure database."""
    with closing(_connect(db_path)):
        pass


def _now_text(now: datetime | None = None) -> str:
    when = now or datetime.now(UTC)
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return when.astimezone(UTC).strftime(TIME_FORMAT)


def _cutoff_text(days: float, now: datetime | None = None) -> str:
    when = now or datetime.now(UTC)
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return (when.astimezone(UTC) - timedelta(days=days)).strftime(TIME_FORMAT)


def _row_to_dict(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    return dict(row)


# ---------------------------------------------------------------------------
# Chat state encoding (bounded)
# ---------------------------------------------------------------------------


def encode_chat_state(
    system_prompt: str,
    user_messages: list[str] | None,
    last_prompt: str | None = None,
) -> str:
    """Serialize the minimal chat state needed to rebuild an adventure chat."""
    messages = [
        str(message)[:MAX_CHAT_MESSAGE_CHARS]
        for message in list(user_messages or [])[-MAX_CHAT_MESSAGES:]
    ]
    data = {
        "system": str(system_prompt or "")[:MAX_CHAT_MESSAGE_CHARS],
        "messages": messages,
        "last_prompt": str(last_prompt or "")[:MAX_LAST_PROMPT_CHARS],
    }
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    while len(text) > MAX_CHAT_STATE_CHARS and len(data["messages"]) > 1:
        data["messages"].pop(0)
        text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    if len(text) > MAX_CHAT_STATE_CHARS:
        data["last_prompt"] = data["last_prompt"][:1000]
        data["system"] = data["system"][:1000]
        text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return text[:MAX_CHAT_STATE_CHARS]


def decode_chat_state(raw) -> dict:
    """Return a normalized chat state dict, tolerating legacy/corrupt rows."""
    if isinstance(raw, dict):
        data = raw
    else:
        try:
            data = json.loads(raw) if raw else {}
        except (TypeError, ValueError):
            data = {}
    if not isinstance(data, dict):
        data = {}
    messages = data.get("messages")
    if not isinstance(messages, list):
        messages = []
    messages = [str(item)[:MAX_CHAT_MESSAGE_CHARS] for item in messages[-MAX_CHAT_MESSAGES:]]
    return {
        "system": str(data.get("system") or ""),
        "messages": messages,
        "last_prompt": str(data.get("last_prompt") or ""),
    }


# ---------------------------------------------------------------------------
# Scenario / difficulty math
# ---------------------------------------------------------------------------


def normalize_scenario(value: str | None) -> str | None:
    if value is None:
        return DEFAULT_SCENARIO
    key = str(value).strip().lower()
    return key if key in SCENARIOS else None


def normalize_difficulty(value: str | None) -> str | None:
    if value is None:
        return DEFAULT_DIFFICULTY
    key = str(value).strip().lower()
    return key if key in DIFFICULTIES else None


def success_chance(action: str, scenario: str = DEFAULT_SCENARIO, difficulty: str = DEFAULT_DIFFICULTY) -> float:
    base = BASE_SUCCESS_CHANCES.get(action, 0.5)
    scenario_data = SCENARIOS.get(scenario, SCENARIOS[DEFAULT_SCENARIO])
    difficulty_data = DIFFICULTIES.get(difficulty, DIFFICULTIES[DEFAULT_DIFFICULTY])
    modifier = scenario_data["modifiers"].get(action, 0.0)
    chance = base + modifier + difficulty_data["modifier"]
    return max(0.05, min(0.95, chance))


def reward_range(
    victory: bool,
    scenario: str = DEFAULT_SCENARIO,
    difficulty: str = DEFAULT_DIFFICULTY,
) -> tuple[int, int]:
    difficulty_data = DIFFICULTIES.get(difficulty, DIFFICULTIES[DEFAULT_DIFFICULTY])
    scenario_data = SCENARIOS.get(scenario, SCENARIOS[DEFAULT_SCENARIO])
    low, high = difficulty_data["win_xp" if victory else "loss_xp"]
    multiplier = scenario_data["reward_multiplier"]
    low_scaled = max(1, int(round(low * multiplier)))
    high_scaled = max(low_scaled, int(round(high * multiplier)))
    return low_scaled, high_scaled


# ---------------------------------------------------------------------------
# Internal locked helpers
# ---------------------------------------------------------------------------


def _insert_history_locked(
    conn: sqlite3.Connection,
    row: sqlite3.Row | dict,
    outcome: str,
    xp_granted: int,
    now_text: str,
    *,
    started_at: str | None = None,
) -> int:
    cursor = conn.execute(
        """
        INSERT INTO adventure_history(
            user_id, guild_id, channel_id, scenario, difficulty, outcome,
            wins, losses, xp_granted, started_at, finished_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            row["user_id"],
            row["guild_id"],
            row["channel_id"],
            row["scenario"] or DEFAULT_SCENARIO,
            row["difficulty"] or DEFAULT_DIFFICULTY,
            outcome,
            int(row["wins"] or 0),
            int(row["losses"] or 0),
            max(0, int(xp_granted or 0)),
            started_at if started_at is not None else row["created_at"],
            now_text,
        ),
    )
    history_id = int(cursor.lastrowid)
    _trim_history_locked(conn, row["user_id"])
    return history_id


def _trim_history_locked(conn: sqlite3.Connection, user_id) -> None:
    limit = max(1, int(MAX_HISTORY_PER_USER))
    conn.execute(
        """
        DELETE FROM adventure_history
        WHERE user_id = ?
          AND id NOT IN (
              SELECT id FROM adventure_history
              WHERE user_id = ?
              ORDER BY id DESC
              LIMIT ?
          )
        """,
        (user_id, user_id, limit),
    )


def _prune_locked(conn: sqlite3.Connection, now_text: str) -> None:
    finished_cutoff = _cutoff_text(FINISHED_RETENTION_DAYS)
    history_cutoff = _cutoff_text(HISTORY_RETENTION_DAYS)
    conn.execute(
        "DELETE FROM adventure_quests "
        "WHERE status != 'active' "
        "AND COALESCE(finished_at, updated_at, created_at) < ?",
        (finished_cutoff,),
    )
    conn.execute(
        "DELETE FROM adventure_history WHERE finished_at < ?",
        (history_cutoff,),
    )


def _finish_row_locked(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    outcome: str,
    xp_granted: int,
    now_text: str,
) -> dict:
    status = _STATUS_BY_OUTCOME[outcome]
    conn.execute(
        "UPDATE adventure_quests SET status = ?, finished_at = ?, updated_at = ?, "
        "xp_earned = MAX(xp_earned, ?) WHERE id = ?",
        (status, now_text, now_text, max(0, int(xp_granted or 0)), row["id"]),
    )
    history_id = _insert_history_locked(conn, row, outcome, xp_granted, now_text)
    result = dict(row)
    result.update(
        {
            "status": status,
            "finished_at": now_text,
            "updated_at": now_text,
            "xp_earned": max(0, int(row["xp_earned"] or 0), int(xp_granted or 0)),
            "outcome": outcome,
            "history_id": history_id,
        }
    )
    return result


def _expire_stale_locked(
    conn: sqlite3.Connection,
    now_dt: datetime,
    max_age_seconds: float,
) -> list[dict]:
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=UTC)
    now_text = _now_text(now_dt)
    cutoff = (now_dt.astimezone(UTC) - timedelta(seconds=max(0.0, float(max_age_seconds)))).strftime(
        TIME_FORMAT
    )
    rows = conn.execute(
        "SELECT * FROM adventure_quests "
        "WHERE status = 'active' AND COALESCE(updated_at, created_at) < ? "
        "ORDER BY id",
        (cutoff,),
    ).fetchall()
    expired = []
    for row in rows:
        expired.append(_finish_row_locked(conn, row, "timeout", 0, now_text))
    return expired


def _cap_active_locked(conn: sqlite3.Connection, now_text: str, maximum: int) -> list[dict]:
    maximum = max(1, int(maximum))
    count = int(
        conn.execute(
            "SELECT COUNT(*) FROM adventure_quests WHERE status = 'active'"
        ).fetchone()[0]
    )
    excess = count - maximum + 1
    if excess <= 0:
        return []
    rows = conn.execute(
        "SELECT * FROM adventure_quests WHERE status = 'active' ORDER BY COALESCE(updated_at, created_at), id LIMIT ?",
        (excess,),
    ).fetchall()
    expired = []
    for row in rows:
        expired.append(_finish_row_locked(conn, row, "timeout", 0, now_text))
    return expired


# ---------------------------------------------------------------------------
# Public store API
# ---------------------------------------------------------------------------


def create_quest(
    user_id: int,
    guild_id,
    channel_id,
    scenario: str = DEFAULT_SCENARIO,
    difficulty: str = DEFAULT_DIFFICULTY,
    *,
    message_id=None,
    chat_state=None,
    last_prompt=None,
    db_path=None,
    now: datetime | None = None,
    ttl_seconds: float | None = None,
    max_active: int | None = None,
) -> dict | None:
    """Create one active quest per user atomically. Returns None if one exists."""
    scenario = normalize_scenario(scenario) or DEFAULT_SCENARIO
    difficulty = normalize_difficulty(difficulty) or DEFAULT_DIFFICULTY
    now_dt = now or datetime.now(UTC)
    now_text = _now_text(now_dt)
    ttl = ACTIVE_QUEST_TTL_SECONDS if ttl_seconds is None else ttl_seconds
    maximum = MAX_ACTIVE_QUESTS if max_active is None else max_active
    with closing(_connect(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _prune_locked(conn, now_text)
            _expire_stale_locked(conn, now_dt, ttl)
            existing = conn.execute(
                "SELECT id FROM adventure_quests WHERE user_id = ? AND status = 'active' LIMIT 1",
                (user_id,),
            ).fetchone()
            if existing is not None:
                conn.rollback()
                return None
            _cap_active_locked(conn, now_text, maximum)
            cursor = conn.execute(
                """
                INSERT INTO adventure_quests(
                    user_id, guild_id, channel_id, message_id, scenario,
                    difficulty, wins, losses, turns, status, chat_state,
                    last_prompt, xp_earned, created_at, updated_at, finished_at
                ) VALUES (?, ?, ?, ?, ?, ?, 0, 0, 0, 'active', ?, ?, 0, ?, ?, NULL)
                """,
                (
                    user_id,
                    guild_id,
                    channel_id,
                    message_id,
                    scenario,
                    difficulty,
                    chat_state,
                    last_prompt,
                    now_text,
                    now_text,
                ),
            )
            quest_id = int(cursor.lastrowid)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        row = conn.execute(
            "SELECT * FROM adventure_quests WHERE id = ?", (quest_id,)
        ).fetchone()
        return _row_to_dict(row)


def get_active_quest(user_id: int, db_path=None) -> dict | None:
    with closing(_connect(db_path)) as conn:
        row = conn.execute(
            "SELECT * FROM adventure_quests WHERE user_id = ? AND status = 'active' "
            "ORDER BY id DESC LIMIT 1",
            (user_id,),
        ).fetchone()
        return _row_to_dict(row)


def get_quest(quest_id: int, db_path=None) -> dict | None:
    with closing(_connect(db_path)) as conn:
        row = conn.execute(
            "SELECT * FROM adventure_quests WHERE id = ?", (quest_id,)
        ).fetchone()
        return _row_to_dict(row)


def list_active_quests(db_path=None) -> list[dict]:
    with closing(_connect(db_path)) as conn:
        rows = conn.execute(
            "SELECT * FROM adventure_quests WHERE status = 'active' ORDER BY id"
        ).fetchall()
        return [dict(row) for row in rows]


def update_quest_progress(
    quest_id: int,
    *,
    wins=None,
    losses=None,
    turns=None,
    chat_state=None,
    last_prompt=None,
    message_id=None,
    channel_id=None,
    db_path=None,
    now: datetime | None = None,
) -> dict | None:
    """Update active quest progress atomically. None fields are left unchanged."""
    now_text = _now_text(now)
    sets = ["updated_at = ?"]
    params: list = [now_text]
    for column, value in (
        ("wins", wins),
        ("losses", losses),
        ("turns", turns),
        ("chat_state", chat_state),
        ("last_prompt", last_prompt),
        ("message_id", message_id),
        ("channel_id", channel_id),
    ):
        if value is not None:
            sets.append(f"{column} = ?")
            params.append(value)
    params.append(quest_id)
    with closing(_connect(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            cursor = conn.execute(
                f"UPDATE adventure_quests SET {', '.join(sets)} "
                "WHERE id = ? AND status = 'active'",
                params,
            )
            if cursor.rowcount == 0:
                conn.rollback()
                return None
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        row = conn.execute(
            "SELECT * FROM adventure_quests WHERE id = ?", (quest_id,)
        ).fetchone()
        return _row_to_dict(row)


def finish_quest(
    quest_id: int,
    outcome: str,
    *,
    xp_granted: int = 0,
    db_path=None,
    now: datetime | None = None,
) -> dict | None:
    """Atomically finish an active quest once and append its history row."""
    if outcome not in VALID_OUTCOMES:
        raise ValueError(f"invalid adventure outcome: {outcome!r}")
    now_dt = now or datetime.now(UTC)
    now_text = _now_text(now_dt)
    with closing(_connect(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT * FROM adventure_quests WHERE id = ? AND status = 'active'",
                (quest_id,),
            ).fetchone()
            if row is None:
                conn.rollback()
                return None
            result = _finish_row_locked(conn, row, outcome, xp_granted, now_text)
            _prune_locked(conn, now_text)
            conn.commit()
            return result
        except BaseException:
            conn.rollback()
            raise


def cancel_active_quest(
    user_id: int, *, db_path=None, now: datetime | None = None
) -> dict | None:
    """Cancel and record the user's active quest, if any."""
    now_dt = now or datetime.now(UTC)
    now_text = _now_text(now_dt)
    with closing(_connect(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT * FROM adventure_quests WHERE user_id = ? AND status = 'active' "
                "ORDER BY id DESC LIMIT 1",
                (user_id,),
            ).fetchone()
            if row is None:
                conn.rollback()
                return None
            result = _finish_row_locked(conn, row, "cancelled", 0, now_text)
            conn.commit()
            return result
        except BaseException:
            conn.rollback()
            raise


def record_quest_xp(
    quest_id: int,
    history_id: int,
    xp_granted: int,
    *,
    db_path=None,
) -> bool:
    """Record the XP actually granted for a finished quest."""
    amount = max(0, int(xp_granted or 0))
    with closing(_connect(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "UPDATE adventure_history SET xp_granted = ? WHERE id = ?",
                (amount, history_id),
            )
            cursor = conn.execute(
                "UPDATE adventure_quests SET xp_earned = ? WHERE id = ?",
                (amount, quest_id),
            )
            conn.commit()
            return cursor.rowcount > 0
        except BaseException:
            conn.rollback()
            raise


def expire_stale_quests(
    max_age_seconds: float = ACTIVE_QUEST_TTL_SECONDS,
    *,
    db_path=None,
    now: datetime | None = None,
) -> list[dict]:
    """Close active quests idle for longer than the resume window."""
    now_dt = now or datetime.now(UTC)
    with closing(_connect(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            expired = _expire_stale_locked(conn, now_dt, max_age_seconds)
            if expired:
                _prune_locked(conn, _now_text(now_dt))
            conn.commit()
            return expired
        except BaseException:
            conn.rollback()
            raise


def get_user_stats(
    user_id: int,
    *,
    history_limit: int = STATS_HISTORY_LIMIT,
    db_path=None,
) -> dict:
    limit = max(1, min(int(history_limit), 200))
    with closing(_connect(db_path)) as conn:
        grouped = conn.execute(
            "SELECT outcome, COUNT(*) AS count, COALESCE(SUM(xp_granted), 0) AS xp "
            "FROM adventure_history WHERE user_id = ? GROUP BY outcome",
            (user_id,),
        ).fetchall()
        counts = {str(row["outcome"]): int(row["count"]) for row in grouped}
        xp_row = conn.execute(
            "SELECT COALESCE(SUM(xp_granted), 0) FROM adventure_history WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        rows = conn.execute(
            "SELECT scenario, difficulty, outcome, wins, losses, xp_granted, "
            "started_at, finished_at FROM adventure_history "
            "WHERE user_id = ? ORDER BY id DESC LIMIT ?",
            (user_id, limit),
        ).fetchall()
        history = [dict(row) for row in rows]
    victories = counts.get("victory", 0)
    defeats = counts.get("defeat", 0)
    total = sum(counts.values())
    completions = victories + defeats
    win_rate = (victories / completions) if completions else 0.0
    return {
        "user_id": user_id,
        "total": total,
        "completions": completions,
        "victories": victories,
        "defeats": defeats,
        "cancelled": counts.get("cancelled", 0),
        "timeouts": counts.get("timeout", 0),
        "errors": counts.get("error", 0),
        "xp_granted": int(xp_row[0] or 0),
        "win_rate": win_rate,
        "history": history,
    }
