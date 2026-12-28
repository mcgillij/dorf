"""Tests for true barge-in mode, stop ordering and echo-safe fallback."""

import asyncio
import json
import sqlite3
from collections import defaultdict
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot import config, voice_admin_cog, voice_ops
from bot.db import SQLiteDB
from bot.voice_jobs import SpeechRequest, VoiceRoom


ROOM = VoiceRoom(1, 10)


class BargeRedis:
    """Small Redis subset covering whisper dispatch, stops and session state."""

    def __init__(self, module):
        self.module = module
        self.values = {}
        self.queues = defaultdict(list)
        self.now_us = 10_000
        self.fail_dispatch_before = False
        self.fail_dispatch_after = False
        self.fail_prepare_once = False
        self.fail_stop_once = False

    def get(self, key):
        return self.values.get(key)

    def mget(self, keys):
        return [self.get(key) for key in keys]

    def set(self, key, value, ex=None, nx=False):
        if nx and key in self.values:
            return None
        self.values[key] = value
        return True

    def llen(self, key):
        return len(self.queues[key])

    def lrange(self, key, start, end):
        return self.queues[key][start : end + 1 if end != -1 else None]

    def lpush(self, key, *values):
        if self.fail_stop_once and key in (
            self.module.VOICE_CONTROL_DERF_QUEUE,
            self.module.VOICE_CONTROL_NIC_QUEUE,
        ):
            self.fail_stop_once = False
            raise ConnectionError("stop publish failed")
        for value in values:
            self.queues[key].insert(0, value)
        return len(self.queues[key])

    def eval(self, script, key_count, *parts):
        keys = parts[:key_count]
        args = parts[key_count:]
        module = self.module
        if script == module._PREPARE_DISPATCH_LUA:
            if self.fail_prepare_once:
                self.fail_prepare_once = False
                raise ConnectionError("prepare failed")
            if self.values.get(keys[1]) != args[2]:
                return None
            pending = self.values.get(keys[0])
            if pending is not None:
                return pending
            self.values[keys[0]] = args[0]
            return args[0]
        if script == module._ACK_JOB_LUA:
            if self.values.get(keys[1]) != args[1]:
                return -1
            inflight = self.queues[keys[0]]
            if args[0] in inflight:
                inflight.remove(args[0])
                return 1
            return 0
        if script == module._DISPATCH_LUA:
            if self.values.get(keys[6]) != args[5]:
                return -1
            if self.fail_dispatch_before:
                raise ConnectionError("dispatch failed before write")
            inflight = self.queues[keys[0]]
            raw = args[0]
            done = keys[2]
            if raw not in inflight:
                return 2 if done in self.values else 0
            if done not in self.values:
                self.queues[keys[1]].insert(0, args[1])
                self.values[done] = "1"
                captured = args[6]
                timestamp_key = keys[5]
                if captured > self.values.get(timestamp_key, 0) and (
                    captured + args[3] * 1_000_000 > self.now_us
                ):
                    self.values[keys[4]] = args[2]
                    self.values[timestamp_key] = captured
                self.values.pop(keys[3], None)
            inflight.remove(raw)
            if self.fail_dispatch_after:
                raise ConnectionError("dispatch reply lost")
            return 1
        raise AssertionError(f"Unexpected script: {script[:40]}")


def transcripts(path):
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(
            "SELECT user_id, message, trace_id FROM voice_responses ORDER BY id"
        ).fetchall()


@pytest.fixture
def barge_env(monkeypatch, tmp_path):
    ops_db = tmp_path / "voice_ops.db"
    monkeypatch.setenv("VOICE_OPS_DB", str(ops_db))
    monkeypatch.setenv("VOICE_RESPONSES_DB", str(tmp_path / "voice_responses.db"))
    monkeypatch.setenv("DORF_MIGRATION_BACKUP_DIR", str(tmp_path / "backups"))
    monkeypatch.setattr(voice_ops, "VOICE_OPS_DB", ops_db)
    monkeypatch.delenv("VOICE_BARGE_IN_MODE", raising=False)
    voice_ops.init_voice_ops_db(str(ops_db))

    monkeypatch.chdir(tmp_path)
    import whisper_worker as worker

    db_path = tmp_path / "test.db"
    db = SQLiteDB(db_path)
    db.create_table()
    audio_path = tmp_path / "chunk.wav"
    redis = BargeRedis(worker)
    monkeypatch.setattr(worker, "redis_client", redis)
    monkeypatch.setattr(worker, "db", db)
    monkeypatch.setattr(worker, "VOICE_ROOM", VoiceRoom(1, 10))
    monkeypatch.setattr(worker, "_wav_info", lambda _: {})
    whisper = SimpleNamespace(get_text=AsyncMock(return_value="tell me more"))
    return SimpleNamespace(
        ops_db=ops_db,
        tmp=tmp_path,
        module=worker,
        redis=redis,
        db_path=db_path,
        audio_path=audio_path,
        whisper=whisper,
    )


