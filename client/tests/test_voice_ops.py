"""Tests for voice_ops persistence, settings, metrics, transcripts and hooks."""

import asyncio
import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from bot import db, voice_ops
from bot.migrations import apply_migrations, migration_status
from bot.voice_jobs import SpeechRequest, VoiceRoom


ROOM = VoiceRoom(1, 10)


@pytest.fixture
def voice_env(tmp_path, monkeypatch):
    ops_db = tmp_path / "voice_ops.db"
    transcripts_db = tmp_path / "voice_responses.db"
    monkeypatch.setenv("VOICE_OPS_DB", str(ops_db))
    monkeypatch.setenv("VOICE_RESPONSES_DB", str(transcripts_db))
    monkeypatch.setenv("DORF_MIGRATION_BACKUP_DIR", str(tmp_path / "backups"))
    monkeypatch.setattr(voice_ops, "VOICE_OPS_DB", ops_db)
    for key in (
        "VOICE_RELAY_ENABLED",
        "VOICE_MUTED",
        "VOICE_SESSION_TTL_S",
        "VOICE_SPEECH_MAX_AGE_S",
        "VOICE_BARGE_IN_MODE",
        "VOICE_WAKE_ALIASES_DERF",
        "VOICE_WAKE_ALIASES_NIC",
    ):
        monkeypatch.delenv(key, raising=False)
    voice_ops.init_voice_ops_db(str(ops_db))
    return SimpleNamespace(ops_db=ops_db, transcripts_db=transcripts_db)


def test_migrations_and_startup_spec(voice_env):
    status = migration_status(
        voice_env.ops_db,
        voice_ops.VOICE_OPS_MIGRATIONS,
        db_name="voice_ops.db",
    )
    assert status.up_to_date
    assert status.applied_count == len(voice_ops.VOICE_OPS_MIGRATIONS)
    specs = {spec.name: spec for spec in db.startup_database_specs()}
    assert specs["voice_ops.db"].migrations == voice_ops.VOICE_OPS_MIGRATIONS
    assert str(specs["voice_ops.db"].path) == str(voice_env.ops_db)
    assert any(str(path).endswith("voice_ops.db") for path in db.SQLITE_FILES)


def test_legacy_user_controls_table_is_upgraded_with_backup(tmp_path, monkeypatch):
    path = tmp_path / "legacy-voice.db"
    backup_dir = tmp_path / "backups"
    monkeypatch.setenv("DORF_MIGRATION_BACKUP_DIR", str(backup_dir))
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "CREATE TABLE voice_user_controls ("
            "user_id INTEGER PRIMARY KEY, opted_out INTEGER NOT NULL DEFAULT 0)"
        )
        conn.execute(
            "INSERT INTO voice_user_controls(user_id, opted_out) VALUES (42, 1)"
        )
    with closing(db.open_db(str(path))) as conn:
        result = apply_migrations(
            conn,
            voice_ops.VOICE_OPS_MIGRATIONS,
            "voice_ops.db",
            path=path,
        )
    assert result.applied_count == len(voice_ops.VOICE_OPS_MIGRATIONS)
    assert result.backup_path is not None
    with closing(sqlite3.connect(path)) as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        columns = {row[1] for row in conn.execute("PRAGMA table_info(voice_user_controls)")}
        row = conn.execute(
            "SELECT user_id, opted_out FROM voice_user_controls WHERE user_id = 42"
        ).fetchone()
    assert {"voice_user_controls", "voice_settings", "voice_metrics"} <= tables
    assert {"muted", "updated_by", "updated_at"} <= columns
    assert row == (42, 1)
    assert voice_ops.get_user_control(42, db_path=path).opted_out is True
    assert voice_ops.init_voice_ops_db(str(path)) is None
    assert len(list(backup_dir.glob("*.bak"))) == 1


