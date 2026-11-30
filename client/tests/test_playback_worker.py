import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest


class VoiceChannel:
    def __init__(self, channel_id, guild, members):
        self.id = channel_id
        self.name = f"room-{channel_id}"
        self.guild = guild
        self.members = members


@pytest.fixture
def playback(monkeypatch):
    from bot.voice_jobs import PlaybackJob, SpeechRequest, VoiceRoom
    from bot.voice_session import VoiceSession
    from bot.workers import playback_worker

    guild = SimpleNamespace(id=1)
    room = VoiceChannel(10, guild, [SimpleNamespace(bot=False)])
    client = Mock(guild=guild, channel=room)
    client.is_connected.return_value = True
    client.is_playing.return_value = False
    client.play.side_effect = lambda source, *, after: after(None)
    guild.voice_client = client
    guild.get_channel = {room.id: room}.get
    reconnect = AsyncMock()
    bot = SimpleNamespace(
        get_guild={guild.id: guild}.get,
        statemanager=None,
        persona="derf",
    )
    session = bot.voice_session = VoiceSession(bot, guild_id=guild.id, channel_id=room.id)
    session.reconcile = reconnect
    source = Mock()
    probe = AsyncMock(return_value=source)
    stop = AsyncMock(return_value=False)
    monkeypatch.setattr(playback_worker.discord, "VoiceChannel", VoiceChannel)
    monkeypatch.setattr(playback_worker.discord.FFmpegOpusAudio, "from_probe", probe)
    monkeypatch.setattr(playback_worker, "stop_requested", stop)

    def play_item(destination=None, persona="derf", expires_at_us=None):
        speech = SpeechRequest(destination or session.room, persona, "trace-1", 100, expires_at_us)
        return asyncio.run(
            playback_worker._play_item(bot, PlaybackJob("job-1", "test.opus", speech))
        )

    return SimpleNamespace(
        bot=bot,
        room=room,
        client=client,
        source=source,
        probe=probe,
        stop=stop,
        play_item=play_item,
        reconnect=reconnect,
        session=session,
        other_room=VoiceRoom(guild.id, 20),
    )


@pytest.mark.parametrize("first_result", ["finished", "cancelled", "stop_waiting_peer"])
def test_bots_take_turns_and_recheck_waiting_speech(playback, first_result):
    from bot.voice_jobs import PlaybackJob, SpeechRequest
    from bot.voice_session import VoiceSession
    from bot.workers.playback_worker import _play_item

    guild = SimpleNamespace(id=playback.room.guild.id)
    room = VoiceChannel(playback.room.id, guild, playback.room.members)
    guild.get_channel = {room.id: room}.get
    client = guild.voice_client = Mock(channel=room)
    client.is_connected.return_value = True
    client.is_playing.return_value = False
    client.play.side_effect = lambda source, *, after: after(None)
    peer = SimpleNamespace(persona="nic", statemanager=None, get_guild={guild.id: guild}.get)
    coordination = playback.session.room_playback
    peer.voice_session = VoiceSession(
        peer, guild_id=guild.id, channel_id=room.id, room_playback=coordination
    )

    async def scenario():
        started = asyncio.Event()
        playback.client.play.side_effect = lambda source, *, after: started.set()
        derf_speech = SpeechRequest(playback.session.room, "derf", "derf-trace", 100)
        nic_speech = SpeechRequest(peer.voice_session.room, "nic", "nic-trace", 101)
        first = asyncio.create_task(_play_item(playback.bot, PlaybackJob("a", "a.opus", derf_speech)))
        await asyncio.wait_for(started.wait(), timeout=1)
        assert coordination.audible_persona() == "derf"

        second = asyncio.create_task(_play_item(peer, PlaybackJob("b", "b.opus", nic_speech)))
        await asyncio.sleep(0)
        client.play.assert_not_called()

        after = playback.client.play.call_args.kwargs["after"]
        if first_result == "cancelled":
            playback.client.stop_playing.side_effect = lambda: after(None)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            playback.client.stop_playing.assert_called_once_with()
        else:
            if first_result == "stop_waiting_peer":
                peer.voice_session.stop_speech(nic_speech.room, 102)
            after(None)
            assert await first is True

        if first_result == "stop_waiting_peer":
            assert await second is False
            client.play.assert_not_called()
        else:
            assert await second is True
            client.play.assert_called_once()

    asyncio.run(scenario())


