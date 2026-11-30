import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest


class VoiceChannel(SimpleNamespace):
    pass


class Guild(SimpleNamespace):
    @property
    def voice_client(self):
        return self.voice_clients[0] if self.voice_clients else None


@pytest.fixture
def voice(monkeypatch):
    from bot import voice_session

    guild = Guild(id=1, voice_clients=[])
    room = VoiceChannel(id=10, guild=guild, members=[SimpleNamespace(bot=False)])
    other_room = VoiceChannel(id=20, guild=guild, members=[])
    guild.get_channel = {room.id: room, other_room.id: other_room}.get
    bot = SimpleNamespace(
        name="testbot",
        persona="derf",
        user=SimpleNamespace(id=99),
        get_guild={guild.id: guild}.get,
        voice_clients=guild.voice_clients,
    )
    own_member = SimpleNamespace(id=bot.user.id, guild=guild, bot=True)
    sink_factory = Mock(side_effect=lambda *args, **kwargs: Mock())
    monkeypatch.setattr(voice_session.discord, "VoiceChannel", VoiceChannel)
    monkeypatch.setattr(voice_session, "RingBufferAudioSink", sink_factory)
    monkeypatch.setattr(voice_session, "patch_voice_recv_opus_decoder", Mock())

    async def connect(*, cls):
        client = Mock(spec=cls)
        client.channel = room
        client.guild = guild
        client.is_connected.return_value = True
        if cls is voice_session.CaptureVoiceClient:
            client.sink = None
            client.is_listening.side_effect = lambda: client.sink is not None
            client._reader = None
            client.listen.side_effect = lambda sink: setattr(client, "sink", sink)
            client.stop_listening.side_effect = lambda: setattr(client, "sink", None)

        async def move_to(channel):
            client.channel = channel

        async def disconnect(*, force=False):
            bot.voice_clients.remove(client)
            client.is_connected.return_value = False

        client.move_to.side_effect = move_to
        client.disconnect.side_effect = disconnect
        bot.voice_clients.append(client)
        return client

    room.connect = AsyncMock(side_effect=connect)
    return SimpleNamespace(
        guild=guild,
        room=room,
        other_room=other_room,
        bot=bot,
        own_member=own_member,
        session=voice_session.VoiceSession(bot, guild_id=1, channel_id=10, capture_persona="derf"),
        VoiceSession=voice_session.VoiceSession,
        sink_factory=sink_factory,
        connect=connect,
    )


def voice_state(channel):
    return SimpleNamespace(channel=channel)


def test_overlapping_ready_join_and_watchdog_attach_once(voice):
    async def scenario():
        started = asyncio.Event()
        finish = asyncio.Event()

        async def slow_connect(**kwargs):
            started.set()
            await finish.wait()
            return await voice.connect(**kwargs)

        voice.room.connect.side_effect = slow_connect
        first_ready = asyncio.create_task(voice.session.reconcile())
        await started.wait()
        member = SimpleNamespace(id=42, guild=voice.guild, bot=False)
        recovery = asyncio.gather(
            voice.session.reconcile(),
            voice.session.reconcile(occupied_only=True),
            voice.session.on_voice_state_update(member, voice_state(None), voice_state(voice.room)),
        )
        await asyncio.sleep(0)
        finish.set()
        client = await first_ready
        await recovery

        voice.room.connect.assert_awaited_once()
        client.listen.assert_called_once()
        assert client.sink is not None

    asyncio.run(scenario())


def test_playback_only_watchdog_recovers_connection_without_checking_capture(voice):
    from discord import VoiceClient

    async def scenario():
        voice.bot.persona = "nic"
        session = voice.VoiceSession(voice.bot, guild_id=1, channel_id=10, capture_persona="derf")
        client = await session.reconcile()
        assert await session.reconcile(occupied_only=True) is client

        client.is_connected.return_value = False
        replacement = await session.reconcile(occupied_only=True)

        assert replacement is not client
        assert voice.bot.voice_clients == [replacement]
        assert isinstance(replacement, VoiceClient)
        assert all(call.kwargs == {"cls": VoiceClient} for call in voice.room.connect.await_args_list)
        voice.sink_factory.assert_not_called()

    asyncio.run(scenario())


def test_watchdog_restarts_a_failed_reader_and_keeps_a_healthy_quiet_reader(voice):
    async def scenario():
        client = await voice.session.reconcile()
        sink = client.sink
        router = Mock()
        client._reader = SimpleNamespace(packet_router=router, error=None)
        router.is_alive.return_value = True
        assert await voice.session.reconcile(occupied_only=True) is client
        sink.cleanup.assert_not_called()

        router.is_alive.return_value = False
        replacement = await voice.session.reconcile(occupied_only=True)

        assert replacement is not client
        client.disconnect.assert_awaited_once_with(force=True)
        sink.cleanup.assert_called_once()
        replacement.listen.assert_called_once()

    asyncio.run(scenario())


