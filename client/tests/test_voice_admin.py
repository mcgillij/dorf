"""Tests for voice admin/user commands and VoiceSession operations."""

import asyncio
import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from bot import config, voice_admin_cog, voice_ops, voice_session
from bot.voice_jobs import SpeechRequest, VoiceRoom


ROOM = VoiceRoom(1, 10)


class CommandRedis:
    def __init__(self):
        self.depths = {}
        self.values = {}
        self.error = None

    def llen(self, name):
        if self.error is not None:
            raise self.error
        return self.depths.get(name, 0)

    def get(self, name):
        if self.error is not None:
            raise self.error
        return self.values.get(name)


class FakeSession:
    def __init__(self, room=ROOM):
        self.room = room
        self.captures_audio = True
        self._sink = object()
        self._closed = False
        self.is_paused = False
        self.active_speech = SpeechRequest(room, "derf", "trace-active", 1_000)
        self.join = AsyncMock(
            return_value=SimpleNamespace(
                channel=SimpleNamespace(id=room.channel_id, name="voice")
            )
        )
        self.leave = AsyncMock(return_value=True)
        self.skip = AsyncMock(return_value=True)
        self.stop_active_playback = Mock(return_value=True)

    def pause(self):
        self.is_paused = True
        return True

    def resume(self):
        self.is_paused = False
        return True

    def active_playback_age_s(self):
        return 1.5


@pytest.fixture
def admin_env(tmp_path, monkeypatch):
    ops_db = tmp_path / "voice_ops.db"
    transcripts_db = tmp_path / "voice_responses.db"
    monkeypatch.setenv("VOICE_OPS_DB", str(ops_db))
    monkeypatch.setenv("VOICE_RESPONSES_DB", str(transcripts_db))
    monkeypatch.setenv("DORF_MIGRATION_BACKUP_DIR", str(tmp_path / "backups"))
    monkeypatch.setattr(voice_ops, "VOICE_OPS_DB", ops_db)
    monkeypatch.setattr(config, "GUILD_ID", "1")
    monkeypatch.setattr(config, "OWNER_DISCORD_ID", "")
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
    return SimpleNamespace(
        ops_db=ops_db,
        transcripts_db=transcripts_db,
        tmp=tmp_path,
    )


def make_ctx(
    *,
    user_id=42,
    guild_id=1,
    prefix="!",
    manage=False,
    display_name="Tester",
):
    author = SimpleNamespace(
        id=user_id,
        display_name=display_name,
        mention=f"<@{user_id}>",
        bot=False,
        guild_permissions=SimpleNamespace(manage_messages=manage),
    )
    guild = (
        SimpleNamespace(id=guild_id, name="Test Guild") if guild_id is not None else None
    )
    ctx = SimpleNamespace(
        guild=guild,
        channel=SimpleNamespace(id=10),
        author=author,
        prefix=prefix,
        send=AsyncMock(),
    )
    return ctx


def make_bot(session=None):
    channel = SimpleNamespace(id=10, name="voice")
    guild = SimpleNamespace(
        id=1,
        name="Test Guild",
        get_channel=lambda channel_id: channel if channel_id == 10 else None,
    )
    voice_client = SimpleNamespace(
        is_connected=lambda: True,
        is_playing=lambda: False,
        channel=channel,
    )
    guild.voice_client = voice_client
    return SimpleNamespace(
        name="derfbot",
        persona="derf",
        command_prefix="!",
        voice_session=session or FakeSession(),
        get_guild=lambda guild_id: guild if guild_id == 1 else None,
    )


def make_cog(admin_env, monkeypatch, *, session=None, redis=None):
    bot = make_bot(session)
    cog = voice_admin_cog.VoiceAdminCog(
        bot,
        db_path=admin_env.ops_db,
        transcripts_db_path=admin_env.transcripts_db,
    )
    monkeypatch.setattr(
        voice_admin_cog, "redis_client", redis if redis is not None else CommandRedis()
    )
    return cog, bot


