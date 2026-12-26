"""Tests for the tunable SQLite chat history store."""

import asyncio
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from bot import config, history

CLIENT_DIR = Path(__file__).resolve().parents[1]


def _rows(path):
    conn = sqlite3.connect(path)
    try:
        return conn.execute(
            """
            SELECT conversation_id, persona, guild_id, channel_id, user_id,
                   author_name, role, content, created_at, source, turn_id
            FROM chat_messages ORDER BY id
            """
        ).fetchall()
    finally:
        conn.close()


def test_schema_initialized_idempotently(tmp_path):
    db_path = tmp_path / "chat.db"
    assert history.load_history("missing", db_path=str(db_path)) == []
    assert history.load_history("missing", db_path=str(db_path)) == []

    conn = sqlite3.connect(db_path)
    try:
        columns = [row[1] for row in conn.execute("PRAGMA table_info(chat_messages)")]
        indexes = {
            row[1]
            for row in conn.execute(
                "SELECT type, name FROM sqlite_master WHERE type = 'index'"
            )
        }
        sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'chat_messages'"
        ).fetchone()[0]
    finally:
        conn.close()

    assert columns == [
        "id",
        "conversation_id",
        "persona",
        "guild_id",
        "channel_id",
        "user_id",
        "author_name",
        "role",
        "content",
        "created_at",
        "source",
        "turn_id",
    ]
    assert {"idx_chat_scope", "idx_chat_retention"} <= indexes
    assert "UNIQUE(turn_id, role)" in sql
    assert "CHECK(role IN ('user','assistant'))" in sql


def test_record_and_load_chronological_with_metadata(tmp_path):
    db_path = str(tmp_path / "chat.db")
    history.record_exchange(
        "conv-1",
        "derf",
        "first",
        "first answer",
        guild_id=10,
        channel_id=20,
        user_id=30,
        author_name="Alice",
        turn_id="t1",
        source="text",
        db_path=db_path,
        now=1000,
    )
    history.record_exchange(
        "conv-1",
        "derf",
        "second",
        "second answer",
        guild_id=10,
        channel_id=20,
        user_id=31,
        author_name="Bob",
        turn_id="t2",
        source="voice",
        db_path=db_path,
        now=1010,
    )

    messages = history.load_history(
        "conv-1", db_path=db_path, now=2000, max_age_days=0, max_chars=1000
    )
    assert [(m.role, m.content, m.created_at) for m in messages] == [
        ("user", "first", 1000),
        ("assistant", "first answer", 1000),
        ("user", "second", 1010),
        ("assistant", "second answer", 1010),
    ]
    assert messages[0].user_id == 30
    assert messages[0].author_name == "Alice"
    assert messages[0].source == "text"
    assert messages[2].source == "voice"

    stored = _rows(db_path)
    assert stored[0] == (
        "conv-1",
        "derf",
        10,
        20,
        30,
        "Alice",
        "user",
        "first",
        1000,
        "text",
        "t1",
    )
    assert stored[1][6:] == ("assistant", "first answer", 1000, "text", "t1")


def test_scope_isolation(tmp_path):
    db_path = str(tmp_path / "chat.db")
    history.record_exchange("a", "derf", "a-user", "a-answer", db_path=db_path, now=100)
    history.record_exchange("b", "nic", "b-user", "b-answer", db_path=db_path, now=100)

    a = history.load_history("a", db_path=db_path, max_age_days=0, now=200)
    assert [m.content for m in a] == ["a-user", "a-answer"]
    assert history.load_history("missing", db_path=db_path, max_age_days=0, now=200) == []


def test_age_cutoff_and_max_messages_intersection(tmp_path):
    db_path = str(tmp_path / "chat.db")
    base = 1_000_000
    history.record_exchange(
        "c",
        "derf",
        "old-u",
        "old-a",
        db_path=db_path,
        now=base,
        session_ttl_hours=0,
    )
    history.record_exchange(
        "c",
        "derf",
        "mid-u",
        "mid-a",
        db_path=db_path,
        now=base + 8 * 86400,
        session_ttl_hours=0,
    )
    history.record_exchange(
        "c",
        "derf",
        "new-u",
        "new-a",
        db_path=db_path,
        now=base + 16 * 86400,
        session_ttl_hours=0,
    )

    now = base + 16 * 86400
    kept = history.load_history(
        "c",
        db_path=db_path,
        max_age_days=14,
        max_messages=4,
        max_chars=1000,
        now=now,
        session_ttl_hours=0,
    )
    assert [m.content for m in kept] == ["mid-u", "mid-a", "new-u", "new-a"]

    limited = history.load_history(
        "c",
        db_path=db_path,
        max_age_days=14,
        max_messages=3,
        max_chars=1000,
        now=now,
        session_ttl_hours=0,
    )
    # The oldest assistant turn is dropped rather than orphaning an answer.
    assert [m.content for m in limited] == ["new-u", "new-a"]

    no_age_cutoff = history.load_history(
        "c",
        db_path=db_path,
        max_age_days=0,
        max_messages=10,
        max_chars=1000,
        now=now,
        session_ttl_hours=0,
    )
    assert len(no_age_cutoff) == 6
    assert no_age_cutoff[0].content == "old-u"