def _worker(env):
    worker = env.module.WhisperWorker()
    env.redis.values[env.module._WORKER_LOCK_KEY] = worker._lock_token
    return worker


def _deliver(
    env,
    *,
    text,
    trace="trace-barge",
    captured_at_us=1_000,
    playing_persona=None,
    user_id=7,
    worker=None,
    extra=None,
):
    env.audio_path.write_bytes(b"stub audio")
    data = {
        "user_id": user_id,
        "audio_path": str(env.audio_path),
        "guild_id": 1,
        "channel_id": 10,
        "trace_id": trace,
        "captured_at_us": captured_at_us,
    }
    if playing_persona is not None:
        data["playing_persona"] = playing_persona
    if extra:
        data.update(extra)
    raw = json.dumps(data)
    env.redis.queues[env.module.WHISPER_INFLIGHT_QUEUE].append(raw)
    env.whisper.get_text = AsyncMock(return_value=text)
    worker = worker or _worker(env)
    asyncio.run(worker._process_job(env.whisper, raw, data))
    return data


def _payloads(redis, queue):
    return [json.loads(raw) for raw in redis.queues[queue]]


# ---------------------------------------------------------------------------
# Settings, admin output and validation
# ---------------------------------------------------------------------------


def test_barge_in_mode_default_env_override_validation_and_reset(
    barge_env, monkeypatch, caplog
):
    assert voice_ops.get_barge_in_mode() == "stop_phrase_only"
    assert voice_ops.get_barge_in_enabled() is False
    assert voice_ops.get_setting_with_source("barge_in_mode") == (
        "stop_phrase_only",
        "default",
    )
    described = {
        item["key"]: item for item in voice_ops.describe_settings()
    }["barge_in_mode"]
    assert described["default"] == "stop_phrase_only"
    assert described["choices"] == ["stop_phrase_only", "barge_in"]

    monkeypatch.setenv("VOICE_BARGE_IN_MODE", "barge_in")
    assert voice_ops.get_barge_in_mode() == "barge_in"
    assert voice_ops.get_barge_in_enabled() is True
    assert voice_ops.get_setting_with_source("barge_in_mode") == ("barge_in", "env")

    monkeypatch.setenv("VOICE_BARGE_IN_MODE", "not-a-mode")
    with caplog.at_level("WARNING"):
        assert voice_ops.get_barge_in_mode() == "stop_phrase_only"
    assert "voice_ops.invalid_env_default" in caplog.text

    monkeypatch.delenv("VOICE_BARGE_IN_MODE")
    assert voice_ops.set_setting("barge_in_mode", "barge-in", updated_by=5) == "barge_in"
    assert voice_ops.get_setting_with_source("barge_in_mode") == ("barge_in", "override")
    assert voice_ops.get_barge_in_enabled() is True
    assert voice_ops.set_setting("barge_in_mode", True) == "barge_in"
    assert voice_ops.set_setting("barge_in_mode", False) == "stop_phrase_only"
    for bad in ("maybe", "", 3):
        with pytest.raises(ValueError):
            voice_ops.set_setting("barge_in_mode", bad)
    assert voice_ops.reset_setting("barge_in_mode") == "stop_phrase_only"

    # A broken database falls back to the safe default instead of raising.
    blocker = barge_env.tmp / "not-a-directory"
    blocker.write_text("file")
    monkeypatch.setenv("VOICE_OPS_DB", str(blocker / "voice_ops.db"))
    assert voice_ops.get_barge_in_mode() == "stop_phrase_only"