def test_user_controls_optout_and_muted_flags(voice_env):
    assert voice_ops.get_user_control(42) is None
    assert voice_ops.is_user_opted_out(42) is False

    control = voice_ops.set_user_optout(42, True, updated_by=7)
    assert control.opted_out is True
    assert control.updated_by == 7
    assert voice_ops.is_user_opted_out(42) is True
    assert voice_ops.is_user_relay_suppressed(42) is True

    voice_ops.set_user_muted(43, True, updated_by=7)
    assert voice_ops.is_user_opted_out(43) is False
    assert voice_ops.is_user_relay_suppressed(43) is True

    voice_ops.set_user_control(42, opted_out=False, muted=False, updated_by=9)
    assert voice_ops.is_user_opted_out(42) is False
    assert voice_ops.is_user_relay_suppressed(42) is False

    with pytest.raises(ValueError):
        voice_ops.set_user_control(None, opted_out=True)
    with pytest.raises(ValueError):
        voice_ops.set_user_control(42)
    assert voice_ops.is_user_opted_out("not-an-id") is False


def test_settings_env_fallback_validation_and_overrides(voice_env, monkeypatch):
    monkeypatch.setenv("VOICE_RELAY_ENABLED", "off")
    monkeypatch.setenv("VOICE_SESSION_TTL_S", "45")
    monkeypatch.setenv("VOICE_SPEECH_MAX_AGE_S", "120")
    monkeypatch.setenv("VOICE_BARGE_IN_MODE", "barge_in")
    monkeypatch.setenv("VOICE_WAKE_ALIASES_DERF", "captain, Skipper")
    monkeypatch.setenv("VOICE_WAKE_ALIASES_NIC", "nurse")

    assert voice_ops.get_relay_enabled() is False
    assert voice_ops.get_muted() is False
    assert voice_ops.get_session_ttl_s() == 45
    assert voice_ops.get_speech_max_age_us() == 120_000_000
    assert voice_ops.get_barge_in_mode() == "barge_in"
    assert voice_ops.get_barge_in_enabled() is True
    assert voice_ops.get_wake_aliases("derf") == ("captain", "Skipper")
    assert "captain" in voice_ops.effective_wake_names("derf")
    assert "nurse" in voice_ops.effective_wake_names("nic")
    assert voice_ops.get_wake_aliases("other") == ()
    assert voice_ops.get_setting_with_source("session_ttl_s") == ("45", "env")

    described = {item["key"]: item for item in voice_ops.describe_settings()}
    assert described["relay_enabled"]["source"] == "env"
    assert described["muted"]["source"] == "default"

    validated = voice_ops.set_setting("relay_enabled", "on", updated_by=5)
    assert validated == "true"
    assert voice_ops.get_relay_enabled() is True
    assert voice_ops.get_setting_with_source("relay_enabled") == ("true", "override")
    assert voice_ops.set_setting("session_ttl_s", "90") == "90"
    assert voice_ops.get_session_ttl_s() == 90
    assert voice_ops.get_setting_with_source("session_ttl_s")[1] == "override"
    assert voice_ops.set_setting("derf_wake_aliases", "boss, chief") == "boss,chief"
    assert voice_ops.get_wake_aliases("derf") == ("boss", "chief")
    assert voice_ops.set_setting("barge_in_mode", "stop_phrase_only") == "stop_phrase_only"
    assert voice_ops.get_barge_in_mode() == "stop_phrase_only"
    assert voice_ops.get_barge_in_enabled() is False

    assert voice_ops.reset_setting("relay_enabled") == "false"
    assert voice_ops.get_relay_enabled() is False
    assert voice_ops.get_setting_with_source("relay_enabled")[1] == "env"

    for key, value in (
        ("unknown", "1"),
        ("relay_enabled", "maybe"),
        ("session_ttl_s", "0"),
        ("session_ttl_s", "3601"),
        ("session_ttl_s", "abc"),
        ("speech_max_age_s", "86401"),
        ("barge_in_mode", "maybe"),
        ("derf_wake_aliases", "bad name"),
        ("nic_wake_aliases", ",".join(f"a{i}" for i in range(9))),
    ):
        with pytest.raises(ValueError):
            voice_ops.set_setting(key, value)
    with pytest.raises(ValueError):
        voice_ops.get_setting("unknown")
    with pytest.raises(ValueError):
        voice_ops.reset_setting("unknown")

    # Caller defaults are preserved when no DB override exists (worker tests
    # mutate instance defaults directly), but runtime overrides still win.
    assert voice_ops.get_session_ttl_s(default=123) == 90
    assert voice_ops.get_speech_max_age_us(default=42) == 42
    voice_ops.set_setting("speech_max_age_s", "5")
    assert voice_ops.get_speech_max_age_us(default=42) == 5_000_000