def sent_text(ctx):
    return "\n".join(call.args[0] for call in ctx.send.await_args_list)


def test_extension_registered_on_both_bots_and_help_prefix():
    from bot import bots

    assert "bot.voice_admin_cog" in bots.EXTENTIONS
    assert "bot.voice_admin_cog" in bots.NIC_EXTENTIONS
    cog = voice_admin_cog.VoiceAdminCog(SimpleNamespace(command_prefix="#"))
    assert "#voice" in cog.voice.help


def test_admin_permission_and_configured_guild_gating(admin_env, monkeypatch):
    cog, _bot = make_cog(admin_env, monkeypatch)

    ctx = make_ctx(manage=False)
    asyncio.run(cog.voice.callback(cog, ctx, args="status"))
    assert "Manage Messages" in sent_text(ctx)

    wrong_guild = make_ctx(guild_id=2, manage=True)
    asyncio.run(cog.voice.callback(cog, wrong_guild, args="join"))
    assert "configured server" in sent_text(wrong_guild)
    cog.bot.voice_session.join.assert_not_awaited()

    dm = make_ctx(guild_id=None, manage=True)
    asyncio.run(cog.voice.callback(cog, dm, args="status"))
    assert "only works in a server" in sent_text(dm)

    monkeypatch.setattr(config, "OWNER_DISCORD_ID", "42")
    owner = make_ctx(manage=False)
    asyncio.run(cog.voice.callback(cog, owner, args="skip"))
    cog.bot.voice_session.skip.assert_awaited_once()


def test_status_reports_state_queues_tts_metrics_and_settings(admin_env, monkeypatch):
    from bot import constants

    redis = CommandRedis()
    redis.depths = {constants.WHISPER_QUEUE: 3, constants.VOICE_RESPONSE_QUEUE: 2}
    redis.values[constants.TTS_READY_KEY_PREFIX + ":kokoro"] = "1"
    redis.values[constants.TTS_ERROR_KEY_PREFIX + ":kokoro"] = json.dumps(
        {"error_type": "RuntimeError", "message": "do not expose this"}
    )
    cog, _bot = make_cog(admin_env, monkeypatch, redis=redis)
    voice_ops.increment_metric("playback_started", 2)
    voice_ops.set_setting("relay_enabled", "off")
    with closing(sqlite3.connect(admin_env.transcripts_db)) as conn, conn:
        conn.execute(
            "CREATE TABLE voice_responses (id INTEGER PRIMARY KEY, user_id TEXT, "
            "message TEXT, datetime TEXT, trace_id TEXT)"
        )
        conn.execute(
            "INSERT INTO voice_responses VALUES "
            "(1, '42', 'private transcript words', '2026-01-01 00:00:00', 't')"
        )

    ctx = make_ctx(manage=True)
    asyncio.run(cog.voice.callback(cog, ctx, args="status"))
    text = sent_text(ctx)
    assert "connected=yes" in text
    assert "listening=yes" in text
    assert "playing=yes" in text
    assert "trace-active" in text and "age=1.5s" in text
    assert "Test Guild (1)" in text and "#voice (10)" in text
    assert "Capture: persona `derf` (active=yes)" in text
    assert "paused=no" in text
    assert "muted=off" in text and "relay=off (override)" in text
    assert "provider `kokoro`" in text
    assert "voice `am_adam`" in text
    assert "ready=present" in text and "error=RuntimeError" in text
    assert "do not expose this" not in text
    assert "whisper=3" in text and "resp:derf=2" in text
    assert "playback_started=2" in text
    assert "session_ttl=60s" in text and "speech_max_age=300s" in text
    assert "barge_in=stop_phrase_only (default)" in text
    assert "barge_in_mode=stop_phrase_only" in text
    assert "wake_derf=derf,derfbot,dorf,dwarf" in text
    assert "model=`LM Studio default`" in text and "language=`en`" in text
    assert "private transcript words" not in text
    assert all(len(call.args[0]) <= 2000 for call in ctx.send.await_args_list)

    ctx.send.reset_mock()
    asyncio.run(cog.voice.callback(cog, ctx, args="state"))
    assert "Voice status" in sent_text(ctx)

    # Redis failures are tolerated and shown as unknown depths.
    redis.error = ConnectionError("down")
    ctx.send.reset_mock()
    asyncio.run(cog.voice.callback(cog, ctx, args="status"))
    assert "whisper=?" in sent_text(ctx)


