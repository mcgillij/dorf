import asyncio
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
import logging
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from bot import adventure_store
from bot import config
from bot import notes
from bot import preferences
from bot import reminders
from bot import server_config
from bot import voice_ops
from bot.config import CHAT_HISTORY_DB
from bot.constants import (
    AVATAR_STATE_DB_PATH,
    EMOJI_DB,
    FACTION_DB,
    INSULT_DB,
    MACRO_DB,
    METRICS_DB,
    NEWS_DB,
    XP_DB,
)
from bot.migrations import (
    AVATAR_STATE_MIGRATIONS,
    CHAT_HISTORY_MIGRATIONS,
    EMOJI_MIGRATIONS,
    FACTION_MIGRATIONS,
    INSULT_DB_MIGRATIONS,
    LEVELING_MIGRATIONS,
    MACROS_MIGRATIONS,
    METRICS_MIGRATIONS,
    NEWS_DB_MIGRATIONS,
    QUOTES_MIGRATIONS,
    VOICE_RESPONSES_MIGRATIONS,
    DatabaseSpec,
    apply_migrations,
)

logger = logging.getLogger(__name__)

CHAT_HISTORY_DB_PATH = CHAT_HISTORY_DB

# Files the bot writes per message/reaction. WAL + busy_timeout make
# concurrent writers (bot + whisper worker + external Godot client reading
# avatar_state.db) wait instead of failing with "database is locked".
# journal_mode=WAL is persistent per database file, so applying it once at
# startup fixes every later connection.
SQLITE_FILES = (
    "voice_responses.db",
    "avatar_state.db",
    "emojis.db",
    "macros.db",
    "faction_data.db",
    "metrics.db",
    "news_agent.db",
    "insult.db",
    "xp_users.db",
    "quotes.db",
    adventure_store.resolve_db_path(),
    preferences.resolve_db_path(),
    reminders.resolve_db_path(),
    server_config.resolve_db_path(),
    notes.resolve_db_path(),
    voice_ops.resolve_db_path(),
    os.getenv("MODERATION_DB", "").strip()
    or str(Path(__file__).resolve().parents[1] / "moderation.db"),
    CHAT_HISTORY_DB_PATH,
)

BUSY_TIMEOUT_MS = 5000


class EventWriter:
    """One ordered writer per activity database, independent of Discord I/O."""

    def __init__(self, name):
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"sqlite-{name}")
        self._slots = asyncio.Semaphore(32)

    async def run(self, transaction, *args):
        # Backpressure stays on the async side. The SQLite transaction owns
        # its connection from open through commit/rollback and close.
        async with self._slots:
            return await asyncio.get_running_loop().run_in_executor(self._worker, transaction, *args)


def open_db(path: str, *, timeout: float = 5.0) -> sqlite3.Connection:
    """Open a SQLite connection with a per-connection busy timeout.

    journal_mode=WAL is persistent per database file (applied once at startup
    by ensure_sqlite_pragmas), but busy_timeout is per-connection — without it
    every short-lived connection fails instantly with "database is locked"
    when another writer (bot, whisper worker, external Godot client) holds the
    file. Always open connections through this helper.
    """
    conn = sqlite3.connect(path, timeout=timeout)
    conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    return conn


def ensure_sqlite_pragmas(paths=SQLITE_FILES) -> None:
    for path in paths:
        try:
            with closing(open_db(path)) as conn:
                mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
                conn.commit()
            if str(mode).lower() != "wal":
                logger.warning("sqlite WAL not enabled for %s (mode=%s)", path, mode)
            else:
                logger.info("sqlite pragmas applied: %s", path)
        except Exception:
            logger.exception("sqlite pragma setup failed for %s", path)