def test_metrics_increment_tolerates_invalid_and_db_errors(voice_env, monkeypatch, tmp_path):
    assert voice_ops.get_metrics() == {}
    assert voice_ops.increment_metric("playback_started") is True
    assert voice_ops.increment_metric("playback_started") is True
    assert voice_ops.increment_metric("voice_stops", 2) is True
    assert voice_ops.get_metrics() == {"playback_started": 2, "voice_stops": 2}
    assert voice_ops.increment_metric("bad name") is False
    assert voice_ops.increment_metric("bad", 0) is False
    assert voice_ops.increment_metric("bad", 1001) is False

    blocker = tmp_path / "not-a-directory"
    blocker.write_text("file")
    monkeypatch.setenv("VOICE_OPS_DB", str(blocker / "voice_ops.db"))
    assert voice_ops.increment_metric("playback_failed") is False
    assert voice_ops.get_metrics() == {}
    assert voice_ops.get_relay_enabled() is True
    assert voice_ops.is_user_opted_out(1) is False
    assert voice_ops.get_transcripts_page().total == 0


def _seed_transcripts(path):
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            """
            CREATE TABLE voice_responses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT,
                message TEXT,
                datetime TEXT,
                trace_id TEXT
            )
            """
        )
        rows = []
        for index in range(1, 14):
            user = "42" if index % 2 else "43"
            message = f"utterance {index} @everyone " + ("word " * 30)
            rows.append((user, message, f"2026-01-01 00:00:{index:02d}", f"trace-{index}"))
        conn.executemany(
            "INSERT INTO voice_responses(user_id, message, datetime, trace_id) "
            "VALUES (?, ?, ?, ?)",
            rows,
        )


def test_transcripts_pagination_filter_and_bounds(voice_env):
    _seed_transcripts(voice_env.transcripts_db)

    first = voice_ops.get_transcripts_page(1)
    assert first.total == 13
    assert first.total_pages == 2
    assert first.page_size == 10
    assert len(first.entries) == 10
    assert [entry.id for entry in first.entries] == list(range(13, 3, -1))
    assert first.entries[0].trace_id == "trace-13"
    second = voice_ops.get_transcripts_page(2)
    assert [entry.id for entry in second.entries] == [3, 2, 1]
    assert voice_ops.get_transcripts_page(1, page_size=100).page_size == (
        voice_ops.MAX_TRANSCRIPT_PAGE_SIZE
    )

    mine = voice_ops.get_transcripts_page(1, user_id=42)
    assert mine.total == 7
    assert all(entry.user_id == "42" for entry in mine.entries)

    with pytest.raises(ValueError):
        voice_ops.get_transcripts_page(0)
    with pytest.raises(ValueError):
        voice_ops.get_transcripts_page("1")
    missing = voice_ops.get_transcripts_page(db_path=voice_env.ops_db.parent / "missing.db")
    assert missing.total == 0 and missing.entries == ()


def test_transcript_display_is_mention_safe_and_bounded():
    entry = voice_ops.TranscriptEntry(
        id=1,
        user_id="42",
        message="hi @everyone " + "x" * 500,
        datetime="2026-01-01 00:00:00",
        trace_id="t",
    )
    line = voice_ops.format_transcript_entry(entry)
    assert "@everyone" not in line
    preview = line.rsplit("| ", 1)[-1]
    assert len(preview) <= voice_ops.TRANSCRIPT_PREVIEW_LENGTH