class CommandRedis:
    def llen(self, name):
        return 0

    def get(self, name):
        return None


def _admin_ctx(*, manage=True):
    return SimpleNamespace(
        guild=SimpleNamespace(id=1, name="Test Guild"),
        channel=SimpleNamespace(id=10),
        author=SimpleNamespace(
            id=42,
            display_name="Tester",
            mention="<@42>",
            bot=False,
            guild_permissions=SimpleNamespace(manage_messages=manage),
        ),
        prefix="!",
        send=AsyncMock(),
    )


def _sent_text(ctx):
    return "\n".join(call.args[0] for call in ctx.send.await_args_list)


def test_voice_admin_config_status_and_permissions_manage_barge_mode(
    barge_env, monkeypatch
):
    monkeypatch.setattr(config, "GUILD_ID", "1")
    monkeypatch.setattr(config, "OWNER_DISCORD_ID", "")
    monkeypatch.setattr(voice_admin_cog, "redis_client", CommandRedis())
    session = SimpleNamespace(
        room=ROOM,
        captures_audio=False,
        _sink=None,
        is_paused=False,
        active_speech=None,
        active_playback_age_s=lambda: None,
    )
    bot = SimpleNamespace(
        name="derfbot",
        persona="derf",
        command_prefix="!",
        voice_session=session,
        get_guild=lambda _guild_id: None,
    )
    cog = voice_admin_cog.VoiceAdminCog(
        bot,
        db_path=barge_env.ops_db,
        transcripts_db_path=barge_env.tmp / "voice_responses.db",
    )
    ctx = _admin_ctx()

    asyncio.run(cog.voice.callback(cog, ctx, args="config get barge_in_mode"))
    assert "`barge_in_mode` = `stop_phrase_only` (default)" in _sent_text(ctx)

    ctx.send.reset_mock()
    asyncio.run(cog.voice.callback(cog, ctx, args="config set barge_in_mode barge_in"))
    assert voice_ops.get_barge_in_mode() == "barge_in"
    assert "runtime override" in _sent_text(ctx)

    ctx.send.reset_mock()
    asyncio.run(cog.voice.callback(cog, ctx, args="status"))
    status_text = _sent_text(ctx)
    assert "barge_in=barge_in (override)" in status_text
    assert "barge_in_mode=barge_in" in status_text

    ctx.send.reset_mock()
    asyncio.run(cog.voice.callback(cog, ctx, args="config set barge_in_mode maybe"))
    assert "must be one of" in _sent_text(ctx)
    assert voice_ops.get_barge_in_mode() == "barge_in"

    ctx.send.reset_mock()
    asyncio.run(cog.voice.callback(cog, ctx, args="config reset barge_in_mode"))
    assert voice_ops.get_barge_in_mode() == "stop_phrase_only"
    assert "Reset `barge_in_mode` to `stop_phrase_only`" in _sent_text(ctx)

    denied = _admin_ctx(manage=False)
    asyncio.run(cog.voice.callback(cog, denied, args="config set barge_in_mode barge_in"))
    assert "Manage Messages" in _sent_text(denied)
    assert voice_ops.get_barge_in_mode() == "stop_phrase_only"


# ---------------------------------------------------------------------------
# Capture during playback
# ---------------------------------------------------------------------------


def test_capture_keeps_speech_during_playback_in_both_modes(
    barge_env, monkeypatch, tmp_path
):
    from bot import audio_capture

    room = SimpleNamespace(id=10, guild=SimpleNamespace(id=1))
    client = Mock(channel=room)
    member = SimpleNamespace(id=42, bot=False, voice=SimpleNamespace(channel=room))
    bot_member = SimpleNamespace(id=43, bot=True, voice=SimpleNamespace(channel=room))
    playing = Mock(return_value="derf")
    redis = Mock()

    async def scenario():
        for mode in ("stop_phrase_only", "barge_in"):
            voice_ops.set_setting("barge_in_mode", mode)
            redis.reset_mock()
            enqueued = asyncio.Event()
            loop = asyncio.get_running_loop()
            redis.lpush.side_effect = lambda *args: loop.call_soon_threadsafe(enqueued.set) or 1
            monkeypatch.setattr(audio_capture, "redis_client", redis)
            monkeypatch.setattr(audio_capture, "save_audio", lambda *args: "chunk.wav")
            sink = audio_capture.RingBufferAudioSink(
                client,
                room,
                buffer_size=64,
                output_dir=str(tmp_path),
                silence_seconds=0,
                audible_persona=playing,
            )
            try:
                sink.write(bot_member, SimpleNamespace(pcm=b"bot audio"))
                sink.write(member, SimpleNamespace(pcm=b"human speech"))
                await asyncio.wait_for(enqueued.wait(), timeout=2)
                assert redis.lpush.call_count == 1
                queue, raw = redis.lpush.call_args.args
                payload = json.loads(raw)
                assert queue == audio_capture.WHISPER_QUEUE
                assert payload["user_id"] == 42
                assert payload["playing_persona"] == "derf"
                assert payload["captured_at_us"] > 0
            finally:
                sink.cleanup()
                await asyncio.gather(sink._flush_task, return_exceptions=True)

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Whisper barge-in flow
# ---------------------------------------------------------------------------