def sweep_voice_responses(path: str = "voice_responses.db", max_age_days: int = 30) -> int:
    """Prune transcript history older than max_age_days. Returns rows deleted.

    voice_responses.db grows one row per transcribed utterance forever; this
    is called from the whisper worker's hourly retention sweep. The datetime
    column is UTC 'YYYY-MM-DD HH:MM:SS' strings — lexical comparison is exact.
    """
    cutoff = (
        datetime.now(timezone.utc) - timedelta(days=max_age_days)
    ).strftime("%Y-%m-%d %H:%M:%S")
    try:
        with closing(open_db(path)) as conn:
            cursor = conn.execute(
                "DELETE FROM voice_responses WHERE datetime < ?", (cutoff,)
            )
            conn.commit()
            return cursor.rowcount if cursor.rowcount > 0 else 0
    except Exception:
        logger.exception("voice_responses sweep failed for %s", path)
        return 0


def startup_database_specs() -> tuple[DatabaseSpec, ...]:
    """Every known bot SQLite database and its ordered migrations."""
    # Imported locally: moderation imports utilities/history, which import db.
    from bot import moderation as moderation_module

    return (
        DatabaseSpec(
            "voice_responses.db", "voice_responses.db", VOICE_RESPONSES_MIGRATIONS
        ),
        DatabaseSpec(
            "chat_history.db", config.CHAT_HISTORY_DB, CHAT_HISTORY_MIGRATIONS
        ),
        DatabaseSpec("quotes.db", "quotes.db", QUOTES_MIGRATIONS),
        DatabaseSpec(
            "adventure.db",
            adventure_store.resolve_db_path(),
            adventure_store.ADVENTURE_MIGRATIONS,
        ),
        DatabaseSpec("macros.db", MACRO_DB, MACROS_MIGRATIONS),
        DatabaseSpec("news_agent.db", NEWS_DB, NEWS_DB_MIGRATIONS),
        DatabaseSpec("insult.db", INSULT_DB, INSULT_DB_MIGRATIONS),
        DatabaseSpec(
            "avatar_state.db", AVATAR_STATE_DB_PATH, AVATAR_STATE_MIGRATIONS
        ),
        DatabaseSpec("emojis.db", EMOJI_DB, EMOJI_MIGRATIONS),
        DatabaseSpec("faction_data.db", FACTION_DB, FACTION_MIGRATIONS),
        DatabaseSpec("xp_users.db", XP_DB, LEVELING_MIGRATIONS),
        DatabaseSpec("metrics.db", METRICS_DB, METRICS_MIGRATIONS),
        DatabaseSpec(
            "preferences.db",
            preferences.resolve_db_path(),
            preferences.PREFERENCES_MIGRATIONS,
        ),
        DatabaseSpec(
            "reminders.db",
            reminders.resolve_db_path(),
            reminders.REMINDERS_MIGRATIONS,
        ),
        DatabaseSpec(
            "server_config.db",
            server_config.resolve_db_path(),
            server_config.SERVER_CONFIG_MIGRATIONS,
        ),
        DatabaseSpec(
            "notes.db",
            notes.resolve_db_path(),
            notes.NOTES_MIGRATIONS,
        ),
        DatabaseSpec(
            "voice_ops.db",
            voice_ops.resolve_db_path(),
            voice_ops.VOICE_OPS_MIGRATIONS,
        ),
        DatabaseSpec(
            "moderation.db",
            moderation_module.resolve_db_path(),
            moderation_module.MODERATION_MIGRATIONS,
        ),
    )


class SQLiteDB:
    def __init__(self, db_name="voice_responses.db"):
        logger.info("initializing the database")
        self.db_name = db_name

    def create_table(self):
        """Create or migrate the transcript table, preserving legacy rows."""
        logger.info("Creating table")
        with closing(open_db(self.db_name)) as conn:
            apply_migrations(
                conn,
                VOICE_RESPONSES_MIGRATIONS,
                "voice_responses.db",
                path=self.db_name,
            )

    def insert_entry(self, user_id: str, message: str, *, trace_id: str | None = None):
        """Store one transcript per trace ID. Legacy callers may omit it."""
        logger.info("Inserting entry into the db")
        # UTC, unambiguous, joinable with the other DBs' timestamps.
        timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        with closing(open_db(self.db_name)) as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO voice_responses(user_id, message, datetime, trace_id)
                VALUES(?, ?, ?, ?)
                ON CONFLICT(trace_id) DO NOTHING
            """,
                (user_id, message.strip(), timestamp, trace_id),
            )
            conn.commit()