def test_watchdog_reattaches_missing_listener_without_reconnecting(voice):
    async def scenario():
        client = await voice.session.reconcile()
        old_sink = client.sink
        client.stop_listening()

        assert await voice.session.reconcile(occupied_only=True) is client

        old_sink.cleanup.assert_called_once()
        client.disconnect.assert_not_awaited()
        assert client.sink is not None and client.sink is not old_sink

    asyncio.run(scenario())


def test_watchdog_skips_empty_room(voice):
    voice.room.members.clear()

    assert asyncio.run(voice.session.reconcile(occupied_only=True)) is None

    voice.room.connect.assert_not_awaited()


def test_move_stops_playback_and_rebinds_capture_to_configured_room(voice):
    async def scenario():
        client = await voice.session.reconcile()
        old_sink = client.sink
        client.channel = voice.other_room

        await voice.session.on_voice_state_update(
            voice.own_member, voice_state(voice.room), voice_state(voice.other_room)
        )

        client.stop_playing.assert_called_once()
        client.move_to.assert_awaited_once_with(voice.room)
        old_sink.cleanup.assert_called_once()
        assert client.sink is not old_sink
        assert voice.sink_factory.call_args.args == (client, voice.room)
        voice.room.connect.assert_awaited_once()

    asyncio.run(scenario())


def test_external_disconnect_waits_for_discord_cleanup(voice):
    async def scenario():
        client = await voice.session.reconcile()
        sink = client.sink
        update = asyncio.create_task(
            voice.session.on_voice_state_update(
                voice.own_member, voice_state(voice.room), voice_state(None)
            )
        )
        await asyncio.sleep(0)
        voice.room.connect.assert_awaited_once()
        sink.cleanup.assert_called_once()
        voice.bot.voice_clients.remove(client)

        await asyncio.wait_for(update, timeout=1)

        client.disconnect.assert_not_awaited()
        assert voice.room.connect.await_count == 2
        assert voice.bot.voice_clients[0].sink is not None

    asyncio.run(scenario())


def test_ignores_unrelated_voice_events_and_forgets_member_who_moves_out(voice):
    async def scenario():
        await voice.session.on_voice_state_update(
            voice.own_member, voice_state(voice.room), voice_state(voice.room)
        )
        member = SimpleNamespace(id=42, guild=voice.guild, bot=False)
        await voice.session.on_voice_state_update(
            member, voice_state(None), voice_state(voice.other_room)
        )
        outsider = SimpleNamespace(id=42, guild=SimpleNamespace(id=2), bot=False)
        await voice.session.on_voice_state_update(
            outsider, voice_state(None), voice_state(voice.room)
        )
        voice.room.connect.assert_not_awaited()

        client = await voice.session.reconcile()
        await voice.session.on_voice_state_update(
            member, voice_state(voice.room), voice_state(voice.other_room)
        )

        client.sink.forget_user.assert_called_once_with(member.id)
        client.listen.assert_called_once()

    asyncio.run(scenario())


def test_shutdown_prevents_pending_connection_from_attaching_capture(voice):
    async def scenario():
        started = asyncio.Event()
        finish = asyncio.Event()

        async def slow_connect(**kwargs):
            started.set()
            await finish.wait()
            return await voice.connect(**kwargs)

        voice.room.connect.side_effect = slow_connect
        reconnect = asyncio.create_task(voice.session.reconcile())
        await started.wait()
        closing = asyncio.create_task(voice.session.close())
        await asyncio.sleep(0)
        finish.set()

        assert await reconnect is None
        await closing
        await voice.session.on_voice_state_update(
            voice.own_member, voice_state(voice.room), voice_state(None)
        )

        assert voice.bot.voice_clients == []
        voice.sink_factory.assert_not_called()
        voice.room.connect.assert_awaited_once()

    asyncio.run(scenario())


def test_shutdown_does_not_reopen_connection_during_recovery(voice):
    async def scenario():
        client = await voice.session.reconcile()
        client.is_connected.return_value = False
        started = asyncio.Event()
        finish = asyncio.Event()
        disconnect = client.disconnect.side_effect

        async def slow_disconnect(*, force=False):
            started.set()
            await finish.wait()
            await disconnect(force=force)

        client.disconnect.side_effect = slow_disconnect
        reconnect = asyncio.create_task(voice.session.reconcile())
        await started.wait()
        closing = asyncio.create_task(voice.session.close())
        await asyncio.sleep(0)
        finish.set()

        assert await reconnect is None
        await closing

        voice.room.connect.assert_awaited_once()
        assert voice.bot.voice_clients == []

    asyncio.run(scenario())