def test_join_leave_skip_pause_resume_commands(admin_env, monkeypatch):
    cog, bot = make_cog(admin_env, monkeypatch)
    ctx = make_ctx(manage=True)
    session = bot.voice_session

    asyncio.run(cog.voice.callback(cog, ctx, args="join"))
    session.join.assert_awaited_once()
    assert "Joined voice #voice (10)" in sent_text(ctx)

    session.join.return_value = None
    ctx.send.reset_mock()
    asyncio.run(cog.voice.callback(cog, ctx, args="join"))
    assert "Could not join" in sent_text(ctx)

    ctx.send.reset_mock()
    asyncio.run(cog.voice.callback(cog, ctx, args="leave"))
    session.leave.assert_awaited_once()
    assert "Left the voice channel" in sent_text(ctx)

    session.leave.return_value = False
    ctx.send.reset_mock()
    asyncio.run(cog.voice.callback(cog, ctx, args="leave"))
    assert "Not connected" in sent_text(ctx)

    ctx.send.reset_mock()
    asyncio.run(cog.voice.callback(cog, ctx, args="skip"))
    session.skip.assert_awaited_once()
    assert "Stopped current playback" in sent_text(ctx)
    assert voice_ops.get_metrics()["skip_commands"] == 1

    session.skip.return_value = False
    ctx.send.reset_mock()
    asyncio.run(cog.voice.callback(cog, ctx, args="skip"))
    assert "No active playback" in sent_text(ctx)

    ctx.send.reset_mock()
    asyncio.run(cog.voice.callback(cog, ctx, args="pause"))
    assert session.is_paused is True
    assert "Paused voice playback" in sent_text(ctx)
    ctx.send.reset_mock()
    asyncio.run(cog.voice.callback(cog, ctx, args="pause"))
    assert "already paused" in sent_text(ctx)
    ctx.send.reset_mock()
    asyncio.run(cog.voice.callback(cog, ctx, args="resume"))
    assert session.is_paused is False
    assert "Resumed voice playback" in sent_text(ctx)
    ctx.send.reset_mock()
    asyncio.run(cog.voice.callback(cog, ctx, args="resume"))
    assert "was not paused" in sent_text(ctx)
    assert voice_ops.get_metrics()["pause_commands"] == 2
    assert voice_ops.get_metrics()["resume_commands"] == 2


def test_mute_and_relay_toggles_persist(admin_env, monkeypatch):
    cog, bot = make_cog(admin_env, monkeypatch)
    ctx = make_ctx(manage=True)

    asyncio.run(cog.voice.callback(cog, ctx, args="mute"))
    assert voice_ops.get_muted() is True
    assert "Global voice mute: ON" in sent_text(ctx)
    bot.voice_session.stop_active_playback.assert_called_once()

    ctx.send.reset_mock()
    asyncio.run(cog.voice.callback(cog, ctx, args="mute on"))
    assert "Global voice mute: ON" in sent_text(ctx)
    ctx.send.reset_mock()
    asyncio.run(cog.voice.callback(cog, ctx, args="mute off"))
    assert voice_ops.get_muted() is False
    assert "Global voice mute: OFF" in sent_text(ctx)

    asyncio.run(cog.voice.callback(cog, ctx, args="relay off"))
    assert voice_ops.get_relay_enabled() is False
    ctx.send.reset_mock()
    asyncio.run(cog.voice.callback(cog, ctx, args="relay toggle"))
    assert voice_ops.get_relay_enabled() is True
    assert "Text-to-voice relay: ON" in sent_text(ctx)
    ctx.send.reset_mock()
    asyncio.run(cog.voice.callback(cog, ctx, args="relay maybe"))
    assert "Usage" in sent_text(ctx)

    denied = make_ctx(manage=False)
    asyncio.run(cog.voice.callback(cog, denied, args="mute off"))
    assert "Manage Messages" in sent_text(denied)
    assert voice_ops.get_relay_enabled() is True