def test_max_chars_keeps_whole_newest_messages(tmp_path):
    db_path = str(tmp_path / "chat.db")
    history.record_exchange("c", "derf", "u1111", "a1111", db_path=db_path, now=100)
    history.record_exchange("c", "derf", "u2222", "a2222", db_path=db_path, now=200)

    # Newest pair is 10 chars total and fits exactly.
    assert [
        m.content
        for m in history.load_history(
            "c", db_path=db_path, max_age_days=0, max_chars=10, now=300
        )
    ] == ["u2222", "a2222"]

    # 15 chars fits the newest pair plus the previous assistant message, then
    # drops that orphaned assistant response at the trimmed boundary.
    assert [
        m.content
        for m in history.load_history(
            "c", db_path=db_path, max_age_days=0, max_chars=15, now=300
        )
    ] == ["u2222", "a2222"]

    # If even the newest message does not fit, nothing is returned.
    assert (
        history.load_history(
            "c", db_path=db_path, max_age_days=0, max_chars=4, now=300
        )
        == []
    )


def test_same_timestamp_uses_insertion_order(tmp_path):
    db_path = str(tmp_path / "chat.db")
    history.record_exchange("c", "derf", "u1", "a1", db_path=db_path, now=500)
    history.record_exchange("c", "derf", "u2", "a2", db_path=db_path, now=500)

    messages = history.load_history(
        "c", db_path=db_path, max_age_days=0, max_chars=1000, now=600
    )
    assert [m.content for m in messages] == ["u1", "a1", "u2", "a2"]


def test_duplicate_turn_id_is_idempotent(tmp_path):
    db_path = str(tmp_path / "chat.db")
    history.record_exchange(
        "c", "derf", "u1", "a1", turn_id="same", db_path=db_path, now=100
    )
    history.record_exchange(
        "c", "derf", "u-changed", "a-changed", turn_id="same", db_path=db_path, now=200
    )
    rows = _rows(db_path)
    assert len(rows) == 2
    assert [row[7] for row in rows] == ["u1", "a1"]
    assert rows[0][8] == 100

    # turn_id=None is not subject to the nullable unique constraint.
    history.record_exchange("c", "derf", "x", "y", turn_id=None, db_path=db_path, now=300)
    history.record_exchange("c", "derf", "x2", "y2", turn_id=None, db_path=db_path, now=400)
    assert len(_rows(db_path)) == 6


def test_sweep_retention_and_zero_disables(tmp_path, caplog):
    db_path = str(tmp_path / "chat.db")
    base = 5_000_000
    history.record_exchange(
        "c", "derf", "old", "old-a", db_path=db_path, now=base, session_ttl_hours=0
    )
    history.record_exchange(
        "c",
        "derf",
        "new",
        "new-a",
        db_path=db_path,
        now=base + 40 * 86400,
        session_ttl_hours=0,
    )

    now = base + 40 * 86400
    assert history.sweep_chat_history(retention_days=0, db_path=db_path, now=now) == 0
    assert len(_rows(db_path)) == 4

    deleted = history.sweep_chat_history(retention_days=30, db_path=db_path, now=now)
    assert deleted == 2
    assert [row[7] for row in _rows(db_path)] == ["new", "new-a"]

    # Retention disabled again is a no-op.
    assert history.sweep_chat_history(retention_days=0, db_path=db_path, now=now) == 0
    assert len(_rows(db_path)) == 2


def test_sweep_errors_are_logged_by_type_only(tmp_path, caplog):
    secret = "private-sweep-marker"
    caplog.set_level("INFO")
    result = history.sweep_chat_history(
        retention_days=30, db_path=str(tmp_path / f"{secret}-missing" / "dir" / "chat.db")
    )
    assert result == 0
    assert "chat_history.sweep_failed error=" in caplog.text
    assert secret not in caplog.text


