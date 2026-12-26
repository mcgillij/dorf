"""Tunable SQLite chat history shared by LM Studio chat sessions."""

import logging
import os
import threading
import time
from contextlib import closing
from dataclasses import dataclass

from bot import config
from bot.db import open_db

logger = logging.getLogger(__name__)

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS chat_messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        conversation_id TEXT NOT NULL,
        persona TEXT NOT NULL,
        guild_id INTEGER,
        channel_id INTEGER,
        user_id INTEGER,
        author_name TEXT,
        role TEXT CHECK(role IN ('user','assistant')) NOT NULL,
        content TEXT NOT NULL,
        created_at INTEGER NOT NULL,
        source TEXT NOT NULL DEFAULT 'text',
        turn_id TEXT,
        UNIQUE(turn_id, role)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_chat_scope ON chat_messages(conversation_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_chat_retention ON chat_messages(created_at)",
)

_initialized_paths: set[str] = set()
_init_lock = threading.Lock()


@dataclass
class ChatMessage:
    role: str
    content: str
    created_at: int
    author_name: str | None = None
    user_id: int | None = None
    source: str = "text"


def label_user_content(content: str, user_id: int | None) -> str:
    """Match the prompt labeling applied to replayed and current user turns."""
    if user_id is None:
        return content
    return f"{user_id}: {content}"


def _connect(db_path: str):
    cache_key = None if db_path == ":memory:" else os.path.abspath(db_path)
    conn = open_db(db_path)
    try:
        if cache_key is None or cache_key not in _initialized_paths:
            with _init_lock:
                if cache_key is None or cache_key not in _initialized_paths:
                    conn.execute("PRAGMA journal_mode=WAL")
                    for statement in _SCHEMA:
                        conn.execute(statement)
                    conn.commit()
                    if cache_key is not None:
                        try:
                            os.chmod(db_path, 0o600)
                        except OSError:
                            pass
                        _initialized_paths.add(cache_key)
    except BaseException:
        conn.close()
        raise
    return conn


def record_exchange(
    conversation_id: str,
    persona: str,
    user_content: str,
    assistant_content: str,
    *,
    guild_id=None,
    channel_id=None,
    user_id=None,
    author_name=None,
    turn_id=None,
    source="text",
    db_path=None,
    now=None,
) -> None:
    """Store one user/assistant exchange in a single transaction."""
    path = config.CHAT_HISTORY_DB if db_path is None else db_path
    created_at = int(time.time() if now is None else now)
    rows = (
        (
            conversation_id,
            persona,
            guild_id,
            channel_id,
            user_id,
            author_name,
            "user",
            user_content,
            created_at,
            source,
            turn_id,
        ),
        (
            conversation_id,
            persona,
            guild_id,
            channel_id,
            user_id,
            author_name,
            "assistant",
            assistant_content,
            created_at,
            source,
            turn_id,
        ),
    )
    with closing(_connect(path)) as conn:
        with conn:
            conn.executemany(
                """
                INSERT INTO chat_messages (
                    conversation_id, persona, guild_id, channel_id, user_id,
                    author_name, role, content, created_at, source, turn_id
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(turn_id, role) DO NOTHING
                """,
                rows,
            )


def get_recorded_response(
    conversation_id: str,
    turn_id: str,
    *,
    persona: str | None = None,
    db_path=None,
) -> str | None:
    """Return the stored assistant reply for a completed turn, if any."""
    if not conversation_id or not turn_id:
        return None
    path = config.CHAT_HISTORY_DB if db_path is None else db_path
    params: list[object] = [conversation_id, turn_id]
    query = """
        SELECT content
        FROM chat_messages
        WHERE conversation_id = ? AND turn_id = ? AND role = 'assistant'
    """
    if persona is not None:
        query += " AND persona = ?"
        params.append(persona)
    query += " ORDER BY id DESC LIMIT 1"
    with closing(_connect(path)) as conn:
        row = conn.execute(query, params).fetchone()
    if not row or not isinstance(row[0], str) or not row[0].strip():
        return None
    return row[0]


def load_history(
    conversation_id: str,
    *,
    max_messages=None,
    max_age_days=None,
    max_chars=None,
    db_path=None,
    now=None,
    user_labels: bool = False,
    exclude_turn_id: str | None = None,
) -> list[ChatMessage]:
    """Load chronological history within message, age, and character budgets."""
    path = config.CHAT_HISTORY_DB if db_path is None else db_path
    limit = config.CHAT_HISTORY_MAX_MESSAGES if max_messages is None else max_messages
    age_days = config.CHAT_HISTORY_MAX_AGE_DAYS if max_age_days is None else max_age_days
    char_budget = config.CHAT_HISTORY_MAX_CHARS if max_chars is None else max_chars
    if limit <= 0 or char_budget <= 0:
        return []

    now_s = time.time() if now is None else now
    cutoff = now_s - float(age_days) * 86400 if age_days and age_days > 0 else None

    where = ["conversation_id = ?"]
    params: list[object] = [conversation_id]
    if cutoff is not None:
        where.append("created_at >= ?")
        params.append(cutoff)
    if exclude_turn_id is not None:
        where.append("(turn_id IS NULL OR turn_id != ?)")
        params.append(exclude_turn_id)
    params.append(int(limit))
    query = f"""
        SELECT role, content, created_at, author_name, user_id, source
        FROM chat_messages
        WHERE {' AND '.join(where)}
        ORDER BY created_at DESC, id DESC
        LIMIT ?
    """
    with closing(_connect(path)) as conn:
        rows = conn.execute(query, params).fetchall()

    selected: list[ChatMessage] = []
    used = 0
    for role, content, created_at, author_name, user_id, source in rows:
        budgeted = (
            label_user_content(content or "", user_id)
            if user_labels and role == "user"
            else (content or "")
        )
        length = len(budgeted)
        if used + length > char_budget:
            break
        selected.append(
            ChatMessage(
                role=role,
                content=content,
                created_at=created_at,
                author_name=author_name,
                user_id=user_id,
                source=source,
            )
        )
        used += length
    selected.reverse()
    # Do not start prompt history with an answer whose question was trimmed.
    while selected and selected[0].role == "assistant":
        selected.pop(0)
    return selected


def sweep_chat_history(*, retention_days=None, db_path=None, now=None) -> int:
    """Delete chat rows older than the retention window. Returns rows deleted."""
    days = config.CHAT_HISTORY_RETENTION_DAYS if retention_days is None else retention_days
    if days is None or days <= 0:
        return 0
    path = config.CHAT_HISTORY_DB if db_path is None else db_path
    cutoff = (time.time() if now is None else now) - float(days) * 86400
    try:
        with closing(_connect(path)) as conn:
            with conn:
                cursor = conn.execute(
                    "DELETE FROM chat_messages WHERE created_at < ?", (cutoff,)
                )
            deleted = cursor.rowcount if cursor.rowcount > 0 else 0
            if deleted:
                logger.info("chat_history.swept deleted=%d", deleted)
            return deleted
    except Exception as e:
        logger.error("chat_history.sweep_failed error=%s", type(e).__name__)
        return 0
