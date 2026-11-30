import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot.voice_jobs import PlaybackJob, SpeechRequest, TTSJob, VoiceRoom


ROOM = VoiceRoom(1, 10)
SPEECH = SpeechRequest(ROOM, "derf", "trace", 100)


@pytest.mark.parametrize(
    "job", [TTSJob("id", 1, "say a|b", SPEECH), PlaybackJob("id", "/tmp/a|b.opus", SPEECH)]
)
def test_structured_jobs_keep_destination_persona_and_timestamp(job):
    assert type(job).decode(job.encode(), room=VoiceRoom(1, 99), persona="nic") == job


def test_legacy_jobs_are_older_than_timestamped_requests():
    tts = TTSJob.decode("id|1|say a|b", room=ROOM, persona="derf")
    playback = PlaybackJob.decode("id|/tmp/a|b.opus", room=ROOM, persona="derf")

    assert tts.text == "say a|b"
    assert playback.opus_path == "/tmp/a|b.opus"
    assert tts.speech == playback.speech == SpeechRequest(ROOM, "derf", "id", 0)


def test_stop_cutoff_matches_room_persona_and_request_age(monkeypatch):
    from bot.workers import stop_flags

    cutoffs = {"voice_stop_before:1:10:derf": "100", "voice_stop_before:2:10:all": "200"}
    redis = Mock(mget=Mock(side_effect=lambda keys: [cutoffs.get(key) for key in keys]))
    monkeypatch.setattr(stop_flags, "redis_client", redis)

    async def scenario():
        assert await stop_flags.stop_requested(SPEECH)
        assert not await stop_flags.stop_requested(SpeechRequest(ROOM, "derf", "new", 101))
        assert not await stop_flags.stop_requested(SpeechRequest(ROOM, "nic", "nic", 100))
        assert not await stop_flags.stop_requested(
            SpeechRequest(VoiceRoom(1, 20), "derf", "other", 100)
        )
        assert await stop_flags.stop_requested(SpeechRequest(VoiceRoom(2, 10), "nic", "all", 100))

    asyncio.run(scenario())


def test_control_rejects_wrong_room_and_targets_only_the_named_persona(monkeypatch):
    from bot.workers import voice_control_worker as control

    session = SimpleNamespace(room=ROOM, stop_speech=Mock())
    bot = SimpleNamespace(persona="derf", voice_session=session)
    record = AsyncMock()
    redis = Mock()
    monkeypatch.setattr(control, "record_stop", record)
    monkeypatch.setattr(control, "redis_client", redis)
    data = {
        "action": "stop",
        "target": "derf",
        "guild_id": 1,
        "channel_id": 10,
        "stopped_at_us": 100,
    }

    async def scenario():
        await control._handle_stop(bot, {**data, "channel_id": 20})
        await control._handle_stop(bot, {**data, "target": "nic"})
        record.assert_not_awaited()
        session.stop_speech.assert_not_called()
        await control._handle_stop(bot, data)

    asyncio.run(scenario())
    record.assert_awaited_once_with(ROOM, "derf", 100)
    session.stop_speech.assert_called_once_with(ROOM, 100)
    assert not redis.mock_calls


def test_all_stop_reaches_both_bots_without_forwarding_twice(monkeypatch):
    from bot.workers import voice_control_worker as control

    record = AsyncMock()
    redis = Mock()
    monkeypatch.setattr(control, "record_stop", record)
    monkeypatch.setattr(control, "redis_client", redis)
    derf = SimpleNamespace(
        persona="derf", voice_session=SimpleNamespace(room=ROOM, stop_speech=Mock())
    )
    nic = SimpleNamespace(
        persona="nic", voice_session=SimpleNamespace(room=ROOM, stop_speech=Mock())
    )
    data = {
        "action": "stop",
        "target": "all",
        "guild_id": 1,
        "channel_id": 10,
        "stopped_at_us": 100,
    }

    async def scenario():
        await control._handle_stop(derf, data)
        queue, raw = redis.lpush.call_args.args
        assert queue == control.CONTROL_QUEUES["nic"]
        await control._handle_stop(nic, json.loads(raw))

    asyncio.run(scenario())
    assert record.await_count == 2
    assert all(call.args == (ROOM, "all", 100) for call in record.await_args_list)
    assert redis.lpush.call_count == 1
    derf.voice_session.stop_speech.assert_called_once_with(ROOM, 100)
    nic.voice_session.stop_speech.assert_called_once_with(ROOM, 100)


@pytest.mark.parametrize("outcome", ["queued", "stopped", "publish_failed"])
def test_synthesis_transfers_or_cleans_up_audio(monkeypatch, tmp_path, outcome):
    from bot.workers import audio_worker

    output = tmp_path / "speech.opus"
    redis = Mock()
    if outcome == "publish_failed":
        redis.lpush.side_effect = ConnectionError("Redis unavailable")
    session = SimpleNamespace(
        has_listeners=Mock(return_value=True), speech_cancelled=Mock(return_value=False)
    )
    bot = SimpleNamespace(persona="derf", voice_session=session)
    monkeypatch.setattr(audio_worker, "redis_client", redis)
    monkeypatch.setattr(
        audio_worker, "stop_requested", AsyncMock(side_effect=[False, outcome == "stopped"])
    )

    def synthesize(*args):
        output.write_bytes(b"opus")
        return str(output)

    monkeypatch.setattr(audio_worker, "_synthesize_opus", synthesize)
    asyncio.run(
        audio_worker._synthesize_job(
            TTSJob("id", 1, "say it", SPEECH), bot, "playback", "voice", tmp_path
        )
    )

    if outcome == "stopped":
        assert not output.exists()
        redis.lpush.assert_not_called()
    elif outcome == "publish_failed":
        assert not output.exists()
        redis.lpush.assert_called_once()
    else:
        assert output.exists()
        queue, raw = redis.lpush.call_args.args
        assert queue == "playback"
        assert PlaybackJob.decode(raw, room=ROOM, persona="derf") == PlaybackJob(
            "id", str(output), SPEECH
        )