def test_config_defaults_are_used_when_not_passed(tmp_path, monkeypatch):
    db_path = str(tmp_path / "flat.db")
    monkeypatch.setattr(config, "CHAT_HISTORY_DB", db_path)
    monkeypatch.setattr(config, "CHAT_HISTORY_MAX_MESSAGES", 2)
    monkeypatch.setattr(config, "CHAT_HISTORY_MAX_AGE_DAYS", 0.0)
    monkeypatch.setattr(config, "CHAT_HISTORY_MAX_CHARS", 30)
    monkeypatch.setattr(config, "CHAT_HISTORY_RETENTION_DAYS", 0.0)

    history.record_exchange("c", "derf", "one", "two", now=100)

    # Default max_messages=2 keeps the newest two rows of the second exchange.
    history.record_exchange("c", "derf", "three", "four", now=200)
    assert [m.content for m in history.load_history("c", now=300)] == ["three", "four"]

    assert history.sweep_chat_history(now=300) == 0
    assert len(_rows(db_path)) == 4


def test_config_env_validation_names_variable():
    base_env = {
        **os.environ,
        "DISCORD_BOT_TOKEN": "x",
        "NIC_DISCORD_BOT_TOKEN": "x",
        "VOICE_CHANNEL_ID": "1",
        "CHAT_CHANNEL_ID": "2",
    }
    for name in (
        "CHAT_HISTORY_DB",
        "CHAT_HISTORY_MAX_MESSAGES",
        "CHAT_HISTORY_MAX_AGE_DAYS",
        "CHAT_HISTORY_MAX_CHARS",
        "CHAT_HISTORY_RETENTION_DAYS",
        "CHAT_HISTORY_SESSION_TTL_HOURS",
        "LLM_TIMEOUT_S",
        "LLM_MAX_CONCURRENCY",
    ):
        base_env.pop(name, None)

    for name, bad in [
        ("CHAT_HISTORY_MAX_MESSAGES", "0"),
        ("CHAT_HISTORY_MAX_CHARS", "nope"),
        ("CHAT_HISTORY_MAX_AGE_DAYS", "-1"),
        ("CHAT_HISTORY_MAX_AGE_DAYS", "nan"),
        ("CHAT_HISTORY_MAX_AGE_DAYS", "inf"),
        ("CHAT_HISTORY_RETENTION_DAYS", "-0.1"),
        ("CHAT_HISTORY_RETENTION_DAYS", "nan"),
        ("CHAT_HISTORY_SESSION_TTL_HOURS", "-1"),
        ("CHAT_HISTORY_SESSION_TTL_HOURS", "nan"),
        ("CHAT_HISTORY_SESSION_TTL_HOURS", "inf"),
        ("LLM_TIMEOUT_S", "inf"),
        ("LLM_MAX_CONCURRENCY", "0"),
    ]:
        env = {**base_env, name: bad}
        result = subprocess.run(
            [sys.executable, "-c", "import bot.config"],
            cwd=CLIENT_DIR,
            env=env,
            capture_output=True,
            text=True,
        )
        assert result.returncode != 0
        assert name in result.stderr


def test_history_functions_are_sync_callable_without_event_loop(tmp_path):
    # Guards against accidentally making the storage helpers async.
    db_path = str(tmp_path / "chat.db")
    result = asyncio.run(
        asyncio.to_thread(
            history.record_exchange, "c", "derf", "u", "a", db_path=db_path, now=1
        )
    )
    assert result is None
    assert len(_rows(db_path)) == 2