def test_config_show_get_set_reset_validation(admin_env, monkeypatch):
    cog, _bot = make_cog(admin_env, monkeypatch)
    ctx = make_ctx(manage=True)

    asyncio.run(cog.voice.callback(cog, ctx, args="config"))
    text = sent_text(ctx)
    for key in voice_ops.SETTING_SPECS_BY_KEY:
        assert f"`{key}`" in text
    assert "model:`" in text or "model:" in text
    assert "provider `kokoro`" in text and "language `en`" in text

    ctx.send.reset_mock()
    asyncio.run(cog.voice.callback(cog, ctx, args="config get session_ttl_s"))
    assert "`session_ttl_s` = `60` (default)" in sent_text(ctx)

    ctx.send.reset_mock()
    asyncio.run(cog.voice.callback(cog, ctx, args="config set session_ttl_s 90"))
    assert voice_ops.get_session_ttl_s() == 90
    assert "runtime override" in sent_text(ctx)
    assert "`90`" in sent_text(ctx)

    ctx.send.reset_mock()
    asyncio.run(cog.voice.callback(cog, ctx, args="config set session_ttl_s 0"))
    assert ">= 1" in sent_text(ctx)
    assert voice_ops.get_session_ttl_s() == 90

    ctx.send.reset_mock()
    asyncio.run(cog.voice.callback(cog, ctx, args="config set unknown 1"))
    assert "Unknown setting" in sent_text(ctx)

    ctx.send.reset_mock()
    asyncio.run(cog.voice.callback(cog, ctx, args="config set model foo"))
    assert "Unknown setting" in sent_text(ctx)

    ctx.send.reset_mock()
    asyncio.run(cog.voice.callback(cog, ctx, args="config set session_ttl_s"))
    assert "Usage" in sent_text(ctx)

    ctx.send.reset_mock()
    asyncio.run(cog.voice.callback(cog, ctx, args="config reset session_ttl_s"))
    assert voice_ops.get_session_ttl_s() == 60
    assert "Reset `session_ttl_s` to `60`" in sent_text(ctx)

    ctx.send.reset_mock()
    asyncio.run(cog.voice.callback(cog, ctx, args="config get unknown"))
    assert "Unknown setting" in sent_text(ctx)

    denied = make_ctx(manage=False)
    asyncio.run(cog.voice.callback(cog, denied, args="config show"))
    assert "Manage Messages" in sent_text(denied)


def test_metrics_command_and_permission(admin_env, monkeypatch):
    cog, _bot = make_cog(admin_env, monkeypatch)
    voice_ops.increment_metric("voice_stops", 3)
    voice_ops.increment_metric("responses_failed")

    ctx = make_ctx(manage=True)
    asyncio.run(cog.voice.callback(cog, ctx, args="metrics"))
    text = sent_text(ctx)
    assert "Voice metrics" in text
    assert "`voice_stops`: 3" in text
    assert "`responses_failed`: 1" in text

    denied = make_ctx(manage=False)
    asyncio.run(cog.voice.callback(cog, denied, args="metrics"))
    assert "Manage Messages" in sent_text(denied)

    fresh, _ = make_cog(
        admin_env,
        monkeypatch,
    )
    fresh_ctx = make_ctx(manage=True)
    asyncio.run(fresh.voice.callback(fresh, fresh_ctx, args="metrics"))
    assert "`voice_stops`: 3" in sent_text(fresh_ctx)