def test_text_command_keeps_text_channel_separate_from_speech_room(monkeypatch):
    from bot import processing

    deliver = AsyncMock()
    monkeypatch.setattr(
        processing, "poll_redis_for_key_with_timeout", AsyncMock(return_value="answer")
    )
    monkeypatch.setattr(processing, "redis_client", Mock(get=Mock(return_value=None)))
    monkeypatch.setattr(processing, "deliver_existing_response", deliver)
    context = SimpleNamespace(
        guild=SimpleNamespace(id=1),
        channel=SimpleNamespace(id=99),
        author=SimpleNamespace(id=5),
        bot=SimpleNamespace(
            persona="derf", voice_session=SimpleNamespace(room=ROOM, has_listeners=lambda _: True)
        ),
        send=AsyncMock(),
    )

    asyncio.run(processing.process_derf_response(context, "id", 100))

    request = deliver.await_args.kwargs["ctx"]
    assert request.channel_id == 99
    assert request.speech == SpeechRequest(ROOM, "derf", "id", 100)


def test_nic_voice_requests_a_short_answer_and_bounds_speech(monkeypatch):
    from bot.pipelines import unified

    long_answer = "Yes, I can hear you. " + "Extra words " * 100
    ask = AsyncMock(return_value=long_answer)
    send = AsyncMock()
    summarize = AsyncMock()
    push = AsyncMock()
    monkeypatch.setattr(unified, "summarize_if_needed", summarize)
    monkeypatch.setattr(unified, "_redis_lpush", push)
    speech = SpeechRequest(ROOM, "nic", "trace", 100)
    context = unified.RequestContext("trace", source="voice", persona="nic", speech=speech)

    asyncio.run(
        unified.run_unified_response_pipeline(
            bot_instance=SimpleNamespace(llm=SimpleNamespace(get_response=ask)),
            send=send,
            prompt_text="Can you hear me?",
            unique_id="id",
            summarizer_queue_name="summary",
            audio_queue_name="audio",
            ctx=context,
            echo_prompt_to_chat=False,
        )
    )

    prompt = ask.await_args.args[0]
    assert prompt.startswith(unified.NIC_VOICE_INSTRUCTION)
    assert prompt.endswith("Can you hear me?")
    send.assert_awaited_once_with(long_answer)
    summarize.assert_not_awaited()
    queue, payload = push.await_args.args
    assert queue == "audio"
    assert TTSJob.decode(payload, room=ROOM, persona="nic").text == "Yes, I can hear you."


def test_nic_speech_cap_can_cut_at_word_boundary():
    from bot.pipelines import unified

    speech = SpeechRequest(ROOM, "nic", "trace", 100)
    spoken = unified._spoken_response("word " * 100, speech)

    assert 0 < len(spoken) <= unified.NIC_VOICE_MAX_CHARS
    assert spoken.split() == ["word"] * len(spoken.split())


@pytest.mark.parametrize("channel_id,expired", [(10, False), (10, True), (20, False)])
def test_voice_response_uses_its_original_room_and_timestamp(monkeypatch, channel_id, expired):
    from bot import voice_jobs
    from bot.workers import voice_queue_processor as processor

    data = {
        "unique_id": "id",
        "message": "prompt",
        "trace_id": "trace",
        "guild_id": 1,
        "channel_id": channel_id,
        "started_at_us": 100,
    }
    queue = processor.DERF_RESPONSE_QUEUE
    expires_at_us = 100 + voice_jobs.VOICE_SPEECH_MAX_AGE_US
    monkeypatch.setattr(voice_jobs, "voice_time_us", lambda: expires_at_us if expired else 200)
    redis = Mock(brpop=AsyncMock(side_effect=[(queue, json.dumps(data)), asyncio.CancelledError()]))
    run_pipeline = AsyncMock()
    monkeypatch.setattr(processor, "async_redis_client", redis)
    monkeypatch.setattr(processor, "run_unified_response_pipeline", run_pipeline)
    bot = SimpleNamespace(
        persona="derf",
        statemanager=None,
        voice_session=SimpleNamespace(room=ROOM, has_listeners=lambda _: True),
        get_channel=lambda _: SimpleNamespace(send=AsyncMock()),
    )

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(processor.monitor_derf_response_queue(bot))

    if channel_id == ROOM.channel_id:
        speech = run_pipeline.await_args.kwargs["ctx"].speech
        if expired:
            assert speech is None
        else:
            assert speech == SpeechRequest(ROOM, "derf", "trace", 100, expires_at_us)
    else:
        run_pipeline.assert_not_awaited()