def test_stop_phrase_only_discards_non_stop_speech_during_playback(barge_env):
    module = barge_env.module
    _deliver(
        barge_env,
        text="Derf, tell me a story",
        playing_persona="derf",
        captured_at_us=1_000,
    )
    assert not any(barge_env.redis.queues.values())
    assert not barge_env.audio_path.exists()
    assert transcripts(barge_env.db_path) == []
    assert barge_env.redis.values.get("voice_session:1:10:7") is None
    assert "barge_in_detected" not in voice_ops.get_metrics()
    assert module.VOICE_RESPONSE_QUEUE not in barge_env.redis.queues


def test_barge_in_stops_playback_and_routes_follow_up_to_playing_persona(
    barge_env, caplog
):
    module = barge_env.module
    voice_ops.set_setting("barge_in_mode", "barge_in")
    with caplog.at_level("INFO"):
        _deliver(
            barge_env,
            text="Tell me more",
            trace="barge-1",
            captured_at_us=1_000,
            playing_persona="derf",
        )

    controls = _payloads(barge_env.redis, module.VOICE_CONTROL_DERF_QUEUE)
    assert len(controls) == 1
    stop = controls[0]
    assert stop["action"] == "stop"
    assert stop["target"] == "derf"
    assert stop["stopped_at_us"] == 1_000
    assert stop["guild_id"] == 1 and stop["channel_id"] == 10
    assert stop["trace_id"] == "barge-1"
    assert stop["barge_in"] is True
    assert "message" not in stop

    responses = _payloads(barge_env.redis, module.VOICE_RESPONSE_QUEUE)
    assert len(responses) == 1
    response = responses[0]
    assert response["message"] == "Tell me more"
    assert response["trace_id"] == "barge-1"
    assert response["started_at_us"] == 1_001
    assert response["started_at_us"] > stop["stopped_at_us"]
    assert response["captured_at_us"] == 1_000

    assert barge_env.redis.values["voice_session:1:10:7"] == "derf"
    assert barge_env.redis.values["voice_session:1:10:7:captured_at_us"] == 1_000
    assert transcripts(barge_env.db_path) == [("7", "Tell me more", "barge-1")]
    assert not barge_env.audio_path.exists()
    assert not barge_env.redis.queues[module.WHISPER_INFLIGHT_QUEUE]

    metrics = voice_ops.get_metrics()
    assert metrics["barge_in_detected"] == 1
    assert metrics["barge_in_stopped"] == 1
    assert "voice.barge_in_detected" in caplog.text
    assert "voice.barge_in_stopped" in caplog.text
    for record in caplog.records:
        if "voice.barge_in_" in record.getMessage():
            message = record.getMessage()
            assert "trace" not in message.lower() or "trace_id=barge-1" in message
            assert "Tell me more" not in message