def test_optout_self_command_and_unmute(admin_env, monkeypatch):
    cog, _bot = make_cog(admin_env, monkeypatch)
    ctx = make_ctx(user_id=42, manage=False)

    asyncio.run(cog.voice.callback(cog, ctx, args="optout"))
    assert "active" in sent_text(ctx)

    ctx.send.reset_mock()
    asyncio.run(cog.voice.callback(cog, ctx, args="optout on"))
    assert voice_ops.is_user_opted_out(42) is True
    assert "opted out" in sent_text(ctx)

    ctx.send.reset_mock()
    asyncio.run(cog.voice.callback(cog, ctx, args="optout status"))
    assert "opted out" in sent_text(ctx)

    ctx.send.reset_mock()
    asyncio.run(cog.voice.callback(cog, ctx, args="optout off"))
    assert voice_ops.is_user_opted_out(42) is False
    assert "cleared" in sent_text(ctx)

    voice_ops.set_user_control(42, opted_out=True, muted=True)
    ctx.send.reset_mock()
    asyncio.run(cog.voice.callback(cog, ctx, args="unmute"))
    assert voice_ops.is_user_opted_out(42) is False
    assert voice_ops.is_user_relay_suppressed(42) is False

    ctx.send.reset_mock()
    asyncio.run(cog.voice.callback(cog, ctx, args="optout maybe"))
    assert "Usage" in sent_text(ctx)


def _seed_command_transcripts(path):
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "CREATE TABLE voice_responses (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "user_id TEXT, message TEXT, datetime TEXT, trace_id TEXT)"
        )
        for index in range(1, 14):
            if index <= 4:
                user = "42"
                message = f"mine-{index} @everyone " + "x" * 200
            else:
                user = "43"
                message = f"other-{index} secret " + "y" * 200
            conn.execute(
                "INSERT INTO voice_responses(user_id, message, datetime, trace_id) "
                "VALUES (?, ?, ?, ?)",
                (user, message, f"2026-01-01 00:00:{index:02d}", f"t-{index}"),
            )


def test_transcripts_scope_pagination_and_mention_safety(admin_env, monkeypatch):
    _seed_command_transcripts(admin_env.transcripts_db)
    cog, _bot = make_cog(admin_env, monkeypatch)

    user_ctx = make_ctx(user_id=42, manage=False, prefix="#")
    asyncio.run(cog.voice.callback(cog, user_ctx, args="transcripts"))
    text = sent_text(user_ctx)
    assert "your transcripts" in text
    assert "mine-4" in text
    assert "other-" not in text
    assert "secret" not in text
    assert "@everyone" not in text
    assert all(len(call.args[0]) <= 2000 for call in user_ctx.send.await_args_list)

    admin_ctx = make_ctx(user_id=99, manage=True)
    asyncio.run(cog.voice.callback(cog, admin_ctx, args="transcripts 1"))
    admin_text = sent_text(admin_ctx)
    assert "all users" in admin_text
    assert "13 total" in admin_text
    assert "mine-4" in admin_text and "other-13" in admin_text
    assert "page 1/2" in admin_text

    admin_ctx.send.reset_mock()
    asyncio.run(cog.voice.callback(cog, admin_ctx, args="transcripts 2"))
    page_two = sent_text(admin_ctx)
    assert "page 2/2" in page_two
    assert "mine-3" in page_two and "other-" not in page_two
    assert "mine-4" not in page_two

    admin_ctx.send.reset_mock()
    asyncio.run(cog.voice.callback(cog, admin_ctx, args="transcripts 99"))
    assert "out of range" in sent_text(admin_ctx)

    admin_ctx.send.reset_mock()
    asyncio.run(cog.voice.callback(cog, admin_ctx, args="transcripts nope"))
    assert "Usage" in sent_text(admin_ctx)

    empty_user = make_ctx(user_id=77, manage=False)
    asyncio.run(cog.voice.callback(cog, empty_user, args="transcripts"))
    assert "no voice transcripts" in sent_text(empty_user)


