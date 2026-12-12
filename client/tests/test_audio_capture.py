import asyncio
import json
import struct
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


@pytest.fixture
def capture(monkeypatch, tmp_path):
    from bot import audio_capture

    room = SimpleNamespace(id=10, guild=SimpleNamespace(id=1))
    other_room = SimpleNamespace(id=20, guild=room.guild)
    client = Mock(channel=room)
    client.is_playing.return_value = False
    member = SimpleNamespace(id=42, bot=False, voice=SimpleNamespace(channel=room))
    redis = Mock()
    playing = Mock(return_value=None)
    monkeypatch.setattr(audio_capture, "redis_client", redis)

    def make_sink():
        return audio_capture.RingBufferAudioSink(
            client,
            room,
            buffer_size=32,
            output_dir=tmp_path,
            silence_seconds=0,
            audible_persona=playing,
        )

    return SimpleNamespace(
        module=audio_capture,
        room=room,
        other_room=other_room,
        client=client,
        member=member,
        redis=redis,
        playing=playing,
        make_sink=make_sink,
        audio=SimpleNamespace(pcm=b"test pcm"),
    )


async def stop_capture(sink):
    sink.cleanup()
    await asyncio.gather(sink._flush_task, return_exceptions=True)


def test_save_audio_writes_one_mono_16_khz_wav(tmp_path):
    from bot.audio_capture import save_audio

    stereo = struct.pack("<hh", 1000, -500) * 4800
    path = Path(save_audio(42, stereo, tmp_path))

    assert list((tmp_path / "42").iterdir()) == [path]
    with wave.open(str(path), "rb") as audio:
        assert (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) == (1, 2, 16000)
        assert audio.getnframes() == 1600
        assert audio.readframes(1600) == struct.pack("<h", 250) * 1600


def test_ignores_packets_outside_capture_room(capture):
    async def scenario():
        sink = capture.make_sink()
        try:
            capture.client.channel = capture.other_room
            sink.write(capture.member, capture.audio)
            capture.client.channel = capture.room
            capture.member.voice.channel = capture.other_room
            sink.write(capture.member, capture.audio)

            assert not sink._users
        finally:
            await stop_capture(sink)
        capture.redis.lpush.assert_not_called()

    asyncio.run(scenario())


def test_drained_buffers_survive_short_pauses_then_expire(capture):
    async def scenario():
        sink = capture.make_sink()
        try:
            for persona in (None, "nic", "derf"):
                capture.playing.return_value = persona
                sink.write(capture.member, capture.audio)
            assert len(sink._users) == 3
            for key in list(sink._users):
                last = sink._users[key].last_packet_at
                assert sink._drain_ready(key, last)[0] == capture.audio.pcm
                assert sink._drain_ready(key, last + 2) is None
                assert key in sink._users
                assert sink._drain_ready(key, last + capture.module._IDLE_BUFFER_SECONDS) is None
            assert not sink._users

            # A new packet for an evicted speaker must recreate the right buffer.
            sink.write(capture.member, capture.audio)
            key = (capture.member.id, "derf")
            last = sink._users[key].last_packet_at
            assert sink._drain_ready(key, last)[0] == capture.audio.pcm
        finally:
            await stop_capture(sink)

    asyncio.run(scenario())


def test_packets_received_during_conversion_survive_idle_cleanup(capture, monkeypatch):
    async def scenario():
        sink = capture.make_sink()
        loop = asyncio.get_running_loop()
        converted = []
        done = asyncio.Event()

        def convert(user_id, pcm, output_dir):
            converted.append(pcm)
            if len(converted) == 1:
                sink.write(capture.member, SimpleNamespace(pcm=b"next"))
            else:
                loop.call_soon_threadsafe(done.set)
            return None

        # Even when the idle window has elapsed, an active chunk must be drained.
        monkeypatch.setattr(capture.module, "_IDLE_BUFFER_SECONDS", 0)
        monkeypatch.setattr(capture.module, "save_audio", convert)
        try:
            sink.write(capture.member, capture.audio)
            await asyncio.wait_for(done.wait(), timeout=2)
            assert converted == [capture.audio.pcm, b"next"]
        finally:
            await stop_capture(sink)

    asyncio.run(scenario())


def test_chunk_keeps_capture_room_when_member_moves_during_conversion(
    capture,
    monkeypatch,
    tmp_path,
):
    async def scenario():
        sink = capture.make_sink()
        loop = asyncio.get_running_loop()
        enqueued = asyncio.Event()

        def convert(user_id, pcm, output_dir):
            assert (user_id, pcm, output_dir) == (capture.member.id, capture.audio.pcm, tmp_path)
            capture.member.voice.channel = capture.other_room
            sink.forget_user(user_id)
            return str(tmp_path / "chunk.wav")

        def enqueue(*args):
            loop.call_soon_threadsafe(enqueued.set)
            return 1

        capture.redis.lpush.side_effect = enqueue
        monkeypatch.setattr(capture.module, "save_audio", convert)
        try:
            sink.write(capture.member, capture.audio)
            await asyncio.wait_for(enqueued.wait(), timeout=2)

            queue, raw = capture.redis.lpush.call_args.args
            assert queue == capture.module.WHISPER_QUEUE
            payload = json.loads(raw)
            assert payload["user_id"] == capture.member.id
            assert payload["guild_id"] == capture.room.guild.id
            assert payload["channel_id"] == capture.room.id
            assert payload["captured_at_us"] > 0
        finally:
            await stop_capture(sink)

    asyncio.run(scenario())


def test_capture_keeps_reply_overlap_in_a_separate_chunk(capture, monkeypatch):
    async def scenario():
        sink = capture.make_sink()
        monkeypatch.setattr(capture.module, "save_audio", lambda *args: "chunk.wav")
        loop = asyncio.get_running_loop()
        enqueued = asyncio.Event()

        def enqueue(*args):
            if capture.redis.lpush.call_count == 2:
                loop.call_soon_threadsafe(enqueued.set)
            return 1

        capture.redis.lpush.side_effect = enqueue
        try:
            sink.write(capture.member, capture.audio)
            capture.playing.return_value = "nic"
            sink.write(capture.member, capture.audio)
            await asyncio.wait_for(enqueued.wait(), timeout=2)

            payloads = [json.loads(call.args[1]) for call in capture.redis.lpush.call_args_list]
            assert [payload["playing_persona"] for payload in payloads] == [None, "nic"]
        finally:
            await stop_capture(sink)

    asyncio.run(scenario())


def test_cleanup_discards_audio_still_being_converted(capture, monkeypatch, tmp_path):
    async def scenario():
        sink = capture.make_sink()
        output = tmp_path / "chunk.wav"

        def convert(*args):
            sink.cleanup()
            output.write_bytes(b"converted audio")
            return str(output)

        async def run_inline(executor, func, *args):
            func(*args)

        monkeypatch.setattr(capture.module, "save_audio", convert)
        monkeypatch.setattr(asyncio.get_running_loop(), "run_in_executor", run_inline)
        try:
            sink.write(capture.member, capture.audio)
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(sink._flush_task, timeout=2)

            sink.write(capture.member, capture.audio)
            assert not sink._users
            assert not output.exists()
            capture.redis.lpush.assert_not_called()
        finally:
            await stop_capture(sink)

    asyncio.run(scenario())