def test_barge_in_addressed_persona_routes_there_and_stops_current_speaker(barge_env):
    module = barge_env.module
    voice_ops.set_setting("barge_in_mode", "barge_in")
    _deliver(
        barge_env,
        text="Derf, what is the plan?",
        trace="barge-addressed",
        captured_at_us=2_000,
        playing_persona="nic",
    )

    controls = _payloads(barge_env.redis, module.VOICE_CONTROL_NIC_QUEUE)
    assert len(controls) == 1
    assert controls[0]["target"] == "nic"
    assert controls[0]["stopped_at_us"] == 2_000
    assert not barge_env.redis.queues[module.VOICE_CONTROL_DERF_QUEUE]

    assert not barge_env.redis.queues[module.VOICE_NIC_RESPONSE_QUEUE]
    responses = _payloads(barge_env.redis, module.VOICE_RESPONSE_QUEUE)
    assert len(responses) == 1
    assert responses[0]["message"] == "Derf, what is the plan?"
    assert responses[0]["started_at_us"] == 2_001
    assert barge_env.redis.values["voice_session:1:10:7"] == "derf"


@pytest.mark.parametrize("mode", ["stop_phrase_only", "barge_in"])
def test_stop_phrase_during_playback_still_works_in_both_modes(barge_env, mode):
    module = barge_env.module
    voice_ops.set_setting("barge_in_mode", mode)
    _deliver(
        barge_env,
        text="Nic stop",
        trace=f"stop-{mode}",
        captured_at_us=3_000,
        playing_persona="nic",
    )

    controls = _payloads(barge_env.redis, module.VOICE_CONTROL_NIC_QUEUE)
    assert len(controls) == 1
    assert controls[0]["action"] == "stop"
    assert controls[0]["target"] == "nic"
    assert controls[0]["stopped_at_us"] == 3_000
    assert "barge_in" not in controls[0]
    assert not barge_env.redis.queues[module.VOICE_NIC_RESPONSE_QUEUE]
    assert not barge_env.redis.queues[module.VOICE_RESPONSE_QUEUE]
    assert transcripts(barge_env.db_path) == []
    metrics = voice_ops.get_metrics()
    assert "barge_in_detected" not in metrics
    assert "barge_in_stopped" not in metrics


def test_empty_speech_and_non_playback_audio_are_not_barge_in(barge_env):
    module = barge_env.module
    voice_ops.set_setting("barge_in_mode", "barge_in")
    _deliver(
        barge_env,
        text="   ",
        trace="empty",
        captured_at_us=1_000,
        playing_persona="derf",
    )
    assert not any(barge_env.redis.queues.values())
    assert not barge_env.audio_path.exists()
    metrics = voice_ops.get_metrics()
    assert metrics["transcriptions_empty"] == 1
    assert "barge_in_detected" not in metrics

    _deliver(
        barge_env,
        text="Derf, hello there",
        trace="normal",
        captured_at_us=2_000,
        playing_persona=None,
    )
    assert not barge_env.redis.queues[module.VOICE_CONTROL_DERF_QUEUE]
    responses = _payloads(barge_env.redis, module.VOICE_RESPONSE_QUEUE)
    assert len(responses) == 1
    assert responses[0]["started_at_us"] == 2_000
    assert "barge_in_detected" not in voice_ops.get_metrics()


def test_barge_in_unrouted_logs_metadata_only_and_discards(
    barge_env, monkeypatch, caplog
):
    module = barge_env.module
    voice_ops.set_setting("barge_in_mode", "barge_in")
    monkeypatch.setattr(module, "_addressed_persona", lambda _text: "unknown")
    with caplog.at_level("INFO"):
        _deliver(
            barge_env,
            text="private words should not be logged",
            trace="barge-unrouted",
            captured_at_us=4_000,
            playing_persona="derf",
        )
    # The interruption still stops the old playback, but no response is routed.
    assert len(barge_env.redis.queues[module.VOICE_CONTROL_DERF_QUEUE]) == 1
    assert not barge_env.redis.queues[module.VOICE_RESPONSE_QUEUE]
    assert not barge_env.audio_path.exists()
    assert "voice.barge_in_unrouted" in caplog.text
    assert "private words" not in caplog.text
    assert voice_ops.get_metrics()["barge_in_unrouted"] == 1