def test_skips_client_already_in_another_room(playback):
    playback.client.channel = VoiceChannel(20, playback.room.guild, [])

    assert playback.play_item() is False

    playback.client.play.assert_not_called()
    playback.probe.assert_not_awaited()
    playback.reconnect.assert_not_awaited()


@pytest.mark.parametrize("change", ["move", "disconnect", "replace", "leave"])
def test_rechecks_destination_after_preparing_audio(playback, change):
    async def probe(*args, **kwargs):
        if change == "move":
            playback.client.channel = VoiceChannel(20, playback.room.guild, [])
        elif change == "disconnect":
            playback.client.is_connected.return_value = False
        elif change == "replace":
            playback.room.guild.voice_client = Mock()
        else:
            playback.room.members.clear()
        return playback.source

    playback.probe.side_effect = probe

    assert playback.play_item() is False

    playback.client.play.assert_not_called()
    playback.source.cleanup.assert_called_once_with()


def test_rechecks_destination_after_final_stop_lookup(playback):
    async def stop(*args, **kwargs):
        if playback.stop.await_count == 2:
            playback.client.channel = VoiceChannel(20, playback.room.guild, [])
        return False

    playback.stop.side_effect = stop

    assert playback.play_item() is False

    playback.client.play.assert_not_called()
    playback.source.cleanup.assert_called_once_with()


def test_local_stop_wins_over_stale_redis_lookup(playback):
    async def stop(*args, **kwargs):
        if playback.stop.await_count == 2:
            playback.session.stop_speech(playback.session.room, 100)
        return False

    playback.stop.side_effect = stop

    assert playback.play_item() is False
    playback.client.play.assert_not_called()
    playback.source.cleanup.assert_called_once_with()


def test_rechecks_expiry_after_preparing_audio(playback, monkeypatch):
    from bot import voice_jobs

    clock = Mock(return_value=150)
    monkeypatch.setattr(voice_jobs, "voice_time_us", clock)

    async def probe(*args, **kwargs):
        clock.return_value = 200
        return playback.source

    playback.probe.side_effect = probe

    assert playback.play_item(expires_at_us=200) is False
    playback.client.play.assert_not_called()
    playback.source.cleanup.assert_called_once_with()


def test_drops_job_for_different_room_or_persona(playback):
    assert playback.play_item(destination=playback.other_room) is False
    assert playback.play_item(persona="nic") is False
    playback.probe.assert_not_awaited()


@pytest.mark.parametrize(
    "cutoff,move,stopped", [(99, False, False), (100, False, True), (100, True, False)]
)
def test_stop_targets_only_older_playback_still_in_the_room(playback, cutoff, move, stopped):
    from bot.voice_jobs import SpeechRequest

    room = playback.session.room
    speech = SpeechRequest(room, "derf", "trace", 100)
    playback.session.start_playback(playback.client, playback.source, speech, after=lambda _: None)
    playback.client.is_playing.return_value = True
    if move:
        playback.client.channel = VoiceChannel(20, playback.room.guild, [])

    playback.session.stop_speech(room, cutoff)

    assert playback.client.stop_playing.called is stopped
    playback.client.stop_listening.assert_not_called()


def test_cleans_up_source_when_late_stop_skips_playback(playback):
    playback.stop.side_effect = [False, True]

    assert playback.play_item() is False

    playback.client.play.assert_not_called()
    playback.source.cleanup.assert_called_once_with()


def test_cleans_up_source_when_player_rejects_it(playback):
    from discord import ClientException

    playback.client.play.side_effect = ClientException("Not connected to voice.")

    with pytest.raises(ClientException):
        playback.play_item()

    playback.source.cleanup.assert_called_once_with()


def test_plays_after_reconnecting_to_the_configured_room(playback):
    playback.client.is_connected.return_value = False

    async def reconnect():
        playback.client.is_connected.return_value = True

    playback.reconnect.side_effect = reconnect
    assert playback.play_item() is True

    playback.reconnect.assert_awaited_once()
    assert playback.client.play.call_args.args == (playback.source,)
    playback.source.cleanup.assert_not_called()