def test_whisper_worker_discards_opted_out_audio_before_transcription(
    voice_env, monkeypatch, tmp_path
):
    monkeypatch.chdir(tmp_path)
    import whisper_worker as worker

    voice_ops.set_user_optout(7, True, updated_by=1)
    audio_path = tmp_path / "chunk.wav"
    audio_path.write_bytes(b"stub")
    path_info = {
        "user_id": 7,
        "audio_path": str(audio_path),
        "guild_id": 1,
        "channel_id": 10,
        "trace_id": "trace-optout",
        "captured_at_us": 1_000,
    }
    raw = json.dumps(path_info)
    worker_instance = worker.WhisperWorker()

    class OptOutRedis:
        def __init__(self):
            self.values = {worker._WORKER_LOCK_KEY: worker_instance._lock_token}
            self.queues = {worker.WHISPER_INFLIGHT_QUEUE: [raw]}

        def mget(self, keys):
            return [self.values.get(key) for key in keys]

        def eval(self, script, key_count, *parts):
            keys, args = parts[:key_count], parts[key_count:]
            if script == worker._ACK_JOB_LUA:
                if self.values.get(keys[1]) != args[1]:
                    return -1
                queue = self.queues[keys[0]]
                if args[0] in queue:
                    queue.remove(args[0])
                    return 1
                return 0
            raise AssertionError("Unexpected script")

    redis = OptOutRedis()
    monkeypatch.setattr(worker, "redis_client", redis)
    monkeypatch.setattr(worker, "VOICE_ROOM", VoiceRoom(1, 10))
    whisper = SimpleNamespace(get_text=AsyncMock(return_value="Derf, hello"))
    monkeypatch.setattr(worker, "db", Mock())

    asyncio.run(worker_instance._process_job(whisper, raw, path_info))

    whisper.get_text.assert_not_awaited()
    worker.db.insert_entry.assert_not_called()
    assert redis.queues[worker.WHISPER_INFLIGHT_QUEUE] == []
    assert not audio_path.exists()
    assert voice_ops.get_metrics()["transcription_optout"] == 1