def test_barge_in_updates_follow_up_session_without_reversing_reordered_turns(
    barge_env,
):
    module = barge_env.module
    voice_ops.set_setting("barge_in_mode", "barge_in")
    _deliver(
        barge_env,
        text="Tell me about it",
        trace="barge-session",
        captured_at_us=1_000,
        playing_persona="derf",
    )
    assert barge_env.redis.values["voice_session:1:10:7"] == "derf"
    assert barge_env.redis.values["voice_session:1:10:7:captured_at_us"] == 1_000

    # A normal addressed turn later switches the session and timestamp.
    _deliver(
        barge_env,
        text="Nic, what do you think?",
        trace="nic-turn",
        captured_at_us=2_000,
        playing_persona=None,
    )
    assert barge_env.redis.values["voice_session:1:10:7"] == "nic"
    assert barge_env.redis.values["voice_session:1:10:7:captured_at_us"] == 2_000

    # An older, reordered follow-up cannot inherit the newer session.
    _deliver(
        barge_env,
        text="What happens next?",
        trace="stale-follow-up",
        captured_at_us=1_500,
        playing_persona=None,
    )
    assert transcripts(barge_env.db_path) == [
        ("7", "Tell me about it", "barge-session"),
        ("7", "Nic, what do you think?", "nic-turn"),
    ]

    # A newer follow-up uses the updated session persona.
    _deliver(
        barge_env,
        text="And after that?",
        trace="fresh-follow-up",
        captured_at_us=3_000,
        playing_persona=None,
    )
    responses = _payloads(barge_env.redis, module.VOICE_NIC_RESPONSE_QUEUE)
    assert {payload["trace_id"] for payload in responses} == {
        "nic-turn",
        "fresh-follow-up",
    }
    assert barge_env.redis.values["voice_session:1:10:7:captured_at_us"] == 3_000


def test_multiple_users_barge_in_independently(barge_env):
    module = barge_env.module
    voice_ops.set_setting("barge_in_mode", "barge_in")
    _deliver(
        barge_env,
        text="Wait, tell me more",
        trace="user-7",
        captured_at_us=1_000,
        playing_persona="derf",
        user_id=7,
    )
    _deliver(
        barge_env,
        text="Hold on",
        trace="user-8",
        captured_at_us=2_000,
        playing_persona="nic",
        user_id=8,
    )
    assert barge_env.redis.values["voice_session:1:10:7"] == "derf"
    assert barge_env.redis.values["voice_session:1:10:8"] == "nic"
    assert len(barge_env.redis.queues[module.VOICE_CONTROL_DERF_QUEUE]) == 1
    assert len(barge_env.redis.queues[module.VOICE_CONTROL_NIC_QUEUE]) == 1
    assert {p["trace_id"] for p in _payloads(barge_env.redis, module.VOICE_RESPONSE_QUEUE)} == {
        "user-7"
    }
    assert {p["trace_id"] for p in _payloads(barge_env.redis, module.VOICE_NIC_RESPONSE_QUEUE)} == {
        "user-8"
    }


def test_barge_in_retry_does_not_duplicate_stop_control_or_response(barge_env):
    module = barge_env.module
    voice_ops.set_setting("barge_in_mode", "barge_in")
    worker = _worker(barge_env)
    barge_env.redis.fail_dispatch_before = True
    with pytest.raises(ConnectionError):
        _deliver(
            barge_env,
            text="Tell me more",
            trace="barge-retry",
            captured_at_us=1_000,
            playing_persona="derf",
            worker=worker,
        )
    barge_env.redis.fail_dispatch_before = False
    raw = barge_env.redis.queues[module.WHISPER_INFLIGHT_QUEUE][0]
    data = json.loads(raw)
    asyncio.run(worker._process_job(barge_env.whisper, raw, data))

    assert len(barge_env.redis.queues[module.VOICE_CONTROL_DERF_QUEUE]) == 1
    assert len(barge_env.redis.queues[module.VOICE_RESPONSE_QUEUE]) == 1
    assert transcripts(barge_env.db_path) == [("7", "Tell me more", "barge-retry")]
    assert not barge_env.redis.queues[module.WHISPER_INFLIGHT_QUEUE]