def test_voice_help_and_unknown_subcommand(admin_env, monkeypatch):
    cog, _bot = make_cog(admin_env, monkeypatch)
    ctx = make_ctx(prefix="#", manage=False)
    asyncio.run(cog.voice.callback(cog, ctx, args=""))
    assert "#voice status" in sent_text(ctx)
    ctx.send.reset_mock()
    asyncio.run(cog.voice.callback(cog, ctx, args="bogus"))
    assert "Unknown voice option" in sent_text(ctx)


# ---------------------------------------------------------------------------
# Real VoiceSession lifecycle helpers
# ---------------------------------------------------------------------------


class VoiceChannel(SimpleNamespace):
    pass


class Guild(SimpleNamespace):
    @property
    def voice_client(self):
        return self.voice_clients[0] if self.voice_clients else None


@pytest.fixture
def session_env(monkeypatch, admin_env):
    guild = Guild(id=1, name="Test Guild", voice_clients=[])
    room = VoiceChannel(id=10, name="voice", guild=guild, members=[SimpleNamespace(bot=False)])
    other_room = VoiceChannel(id=20, name="other", guild=guild, members=[])
    guild.get_channel = {room.id: room, other_room.id: other_room}.get
    bot = SimpleNamespace(
        name="testbot",
        persona="derf",
        user=SimpleNamespace(id=99),
        get_guild={guild.id: guild}.get,
        voice_clients=guild.voice_clients,
    )
    sink_factory = Mock(side_effect=lambda *args, **kwargs: Mock())
    monkeypatch.setattr(voice_session.discord, "VoiceChannel", VoiceChannel)
    monkeypatch.setattr(voice_session, "RingBufferAudioSink", sink_factory)
    monkeypatch.setattr(voice_session, "patch_voice_recv_opus_decoder", Mock())

    async def connect(*, cls):
        client = Mock(spec=cls)
        client.channel = room
        client.guild = guild
        client.is_connected.return_value = True
        client.is_playing.return_value = False
        client.pause = Mock()
        client.resume = Mock()
        client.is_paused = Mock(return_value=True)
        if cls is voice_session.CaptureVoiceClient:
            client.sink = None
            client.is_listening.side_effect = lambda: client.sink is not None
            client._reader = None
            client.listen.side_effect = lambda sink: setattr(client, "sink", sink)
            client.stop_listening.side_effect = lambda: setattr(client, "sink", None)

        async def move_to(channel):
            client.channel = channel

        async def disconnect(*, force=False):
            if client in bot.voice_clients:
                bot.voice_clients.remove(client)
            client.is_connected.return_value = False

        client.move_to.side_effect = move_to
        client.disconnect.side_effect = disconnect
        bot.voice_clients.append(client)
        return client

    room.connect = AsyncMock(side_effect=connect)
    session = voice_session.VoiceSession(
        bot, guild_id=1, channel_id=10, capture_persona="derf"
    )
    return SimpleNamespace(
        guild=guild,
        room=room,
        other_room=other_room,
        bot=bot,
        session=session,
        sink_factory=sink_factory,
        connect=connect,
    )


def test_session_join_leave_respects_explicit_leave_and_closed(session_env):
    session = session_env.session

    async def scenario():
        client = await session.join()
        assert client is not None
        assert session._sink is not None
        client.listen.assert_called_once()

        assert await session.leave() is True
        client.disconnect.assert_awaited_once_with(force=True)
        assert session._sink is None
        assert session.has_left is True
        assert await session.reconcile() is None
        session_env.room.connect.assert_awaited_once()

        client2 = await session.join()
        assert client2 is not None and client2 is not client
        assert session.has_left is False
        assert session_env.room.connect.await_count == 2

        await session.close()
        assert await session.join() is None
        assert await session.leave() is False

    asyncio.run(scenario())