def test_chat_history_db_default_is_absolute_path():
    base_env = {
        **os.environ,
        "DISCORD_BOT_TOKEN": "x",
        "NIC_DISCORD_BOT_TOKEN": "x",
        "VOICE_CHANNEL_ID": "1",
        "CHAT_CHANNEL_ID": "2",
        "CHAT_HISTORY_DB": "",
    }
    result = subprocess.run(
        [sys.executable, "-c", "import bot.config as c; print(c.CHAT_HISTORY_DB)"],
        cwd=CLIENT_DIR,
        env=base_env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str((CLIENT_DIR / "chat_history.db").resolve())


def test_recorded_response_lookup_and_exclude(tmp_path):
    db_path = str(tmp_path / "chat.db")
    history.record_exchange(
        "c",
        "derf",
        "question",
        "stored answer",
        guild_id=1,
        channel_id=2,
        user_id=3,
        author_name="A",
        turn_id="t1",
        db_path=db_path,
        now=100,
    )
    assert (
        history.get_recorded_response(
            "c", "t1", persona="derf", db_path=db_path, now=200
        )
        == "stored answer"
    )
    assert (
        history.get_recorded_response(
            "c", "t1", persona="nic", db_path=db_path, now=200
        )
        is None
    )
    assert (
        history.get_recorded_response("other", "t1", db_path=db_path, now=200)
        is None
    )
    assert (
        history.get_recorded_response("c", "missing", db_path=db_path, now=200)
        is None
    )
    assert history.load_history(
        "c", db_path=db_path, exclude_turn_id="t1", max_age_days=0, now=200
    ) == []


def test_user_labels_count_toward_char_budget(tmp_path):
    db_path = str(tmp_path / "chat.db")
    history.record_exchange(
        "c", "derf", "12345", "12345", user_id=100, db_path=db_path, now=100
    )
    # Raw content is 10 chars, but the labeled prompt is "100: 12345" (10)
    # plus the assistant's "12345" (5) = 15 budgeted chars.
    assert len(
        history.load_history(
            "c",
            db_path=db_path,
            max_age_days=0,
            max_chars=15,
            user_labels=True,
            now=200,
        )
    ) == 2
    assert (
        history.load_history(
            "c",
            db_path=db_path,
            max_age_days=0,
            max_chars=14,
            user_labels=True,
            now=200,
        )
        == []
    )


def test_new_database_permissions_are_private(tmp_path):
    db_path = tmp_path / "private.db"
    history.record_exchange("c", "derf", "u", "a", db_path=str(db_path), now=1)
    mode = db_path.stat().st_mode & 0o777
    assert mode == 0o600


def test_concurrent_readers_and_writers(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    db_path = str(tmp_path / "chat.db")

    def write(index):
        history.record_exchange(
            "c",
            "derf",
            f"u{index}",
            f"a{index}",
            turn_id=f"t{index}",
            db_path=db_path,
            now=100 + index,
        )

    def read(_index):
        return history.load_history(
            "c", db_path=db_path, max_age_days=0, max_chars=10_000, now=10_000
        )

    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = [pool.submit(write, i) for i in range(20)]
        futures += [pool.submit(read, i) for i in range(10)]
        for future in futures:
            future.result()
    assert len(_rows(db_path)) == 40


def test_sqlite_files_include_chat_history_db():
    from bot import db

    assert config.CHAT_HISTORY_DB in db.SQLITE_FILES
    assert db.CHAT_HISTORY_DB_PATH == config.CHAT_HISTORY_DB


def test_whisper_worker_sweep_invokes_chat_history(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    import whisper_worker
    from bot import chroma

    calls = []
    sweep = object()
    monkeypatch.setattr(whisper_worker, "sweep_voice_responses", lambda *a: 0)

    async def fake_audio_sweep():
        return 0, 0, 0

    async def fake_chroma_sweep(**kwargs):
        return 0

    monkeypatch.setattr(chroma, "sweep_old_documents", fake_chroma_sweep)
    monkeypatch.setattr(
        history, "sweep_chat_history", lambda: calls.append(sweep) or 2
    )
    fake_self = type("FakeWorker", (), {})()
    fake_self.sweep_old_audio = fake_audio_sweep
    asyncio.run(whisper_worker.WhisperWorker._sweep_history(fake_self))
    assert calls == [sweep]


def test_memory_settings_defaults_upsert_and_validation(tmp_path):
    db_path = str(tmp_path / "chat.db")
    assert history.get_memory_mode(None, None, "derf", db_path=db_path) == "none"
    assert history.get_memory_mode(10, 20, "derf", db_path=db_path) == "none"

    assert (
        history.set_memory_mode(
            10, 20, "derf", "user", scope="text", updated_by=30, db_path=db_path, now=100
        )
        == "user"
    )
    assert history.get_memory_mode(10, 20, "derf", scope="text", db_path=db_path) == "user"
    assert history.get_memory_mode(10, 21, "derf", scope="text", db_path=db_path) == "none"
    assert history.get_memory_mode(10, 20, "nic", scope="text", db_path=db_path) == "none"

    assert (
        history.set_memory_mode(
            0, 0, "pet", "pet", scope="pet", db_path=db_path, now=200
        )
        == "pet"
    )
    assert history.get_memory_mode(0, 0, "pet", scope="pet", db_path=db_path) == "pet"

    # Voice scope coexists with text on the same guild/channel/persona.
    assert (
        history.set_memory_mode(
            10, 20, "derf", "room", scope="voice", updated_by=32, db_path=db_path, now=250
        )
        == "room"
    )
    assert (
        history.set_memory_mode(
            10, 20, "derf", "channel", scope="text", updated_by=31, db_path=db_path, now=300
        )
        == "channel"
    )
    with closing(sqlite3.connect(db_path)) as conn:
        rows = conn.execute(
            """
            SELECT guild_id, channel_id, persona, scope, mode, updated_by, updated_at
            FROM memory_settings
            ORDER BY guild_id, channel_id, persona, scope
            """
        ).fetchall()
    assert rows == [
        (0, 0, "pet", "pet", "pet", None, 200),
        (10, 20, "derf", "text", "channel", 31, 300),
        (10, 20, "derf", "voice", "room", 32, 250),
    ]
    assert set(history.MEMORY_MODES) == {"none", "user", "channel", "room", "pet"}
    with pytest.raises(ValueError):
        history.set_memory_mode(10, 20, "derf", "invalid", db_path=db_path)
    with pytest.raises(ValueError):
        history.set_memory_mode(10, 20, "derf", "user", scope="bogus", db_path=db_path)


def test_clear_conversation_and_pet_history(tmp_path, caplog):
    db_path = str(tmp_path / "chat.db")
    history.record_exchange("conv-a", "derf", "u1", "a1", db_path=db_path, now=100)
    history.record_exchange("conv-b", "derf", "u2", "a2", db_path=db_path, now=100)
    history.record_exchange(
        "pet-g", "derf", "pet q", "pet a", source="godot", db_path=db_path, now=100
    )
    history.record_exchange(
        "pet-a", "derf", "phone q", "phone a", source="android", db_path=db_path, now=100
    )
    history.record_exchange(
        "pet-nic", "nic", "nic q", "nic a", source="godot", db_path=db_path, now=100
    )
    history.record_exchange(
        "text-extra", "derf", "text q", "text a", source="text", db_path=db_path, now=100
    )

    caplog.set_level("INFO")
    assert history.clear_conversation("conv-a", db_path=db_path) == 2
    assert history.clear_conversation("conv-a", db_path=db_path) == 0
    assert history.load_history(
        "conv-a", db_path=db_path, now=200, max_age_days=0
    ) == []
    assert len(
        history.load_history("conv-b", db_path=db_path, now=200, max_age_days=0)
    ) == 2
    assert "conv-a" not in caplog.text
    assert "chat_history.cleared deleted=2" in caplog.text

    caplog.clear()
    assert history.clear_pet_history("derf", db_path=db_path) == 4
    assert history.clear_pet_history("derf", db_path=db_path) == 0
    assert len(
        history.load_history("pet-nic", db_path=db_path, now=200, max_age_days=0)
    ) == 2
    assert len(
        history.load_history("text-extra", db_path=db_path, now=200, max_age_days=0)
    ) == 2
    assert "pet-g" not in caplog.text
    assert "pet a" not in caplog.text
    assert "chat_history.pet_cleared deleted=4" in caplog.text


def test_has_history_honors_age_ttl_exclude_and_lone_rows(tmp_path):
    db_path = str(tmp_path / "chat.db")
    base = 2_000_000
    history.record_exchange(
        "c", "derf", "old q", "old a", turn_id="t1", db_path=db_path, now=base
    )
    history.record_exchange(
        "c",
        "derf",
        "new q",
        "new a",
        turn_id="t2",
        db_path=db_path,
        now=base + 100,
    )
    assert history.has_history("missing", db_path=db_path, now=base + 200) is False
    assert (
        history.has_history("c", db_path=db_path, now=base + 200, max_age_days=0)
        is True
    )
    assert (
        history.has_history(
            "c",
            exclude_turn_id="t2",
            db_path=db_path,
            now=base + 200,
            max_age_days=0,
        )
        is True
    )
    assert (
        history.has_history(
            "c",
            exclude_turn_id="t1",
            db_path=db_path,
            now=base + 200,
            max_age_days=0,
        )
        is True
    )
    # Age cutoff: both stored rows are now older than 14 days.
    assert (
        history.has_history(
            "c",
            db_path=db_path,
            now=base + 15 * 86400,
            max_age_days=14,
            session_ttl_hours=0,
        )
        is False
    )
    assert (
        history.has_history(
            "c",
            db_path=db_path,
            now=base + 15 * 86400,
            max_age_days=0,
            session_ttl_hours=0,
        )
        is True
    )
    # Idle session TTL uses the newest stored row.
    at_ttl = base + 100 + 24 * 3600
    assert (
        history.has_history(
            "c", db_path=db_path, now=at_ttl, max_age_days=0, session_ttl_hours=24
        )
        is True
    )
    assert (
        history.has_history(
            "c",
            db_path=db_path,
            now=at_ttl + 1,
            max_age_days=0,
            session_ttl_hours=24,
        )
        is False
    )
    # A lone assistant row is not replayable history (load_history trims it).
    history.record_exchange(
        "lone", "derf", "q", "a", db_path=db_path, now=base, session_ttl_hours=0
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO chat_messages (
                conversation_id, persona, role, content, created_at, source
            )
            VALUES ('solo', 'derf', 'assistant', 'only answer', ?, 'text')
            """,
            (base,),
        )
    assert (
        history.has_history(
            "solo", db_path=db_path, now=base + 1, max_age_days=0, session_ttl_hours=0
        )
        is False
    )
    assert history.load_history(
        "solo", db_path=db_path, now=base + 1, max_age_days=0, session_ttl_hours=0
    ) == []


def test_recorded_response_lookup_respects_ttl(tmp_path):
    db_path = str(tmp_path / "chat.db")
    history.record_exchange(
        "c", "derf", "question", "stored answer", turn_id="t1", db_path=db_path, now=100
    )
    assert (
        history.get_recorded_response(
            "c", "t1", persona="derf", db_path=db_path, now=999, session_ttl_hours=0.25
        )
        == "stored answer"
    )
    assert history.get_recorded_response(
        "c", "t1", persona="derf", db_path=db_path, now=1001, session_ttl_hours=0.2
    ) is None
    assert (
        history.get_recorded_response(
            "c", "t1", persona="derf", db_path=db_path, now=1001, session_ttl_hours=0
        )
        == "stored answer"
    )


def test_session_ttl_expires_in_load_and_record(tmp_path, monkeypatch):
    db_path = str(tmp_path / "chat.db")
    base = 3_000_000
    monkeypatch.setattr(config, "CHAT_HISTORY_SESSION_TTL_HOURS", 24.0)
    history.record_exchange("c", "derf", "u1", "a1", db_path=db_path, now=base)
    history.record_exchange(
        "c", "derf", "u2", "a2", db_path=db_path, now=base + 100
    )
    fresh = history.load_history(
        "c",
        db_path=db_path,
        max_age_days=0,
        now=base + 100 + 24 * 3600,
    )
    assert [m.content for m in fresh] == ["u1", "a1", "u2", "a2"]

    expired = history.load_history(
        "c",
        db_path=db_path,
        max_age_days=0,
        now=base + 100 + 24 * 3600 + 1,
    )
    assert expired == []
    assert len(
        history.load_history(
            "c",
            db_path=db_path,
            max_age_days=0,
            now=base + 100 + 24 * 3600 + 1,
            session_ttl_hours=0,
        )
    ) == 4

    # A fresh exchange after the idle window clears the expired rows first.
    history.record_exchange(
        "keep", "derf", "ku", "ka", db_path=db_path, now=base
    )
    history.record_exchange(
        "c",
        "derf",
        "u3",
        "a3",
        db_path=db_path,
        now=base + 100 + 24 * 3600 + 1,
    )
    c_rows = [row for row in _rows(db_path) if row[0] == "c"]
    assert [row[7] for row in c_rows] == ["u3", "a3"]
    assert len([row for row in _rows(db_path) if row[0] == "keep"]) == 2


def test_existing_database_migrates_memory_settings(tmp_path):
    db_path = str(tmp_path / "old.db")
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE chat_messages (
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
            """
        )
        conn.execute(
            """
            INSERT INTO chat_messages (
                conversation_id, persona, role, content, created_at
            )
            VALUES ('old-conv', 'derf', 'user', 'kept row', 42)
            """
        )
    assert history.get_memory_mode(1, 2, "derf", db_path=db_path) == "none"
    assert (
        history.set_memory_mode(1, 2, "derf", "channel", db_path=db_path) == "channel"
    )
    assert history.get_memory_mode(1, 2, "derf", db_path=db_path) == "channel"
    with sqlite3.connect(db_path) as conn:
        names = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        kept = conn.execute(
            "SELECT content FROM chat_messages WHERE conversation_id = 'old-conv'"
        ).fetchall()
    assert {"chat_messages", "memory_settings"} <= names
    assert kept == [("kept row",)]