def test_barge_in_crash_after_stop_before_dispatch_reuses_stop_marker(barge_env):
    module = barge_env.module
    voice_ops.set_setting("barge_in_mode", "barge_in")
    worker = _worker(barge_env)
    barge_env.redis.fail_prepare_once = True
    with pytest.raises(ConnectionError):
        _deliver(
            barge_env,
            text="Tell me more",
            trace="barge-marker",
            captured_at_us=1_000,
            playing_persona="derf",
            worker=worker,
        )
    assert len(barge_env.redis.queues[module.VOICE_CONTROL_DERF_QUEUE]) == 1
    assert not barge_env.redis.queues[module.VOICE_RESPONSE_QUEUE]

    raw = barge_env.redis.queues[module.WHISPER_INFLIGHT_QUEUE][0]
    data = json.loads(raw)
    barge_env.audio_path.write_bytes(b"stub audio")
    asyncio.run(worker._process_job(barge_env.whisper, raw, data))

    assert len(barge_env.redis.queues[module.VOICE_CONTROL_DERF_QUEUE]) == 1
    assert len(barge_env.redis.queues[module.VOICE_RESPONSE_QUEUE]) == 1
    responses = _payloads(barge_env.redis, module.VOICE_RESPONSE_QUEUE)
    assert responses[0]["started_at_us"] == 1_001
    assert voice_ops.get_metrics()["barge_in_stopped"] == 1


def test_barge_in_tolerates_metric_config_and_stop_publish_failures(
    barge_env, monkeypatch, caplog
):
    module = barge_env.module
    voice_ops.set_setting("barge_in_mode", "barge_in")

    # Metrics failing on barge-in counters must not abort the turn.
    original_increment = voice_ops.increment_metric

    def flaky_metric(name, *args, **kwargs):
        if str(name).startswith("barge_in"):
            raise RuntimeError("metrics db unavailable")
        return original_increment(name, *args, **kwargs)

    monkeypatch.setattr(voice_ops, "increment_metric", flaky_metric)
    barge_env.redis.fail_stop_once = True
    with caplog.at_level("WARNING"):
        _deliver(
            barge_env,
            text="Tell me more",
            trace="barge-errors",
            captured_at_us=1_000,
            playing_persona="derf",
        )
    assert not barge_env.redis.queues[module.VOICE_CONTROL_DERF_QUEUE]
    assert len(barge_env.redis.queues[module.VOICE_RESPONSE_QUEUE]) == 1
    assert "voice.barge_in_error" in caplog.text
    assert "Tell me more" not in caplog.text
    monkeypatch.setattr(voice_ops, "increment_metric", original_increment)

    # A broken config read falls back to the echo-safe stop-phrase-only mode.
    monkeypatch.setattr(
        voice_ops,
        "get_barge_in_mode",
        Mock(side_effect=RuntimeError("settings db unavailable")),
    )
    barge_env.audio_path.write_bytes(b"stub audio")
    data = {
        "user_id": 7,
        "audio_path": str(barge_env.audio_path),
        "guild_id": 1,
        "channel_id": 10,
        "trace_id": "barge-config-error",
        "captured_at_us": 2_000,
        "playing_persona": "derf",
    }
    raw = json.dumps(data)
    barge_env.redis.queues[module.WHISPER_INFLIGHT_QUEUE].append(raw)
    barge_env.whisper.get_text = AsyncMock(return_value="Tell me more")
    with caplog.at_level("WARNING"):
        asyncio.run(_worker(barge_env)._process_job(barge_env.whisper, raw, data))
    assert {
        payload["trace_id"]
        for payload in _payloads(barge_env.redis, module.VOICE_RESPONSE_QUEUE)
    } == {"barge-errors"}
    assert "voice.barge_in_error" in caplog.text
    assert not barge_env.audio_path.exists()


# ---------------------------------------------------------------------------
# Control worker, cutoffs and playback
# ---------------------------------------------------------------------------


def test_control_worker_stop_tolerates_record_stop_failure(
    barge_env, monkeypatch, caplog
):
    from bot.workers import voice_control_worker as control

    stop_speech = Mock(return_value=True)
    bot = SimpleNamespace(
        persona="derf",
        voice_session=SimpleNamespace(room=ROOM, stop_speech=stop_speech),
    )
    monkeypatch.setattr(
        control, "record_stop", AsyncMock(side_effect=ConnectionError("redis down"))
    )
    data = {
        "action": "stop",
        "target": "derf",
        "guild_id": 1,
        "channel_id": 10,
        "stopped_at_us": 1_000,
        "trace_id": "barge-control",
        "user_id": 7,
        "barge_in": True,
    }
    with caplog.at_level("WARNING"):
        with pytest.raises(ConnectionError):
            asyncio.run(control._handle_stop(bot, data))
    stop_speech.assert_called_once_with(ROOM, 1_000)
    assert "voice_control.record_stop_failed" in caplog.text
    assert "trace_id=barge-control" in caplog.text
    assert "voice.barge_in_stopped" not in caplog.text