def test_session_join_missing_channel_returns_none(session_env):
    session_env.guild.get_channel = lambda _channel_id: None

    assert asyncio.run(session_env.session.join()) is None
    session_env.room.connect.assert_not_awaited()


def test_session_pause_gates_new_playback_and_resumes_client(session_env):
    session = session_env.session

    async def scenario():
        client = await session.join()
        speech = SpeechRequest(ROOM, "derf", "trace", 100)
        assert session.start_playback(client, object(), speech, after=lambda _: None)

        assert session.pause() is True
        assert session.is_paused is True
        client.pause.assert_called_once()
        assert not session.start_playback(
            client, object(), SpeechRequest(ROOM, "derf", "new", 101), after=lambda _: None
        )

        waiter = asyncio.create_task(session.wait_until_resumed())
        await asyncio.sleep(0)
        assert not waiter.done()
        session.resume()
        await asyncio.wait_for(waiter, timeout=1)
        assert session.is_paused is False
        client.resume.assert_called_once()
        assert session.start_playback(
            client, object(), SpeechRequest(ROOM, "derf", "new", 101), after=lambda _: None
        )

    asyncio.run(scenario())


def test_session_skip_stops_active_and_only_cancels_older_speech(
    session_env, monkeypatch
):
    session = session_env.session
    record = AsyncMock()
    monkeypatch.setattr(voice_session, "record_stop", record)
    monkeypatch.setattr(voice_session, "voice_time_us", lambda: 5_000)

    async def scenario():
        client = await session.join()
        speech = SpeechRequest(ROOM, "derf", "trace", 4_000)
        assert session.start_playback(client, object(), speech, after=lambda _: None)
        client.is_playing.return_value = True

        assert await session.skip() is True
        client.stop_playing.assert_called_once()
        record.assert_awaited_once_with(ROOM, "all", 5_000)
        assert session.speech_cancelled(SpeechRequest(ROOM, "derf", "old", 5_000))
        assert not session.speech_cancelled(SpeechRequest(ROOM, "derf", "new", 5_001))

    asyncio.run(scenario())


def test_session_skip_without_active_playback_still_records_cutoff(
    session_env, monkeypatch
):
    record = AsyncMock()
    monkeypatch.setattr(voice_session, "record_stop", record)
    monkeypatch.setattr(voice_session, "voice_time_us", lambda: 7_000)

    assert asyncio.run(session_env.session.skip()) is False
    record.assert_awaited_once_with(ROOM, "all", 7_000)
    assert session_env.session.speech_cancelled(
        SpeechRequest(ROOM, "derf", "old", 7_000)
    )


def test_session_can_relay_text_honours_relay_and_mute(session_env, monkeypatch):
    session = session_env.session
    monkeypatch.setattr(voice_session, "CHAT_CHANNEL_ID", 99)
    listener = SimpleNamespace(id=5, bot=False, can_read=True)
    voice = SimpleNamespace(id=10, guild=session_env.guild, members=[listener])
    text_channel = Mock(spec=discord.TextChannel)
    text_channel.permissions_for.side_effect = lambda member: SimpleNamespace(
        view_channel=member.can_read
    )
    session_env.guild.get_channel = {10: voice, 99: text_channel}.get
    monkeypatch.setattr(session, "channel_for", lambda _room: voice)

    assert session.can_relay_text(ROOM, 99) is True
    voice_ops.set_setting("relay_enabled", "off")
    assert session.can_relay_text(ROOM, 99) is False
    voice_ops.set_setting("relay_enabled", "on")
    voice_ops.set_setting("muted", "on")
    assert session.can_relay_text(ROOM, 99) is False
    voice_ops.set_setting("muted", "off")
    assert session.can_relay_text(ROOM, 99) is True