def test_wake_aliases_route_in_whisper(voice_env, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    import whisper_worker as worker

    voice_ops.set_setting("derf_wake_aliases", "captain")
    voice_ops.set_setting("nic_wake_aliases", "nurse")
    assert worker._addressed_persona("Hey captain, hello") == "derf"
    assert worker._addressed_persona("Nurse, please answer") == "nic"
    voice_ops.reset_setting("derf_wake_aliases")
    voice_ops.reset_setting("nic_wake_aliases")


def test_voice_queue_processor_metrics_optout_and_expiry(voice_env, monkeypatch):
    from bot import voice_jobs
    from bot.workers import voice_queue_processor as processor

    queue = SimpleNamespace(
        name="voice",
        redis=SimpleNamespace(get=AsyncMock(return_value=None), set=AsyncMock()),
        settle=AsyncMock(),
    )
    send = AsyncMock()
    bot = SimpleNamespace(
        persona="derf",
        statemanager=None,
        llm=SimpleNamespace(get_response=AsyncMock(return_value="reply")),
        voice_session=SimpleNamespace(room=ROOM, has_listeners=lambda _: True),
        get_channel=lambda _: SimpleNamespace(
            guild=SimpleNamespace(id=1), send=send
        ),
    )
    pipeline = AsyncMock()
    monkeypatch.setattr(processor, "run_unified_response_pipeline", pipeline)
    monkeypatch.setattr(processor, "ECHO_PROMPT_TO_CHAT", False)
    monkeypatch.setattr(voice_jobs, "voice_time_us", lambda: 1_000_000)

    def raw_for(user_id=None, started=900_000):
        data = {
            "unique_id": "id",
            "message": "prompt",
            "trace_id": "trace",
            "guild_id": 1,
            "channel_id": 10,
            "started_at_us": started,
        }
        if user_id is not None:
            data["user_id"] = user_id
        return json.dumps(data)

    asyncio.run(processor._process_response(queue, raw_for(), bot, "summary"))
    assert queue.settle.await_args.args == (raw_for(),)
    assert pipeline.await_count == 1
    assert voice_ops.get_metrics()["responses_dispatched"] == 1

    voice_ops.set_user_optout(7, True)
    queue.settle.reset_mock()
    pipeline.reset_mock()
    asyncio.run(processor._process_response(queue, raw_for(7), bot, "summary"))
    pipeline.assert_not_awaited()
    assert queue.settle.await_args.args == (raw_for(7),)
    assert voice_ops.get_metrics()["responses_optout"] == 1

    voice_ops.set_setting("speech_max_age_s", "1")
    monkeypatch.setattr(voice_jobs, "voice_time_us", lambda: 3_000_000)
    queue.settle.reset_mock()
    pipeline.reset_mock()
    asyncio.run(processor._process_response(queue, raw_for(), bot, "summary"))
    pipeline.assert_awaited_once()
    assert pipeline.await_args.kwargs["ctx"].speech is None
    assert voice_ops.get_metrics()["responses_expired"] == 1


def test_voice_control_stop_and_playback_metrics(voice_env, monkeypatch, tmp_path):
    from bot.voice_jobs import PlaybackJob
    from bot.workers import playback_worker
    from bot.workers import voice_control_worker as control

    record = AsyncMock()
    monkeypatch.setattr(control, "record_stop", record)
    bot = SimpleNamespace(
        persona="derf",
        voice_session=SimpleNamespace(room=ROOM, stop_speech=Mock()),
    )
    data = {
        "action": "stop",
        "target": "derf",
        "guild_id": 1,
        "channel_id": 10,
        "stopped_at_us": 100,
    }

    async def control_scenario():
        assert await control._handle_stop(bot, data) is None

    asyncio.run(control_scenario())
    assert voice_ops.get_metrics()["voice_stops"] == 1

    opus_path = tmp_path / "speech.opus"
    opus_path.write_bytes(b"opus")
    speech = SpeechRequest(ROOM, "derf", "trace", 100, 10_000_000)
    job = PlaybackJob("job", str(opus_path), speech)
    raw = job.encode()
    queue = SimpleNamespace(
        name="playback",
        settle=AsyncMock(),
        dead_letter=AsyncMock(),
    )
    playback_bot = SimpleNamespace(
        persona="derf",
        voice_session=SimpleNamespace(room=ROOM),
    )
    monkeypatch.setattr(playback_worker, "_play_item", AsyncMock(return_value=False))
    asyncio.run(playback_worker._process_playback_job(queue, raw, False, playback_bot))
    assert voice_ops.get_metrics()["playback_skipped"] == 1
    assert not opus_path.exists()

    missing = PlaybackJob("missing", str(tmp_path / "missing.opus"), speech)
    asyncio.run(
        playback_worker._process_playback_job(
            queue, missing.encode(), False, playback_bot
        )
    )
    assert voice_ops.get_metrics()["playback_failed"] == 1
    assert queue.dead_letter.await_args.args[1] == "missing_audio"


@pytest.mark.parametrize(
    "case, expected",
    [
        ("default", "Answer"),
        ("optout", None),
        ("relay_off", None),
        ("muted", None),
    ],
)
def test_processing_text_relay_respects_toggles_and_user_optout(
    voice_env, monkeypatch, case, expected
):
    from bot import processing

    if case == "optout":
        voice_ops.set_user_optout(5, True, updated_by=5)
    elif case == "relay_off":
        voice_ops.set_setting("relay_enabled", "off")
    elif case == "muted":
        voice_ops.set_setting("muted", "on")

    deliver = AsyncMock()
    monkeypatch.setattr(
        processing, "poll_redis_for_key_with_timeout", AsyncMock(return_value="Answer")
    )
    monkeypatch.setattr(processing, "redis_client", Mock(get=Mock(return_value=None)))
    monkeypatch.setattr(processing, "deliver_existing_response", deliver)
    monkeypatch.setattr(processing, "CHAT_CHANNEL_ID", 99)
    session = SimpleNamespace(
        room=VoiceRoom(1, 10),
        can_relay_text=lambda *_: True,
    )
    context = SimpleNamespace(
        guild=SimpleNamespace(id=1),
        channel=Mock(spec=discord.TextChannel, id=99),
        author=SimpleNamespace(id=5),
        bot=SimpleNamespace(persona="derf", voice_session=session),
        send=AsyncMock(),
    )

    asyncio.run(processing.process_derf_response(context, "id", 100))

    request = deliver.await_args.kwargs["ctx"]
    if expected is None:
        assert request.speech is None
    else:
        assert request.speech == SpeechRequest(
            VoiceRoom(1, 10), "derf", "id", 100, text_channel_id=99
        )