def test_barge_in_stop_cutoff_stops_old_speech_but_not_new_response(
    barge_env, monkeypatch
):
    from bot import voice_session
    from bot.workers import playback_worker
    from bot.workers import voice_control_worker as control
    from bot.workers import stop_flags

    class VoiceChannel(SimpleNamespace):
        pass

    guild = SimpleNamespace(id=1)
    room = VoiceChannel(id=10, guild=guild, members=[SimpleNamespace(bot=False)])
    guild.get_channel = {room.id: room}.get
    client = Mock(guild=guild, channel=room)
    client.is_connected.return_value = True
    client.is_playing.return_value = True
    client.play.side_effect = lambda source, *, after: after(None)
    guild.voice_client = client
    bot = SimpleNamespace(
        get_guild={guild.id: guild}.get,
        statemanager=None,
        persona="derf",
    )
    session = bot.voice_session = voice_session.VoiceSession(
        bot, guild_id=guild.id, channel_id=room.id
    )
    monkeypatch.setattr(playback_worker.discord, "VoiceChannel", VoiceChannel)
    monkeypatch.setattr(voice_session.discord, "VoiceChannel", VoiceChannel)
    monkeypatch.setattr(control, "record_stop", AsyncMock())
    monkeypatch.setattr(
        playback_worker.discord.FFmpegOpusAudio,
        "from_probe",
        AsyncMock(return_value=Mock()),
    )

    old_speech = SpeechRequest(session.room, "derf", "old-trace", 999)
    assert session.start_playback(
        client, Mock(), old_speech, after=lambda _: None
    )

    asyncio.run(
        control._handle_stop(
            bot,
            {
                "action": "stop",
                "target": "derf",
                "guild_id": 1,
                "channel_id": 10,
                "stopped_at_us": 1_000,
                "trace_id": "barge-stop",
                "user_id": 7,
                "barge_in": True,
            },
        )
    )
    assert client.stop_playing.called
    assert session.speech_cancelled(old_speech)

    new_speech = SpeechRequest(session.room, "derf", "new-trace", 1_001)
    assert not session.speech_cancelled(new_speech)

    # Persistent stop flag comparison matches the session cutoff semantics.
    async_redis = SimpleNamespace(
        mget=AsyncMock(return_value=["1000", "1000"])
    )
    monkeypatch.setattr(stop_flags, "async_redis_client", async_redis)
    assert asyncio.run(stop_flags.stop_requested(old_speech)) is True
    assert asyncio.run(stop_flags.stop_requested(new_speech)) is False

    # Old queued chunks are skipped; the new response chunk still plays.
    monkeypatch.setattr(
        playback_worker,
        "stop_requested",
        AsyncMock(side_effect=lambda speech: speech.started_at_us <= 1_000),
    )
    client.is_playing.return_value = False
    session.finish_playback(old_speech)
    client.play.reset_mock()
    old_played = asyncio.run(
        playback_worker._play_item(
            bot,
            playback_worker.PlaybackJob("old", "old.opus", old_speech),
        )
    )
    assert old_played is False
    assert not client.play.called

    new_played = asyncio.run(
        playback_worker._play_item(
            bot,
            playback_worker.PlaybackJob("new", "new.opus", new_speech),
        )
    )
    assert new_played is True
    client.play.assert_called_once()


def test_barge_in_chunk_orderer_plays_new_response_chunks_in_order():
    from bot.workers.playback_worker import PlaybackOrderer
    from bot.voice_jobs import PlaybackJob

    orderer = PlaybackOrderer(gap_timeout_s=2.0)
    new_speech = SpeechRequest(ROOM, "derf", "barge-new", 1_001)
    first = PlaybackJob("new-uid", "1.opus", new_speech, 1)
    second = PlaybackJob("new-uid", "2.opus", new_speech, 2)

    assert orderer.classify(second) == "defer"
    assert orderer.classify(first) == "play"
    orderer.complete(first)
    assert orderer.classify(second) == "play"
    orderer.complete(second)
    assert orderer.classify(first) == "duplicate"
