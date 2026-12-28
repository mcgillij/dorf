import asyncio
import json
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import discord

from bot import config, memory
from bot.voice_jobs import PlaybackJob, SpeechRequest, TTSJob, VoiceRoom


ROOM = VoiceRoom(1, 10)
SPEECH = SpeechRequest(ROOM, "derf", "trace", 100)


@pytest.mark.parametrize(
    "job", [TTSJob("id", 1, "say a|b", SPEECH), PlaybackJob("id", "/tmp/a|b.opus", SPEECH)]
)
def test_structured_jobs_keep_destination_persona_and_timestamp(job):
    assert type(job).decode(job.encode(), room=VoiceRoom(1, 99), persona="nic") == job


def test_playback_job_preserves_chunk_line_and_defaults_old_payloads():
    job = PlaybackJob("id", "/tmp/chunk.opus", SPEECH, 3)
    decoded = PlaybackJob.decode(job.encode(), room=VoiceRoom(1, 99), persona="nic")
    assert decoded == job
    assert decoded.line_number == 3

    old_json = json.dumps({
        **SPEECH.payload(),
        "unique_id": "id",
        "opus_path": "/tmp/chunk.opus",
    })
    assert PlaybackJob.decode(old_json, room=ROOM, persona="derf").line_number == 1
    assert PlaybackJob.decode("id|/tmp/chunk.opus", room=ROOM, persona="derf").line_number == 1

    invalid = json.loads(job.encode())
    invalid["line_number"] = 0
    with pytest.raises(ValueError, match="line number"):
        PlaybackJob.decode(json.dumps(invalid), room=ROOM, persona="derf")


def test_invalid_tts_line_number_is_rejected():
    invalid = json.loads(TTSJob("id", 1, "hello", SPEECH).encode())
    invalid["line_number"] = 0
    with pytest.raises(ValueError, match="Invalid TTS job"):
        TTSJob.decode(json.dumps(invalid), room=ROOM, persona="derf")


def test_priority_settle_requeues_retry_at_consumption_front():
    from bot.workers import speech_queue

    redis = SimpleNamespace(eval=AsyncMock(return_value=1))
    queue = speech_queue.SpeechQueue(redis, "audio", "synthesis")

    async def scenario():
        await queue.settle("raw", "audio", "payload", priority=True)

    asyncio.run(scenario())
    script, count, *args = redis.eval.await_args.args
    assert script == speech_queue._SETTLE_PRIORITY
    assert "RPUSH" in script and "LPUSH" not in script
    assert count == 2 and args == ["audio:inflight", "audio", "raw", "payload", 0]


def test_preupgrade_text_relay_without_source_is_expired():
    payload = SPEECH.payload()
    del payload["text_channel_id"]
    assert SpeechRequest.from_payload(payload).is_expired()
    payload["expires_at_us"] = 9999
    assert SpeechRequest.from_payload(payload).expires_at_us == 9999


def test_legacy_jobs_are_older_than_timestamped_requests():
    tts = TTSJob.decode("id|1|say a|b", room=ROOM, persona="derf")
    playback = PlaybackJob.decode("id|/tmp/a|b.opus", room=ROOM, persona="derf")

    assert tts.text == "say a|b"
    assert playback.opus_path == "/tmp/a|b.opus"
    assert tts.speech == playback.speech == SpeechRequest(ROOM, "derf", "id", 0)


def test_stop_cutoff_matches_room_persona_and_request_age(monkeypatch):
    from bot.workers import stop_flags

    cutoffs = {"voice_stop_before:1:10:derf": "100", "voice_stop_before:2:10:all": "200"}
    redis = Mock(mget=AsyncMock(side_effect=lambda keys: [cutoffs.get(key) for key in keys]))
    monkeypatch.setattr(stop_flags, "async_redis_client", redis)

    async def scenario():
        assert await stop_flags.stop_requested(SPEECH)
        assert not await stop_flags.stop_requested(SpeechRequest(ROOM, "derf", "new", 101))
        assert not await stop_flags.stop_requested(SpeechRequest(ROOM, "nic", "nic", 100))
        assert not await stop_flags.stop_requested(
            SpeechRequest(VoiceRoom(1, 20), "derf", "other", 100)
        )
        assert await stop_flags.stop_requested(SpeechRequest(VoiceRoom(2, 10), "nic", "all", 100))

    asyncio.run(scenario())


@pytest.mark.parametrize("second,skip", [([None, None], False), (TimeoutError(), True)])
def test_stop_lookup_retries_once_and_suppresses_unverifiable_audio(monkeypatch, second, skip):
    from bot.workers import stop_flags

    redis = Mock(mget=AsyncMock(side_effect=[ConnectionError(), second]))
    monkeypatch.setattr(stop_flags, "async_redis_client", redis)
    assert asyncio.run(stop_flags.stop_requested(SPEECH)) is skip
    assert redis.mget.await_count == 2


def test_control_rejects_wrong_room_and_targets_only_the_named_persona(monkeypatch):
    from bot.workers import voice_control_worker as control

    session = SimpleNamespace(room=ROOM, stop_speech=Mock())
    bot = SimpleNamespace(persona="derf", voice_session=session)
    record = AsyncMock()
    monkeypatch.setattr(control, "record_stop", record)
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


def test_all_stop_reaches_both_bots_without_forwarding_twice(monkeypatch):
    from bot.workers import voice_control_worker as control

    record = AsyncMock()
    monkeypatch.setattr(control, "record_stop", record)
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
        queue, raw, marker = await control._handle_stop(derf, data)
        assert queue == control.CONTROL_QUEUES["nic"]
        assert marker.endswith(":nic:100")
        assert await control._handle_stop(nic, json.loads(raw)) is None

    asyncio.run(scenario())
    assert record.await_count == 2
    assert all(call.args == (ROOM, "all", 100) for call in record.await_args_list)
    derf.voice_session.stop_speech.assert_called_once_with(ROOM, 100)
    nic.voice_session.stop_speech.assert_called_once_with(ROOM, 100)


@pytest.mark.parametrize("failure", ["record", "forward"])
def test_interrupted_stop_reuses_claim_and_original_cutoff(monkeypatch, failure):
    from bot.workers import voice_control_worker as control

    raw = json.dumps({"action": "stop", "target": "all"})
    bot = SimpleNamespace(persona="derf", voice_session=SimpleNamespace(room=ROOM, stop_speech=Mock()))
    redis = SimpleNamespace(lset=AsyncMock())
    queue = SimpleNamespace(redis=redis, inflight="controls:inflight", settle=AsyncMock())
    record = AsyncMock()
    monkeypatch.setattr(control, "record_stop", record)
    monkeypatch.setattr(control, "voice_time_us", lambda: 100)
    interrupted = record if failure == "record" else queue.settle
    interrupted.side_effect = [ConnectionError(), None]
    with pytest.raises(ConnectionError):
        asyncio.run(control._process_control(bot, queue, raw))
    bot.voice_session.stop_speech.assert_called_once_with(ROOM, 100)
    if failure == "record":
        queue.settle.assert_not_awaited()
    recovered = redis.lset.await_args.args[-1]
    monkeypatch.setattr(control, "voice_time_us", lambda: 200)
    asyncio.run(control._process_control(bot, queue, recovered))
    redis.lset.assert_awaited_once()
    assert record.await_count == 2
    record.assert_awaited_with(ROOM, "all", 100)
    claimed, destination, payload = queue.settle.await_args.args
    assert claimed == recovered
    assert destination == control.CONTROL_QUEUES["nic"]
    assert json.loads(payload)["stopped_at_us"] == 100
    assert queue.settle.await_args.kwargs["marker"].endswith(":nic:100")


@pytest.mark.parametrize("cached", [False, True])
def test_synthesis_reuses_a_completed_artifact_after_restart(monkeypatch, tmp_path, cached):
    from bot.workers import audio_worker

    output = tmp_path / "speech.opus"
    if cached:
        output.write_bytes(b"opus")
    session = SimpleNamespace(
        has_listeners=Mock(return_value=True), speech_cancelled=Mock(return_value=False)
    )
    bot = SimpleNamespace(persona="derf", voice_session=session)
    monkeypatch.setattr(audio_worker, "stop_requested", AsyncMock(return_value=False))
    synthesize = Mock(side_effect=lambda *args: output.write_bytes(b"opus"))
    monkeypatch.setattr(audio_worker, "_synthesize_opus", synthesize)
    ready = asyncio.run(
        audio_worker._synthesize_job(TTSJob("id", 1, "say it", SPEECH), bot, "voice", output)
    )

    assert ready is True
    assert output.exists()
    assert synthesize.call_count == int(not cached)


@pytest.mark.parametrize("outcome", ["queued", "retry", "exhausted", "stopped", "duplicate"])
def test_synthesis_job_settlement(monkeypatch, tmp_path, outcome):
    from bot.workers import audio_worker

    bot = SimpleNamespace(persona="derf", voice_session=SimpleNamespace(room=ROOM))
    job = TTSJob("id", 1, "say it", SPEECH, attempt=2 if outcome == "exhausted" else 1)
    raw = job.encode()
    redis = SimpleNamespace(
        lindex=AsyncMock(return_value=None),
        blmove=AsyncMock(side_effect=[None, raw, asyncio.CancelledError()]),
        exists=AsyncMock(return_value=outcome == "duplicate"),
        eval=AsyncMock(return_value=1),
    )

    async def synthesize(job, bot, voice, path):
        if outcome in ("retry", "exhausted"):
            raise RuntimeError("engine failed")
        with open(path, "wb") as output:
            output.write(b"opus")
        return outcome != "stopped"

    handler = AsyncMock(side_effect=synthesize)
    monkeypatch.setenv("AUDIO_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(audio_worker, "async_redis_client", redis)
    monkeypatch.setattr(audio_worker, "_synthesize_job", handler)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(audio_worker.audio_task("input", "playback", "voice", bot))

    redis.blmove.assert_awaited_with("input", "input:inflight", 30, src="RIGHT", dest="LEFT")
    redis.eval.assert_awaited_once()
    _, count, *args = redis.eval.await_args.args
    keys, (settled, payload, _) = args[:count], args[count:]
    assert settled == raw and keys[0] == "input:inflight"
    if outcome == "queued":
        assert keys[1] == "playback"
        assert PlaybackJob.decode(payload, room=ROOM, persona="derf").speech == SPEECH
        assert list(tmp_path.rglob("*.opus"))
    elif outcome == "retry":
        assert keys[1] == "input"
        assert TTSJob.decode(payload, room=ROOM, persona="derf").attempt == 2
    elif outcome == "exhausted":
        assert json.loads(payload)["dead_reason"] == "synthesis_failed"
    else:
        assert keys == ["input:inflight"]
        assert not list(tmp_path.rglob("*.opus"))
    assert handler.await_count == int(outcome != "duplicate")


@pytest.mark.parametrize("interrupted", [False, True])
def test_playback_cleans_up_and_never_replays_interrupted_job(monkeypatch, tmp_path, interrupted):
    from bot.workers import playback_worker

    path = tmp_path / "speech.opus"
    path.touch()
    job = PlaybackJob("id", str(path), SPEECH)
    bot = SimpleNamespace(persona="derf", voice_session=SimpleNamespace(room=ROOM))
    fresh = [] if interrupted else [job.encode()]
    redis = SimpleNamespace(
        lindex=AsyncMock(side_effect=[job.encode() if interrupted else None, None]),
        blmove=AsyncMock(side_effect=[*fresh, asyncio.CancelledError()]),
        eval=AsyncMock(return_value=1),
    )
    play = AsyncMock(return_value=True)
    monkeypatch.setattr(playback_worker, "async_redis_client", redis)
    monkeypatch.setattr(playback_worker, "_play_item", play)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(playback_worker.playback_task(bot, "playback"))

    assert not path.exists()
    assert play.await_count == int(not interrupted)
    redis.eval.assert_awaited_once()
    if interrupted:
        assert json.loads(redis.eval.await_args.args[-2])["dead_reason"] == "playback_interrupted"


@pytest.mark.parametrize("channel_id, can_listen, spoken", [(99, True, True), (98, True, False), (99, False, False)])
def test_text_command_requires_linked_channel_and_listener_access(monkeypatch, channel_id, can_listen, spoken):
    from bot import processing

    deliver = AsyncMock()
    monkeypatch.setattr(
        processing, "poll_redis_for_key_with_timeout", AsyncMock(return_value="answer")
    )
    monkeypatch.setattr(processing, "redis_client", Mock(get=Mock(return_value=None)))
    monkeypatch.setattr(processing, "deliver_existing_response", deliver)
    monkeypatch.setattr(processing, "CHAT_CHANNEL_ID", 99)
    context = SimpleNamespace(
        guild=SimpleNamespace(id=1),
        channel=Mock(spec=discord.TextChannel, id=channel_id),
        author=SimpleNamespace(id=5),
        bot=SimpleNamespace(
            persona="derf", voice_session=SimpleNamespace(room=ROOM, can_relay_text=lambda *_: can_listen)
        ),
        send=AsyncMock(),
    )

    asyncio.run(processing.process_derf_response(context, "id", 100))

    request = deliver.await_args.kwargs["ctx"]
    assert request.channel_id == channel_id
    assert request.speech == (SpeechRequest(ROOM, "derf", "id", 100, text_channel_id=99) if spoken else None)


def test_linked_text_playback_stops_when_a_listener_cannot_read_the_source(monkeypatch):
    from bot import voice_session

    monkeypatch.setattr(voice_session, "CHAT_CHANNEL_ID", 99)
    bot = SimpleNamespace(persona="derf", user=SimpleNamespace(id=7))
    session = voice_session.VoiceSession(bot, guild_id=1, channel_id=10, capture_persona="nic")
    allowed = SimpleNamespace(id=5, bot=False, can_read=True)
    guild = SimpleNamespace(id=1)
    denied = SimpleNamespace(id=6, bot=False, can_read=False, guild=guild)
    text = Mock(spec=discord.TextChannel)
    text.permissions_for.side_effect = lambda member: SimpleNamespace(view_channel=member.can_read)
    guild.get_channel = Mock(return_value=text)
    voice = SimpleNamespace(id=10, guild=guild, members=[allowed])
    monkeypatch.setattr(session, "channel_for", lambda _: voice)
    monkeypatch.setattr(session, "reconcile", AsyncMock())
    client = Mock()
    speech = SpeechRequest(session.room, "derf", "trace", 100, text_channel_id=99)
    assert session.start_playback(client, object(), speech, after=lambda _: None)

    voice.members.append(denied)
    asyncio.run(session.on_voice_state_update(denied, SimpleNamespace(channel=None), SimpleNamespace(channel=voice)))
    client.stop.assert_called_once()
    assert not session.start_playback(client, object(), speech, after=lambda _: None)
    client.play.assert_called_once()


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


@pytest.fixture
def isolated_memory_db(tmp_path, monkeypatch):
    db_path = str(tmp_path / "chat.db")
    monkeypatch.setattr(config, "CHAT_HISTORY_DB", db_path)
    return db_path


def test_voice_pipeline_default_memory_off_is_stateless(monkeypatch, isolated_memory_db):
    from bot.pipelines import unified

    ask = AsyncMock(return_value="answer")
    ctx = unified.RequestContext(
        "trace",
        guild_id=ROOM.guild_id,
        channel_id=ROOM.channel_id,
        user_id=42,
        source="voice",
        persona="derf",
    )

    asyncio.run(
        unified.run_unified_response_pipeline(
            bot_instance=SimpleNamespace(
                persona="derf", llm=SimpleNamespace(get_response=ask)
            ),
            send=AsyncMock(),
            prompt_text="prompt",
            unique_id="id",
            summarizer_queue_name="summary",
            audio_queue_name="audio",
            ctx=ctx,
            echo_prompt_to_chat=False,
        )
    )

    ask.assert_awaited_once_with("prompt")


@pytest.mark.parametrize(
    "mode, user_id, scope_text",
    [
        ("room", 42, f"voice:derf:room:{ROOM.guild_id}:{ROOM.channel_id}"),
        ("user", 42, f"voice:derf:user:{ROOM.guild_id}:{ROOM.channel_id}:42"),
    ],
)
def test_voice_pipeline_passes_scoped_memory(
    monkeypatch, isolated_memory_db, mode, user_id, scope_text
):
    from bot.pipelines import unified

    memory.set_voice_mode("derf", ROOM.guild_id, ROOM.channel_id, mode)
    ask = AsyncMock(return_value="answer")
    ctx = unified.RequestContext(
        "trace",
        guild_id=ROOM.guild_id,
        channel_id=ROOM.channel_id,
        user_id=user_id,
        source="voice",
        persona="derf",
    )

    asyncio.run(
        unified.run_unified_response_pipeline(
            bot_instance=SimpleNamespace(
                persona="derf", llm=SimpleNamespace(get_response=ask)
            ),
            send=AsyncMock(),
            prompt_text="prompt",
            unique_id="id",
            summarizer_queue_name="summary",
            audio_queue_name="audio",
            ctx=ctx,
            echo_prompt_to_chat=False,
        )
    )

    ask.assert_awaited_once_with(
        "prompt",
        conversation_id=sha256(scope_text.encode()).hexdigest(),
        turn_id="id",
        guild_id=ROOM.guild_id,
        channel_id=ROOM.channel_id,
        user_id=user_id,
        source="voice",
    )


def test_voice_user_memory_mode_separates_speakers(monkeypatch, isolated_memory_db):
    from bot.pipelines import unified

    memory.set_voice_mode("derf", ROOM.guild_id, ROOM.channel_id, "user")
    ask = AsyncMock(return_value="answer")
    bot = SimpleNamespace(persona="derf", llm=SimpleNamespace(get_response=ask))

    async def scenario():
        for user_id in (42, 43):
            ctx = unified.RequestContext(
                "trace",
                guild_id=ROOM.guild_id,
                channel_id=ROOM.channel_id,
                user_id=user_id,
                source="voice",
                persona="derf",
            )
            await unified.run_unified_response_pipeline(
                bot_instance=bot,
                send=AsyncMock(),
                prompt_text="prompt",
                unique_id=f"id-{user_id}",
                summarizer_queue_name="summary",
                audio_queue_name="audio",
                ctx=ctx,
                echo_prompt_to_chat=False,
            )

    asyncio.run(scenario())
    ids = [call.kwargs["conversation_id"] for call in ask.await_args_list]
    assert ids == [
        sha256(f"voice:derf:user:{ROOM.guild_id}:{ROOM.channel_id}:42".encode()).hexdigest(),
        sha256(f"voice:derf:user:{ROOM.guild_id}:{ROOM.channel_id}:43".encode()).hexdigest(),
    ]
    assert ids[0] != ids[1]
    assert [call.kwargs["user_id"] for call in ask.await_args_list] == [42, 43]


def test_nic_speech_cap_can_cut_at_word_boundary():
    from bot.pipelines import unified

    speech = SpeechRequest(ROOM, "nic", "trace", 100)
    spoken = unified._spoken_response("word " * 100, speech)

    assert 0 < len(spoken) <= unified.NIC_VOICE_MAX_CHARS
    assert spoken.split() == ["word"] * len(spoken.split())


@pytest.mark.parametrize("channel_id,expired,chat_guild", [(10, False, 1), (10, True, 1), (20, False, 1), (10, False, 2)])
def test_voice_response_uses_its_original_room_and_timestamp(monkeypatch, channel_id, expired, chat_guild):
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
    expires_at_us = 100 + voice_jobs.VOICE_SPEECH_MAX_AGE_US
    monkeypatch.setattr(voice_jobs, "voice_time_us", lambda: expires_at_us if expired else 200)
    redis = SimpleNamespace(
        lindex=AsyncMock(return_value=None),
        blmove=AsyncMock(side_effect=[json.dumps(data), asyncio.CancelledError()]),
        get=AsyncMock(return_value=None),
        set=AsyncMock(return_value=True),
        eval=AsyncMock(return_value=1),
    )
    run_pipeline = AsyncMock()
    monkeypatch.setattr(processor, "async_redis_client", redis)
    monkeypatch.setattr(processor, "run_unified_response_pipeline", run_pipeline)
    bot = SimpleNamespace(
        persona="derf",
        statemanager=None,
        voice_session=SimpleNamespace(room=ROOM, has_listeners=lambda _: True),
        get_channel=lambda _: SimpleNamespace(guild=SimpleNamespace(id=chat_guild), send=AsyncMock()),
    )

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(processor.monitor_derf_response_queue(bot))

    if channel_id == ROOM.channel_id and chat_guild == ROOM.guild_id:
        speech = run_pipeline.await_args.kwargs["ctx"].speech
        if expired:
            assert speech is None
        else:
            assert speech == SpeechRequest(ROOM, "derf", "trace", 100, expires_at_us)
    else:
        run_pipeline.assert_not_awaited()


@pytest.fixture
def voice_reply(monkeypatch):
    from bot.pipelines import unified
    from bot.workers import voice_queue_processor as processor

    checkpoints = {}

    async def save(key, value, *, ex):
        checkpoints[key] = value

    redis = SimpleNamespace(get=AsyncMock(side_effect=checkpoints.get), set=AsyncMock(side_effect=save))
    claim = SimpleNamespace(redis=redis, name="voice", settle=AsyncMock())
    send, ask, push = AsyncMock(), AsyncMock(), AsyncMock()
    bot = SimpleNamespace(
        persona="derf",
        statemanager=None,
        llm=SimpleNamespace(get_response=ask),
        voice_session=SimpleNamespace(room=ROOM, has_listeners=lambda _: True),
        get_channel=lambda _: SimpleNamespace(guild=SimpleNamespace(id=1), send=send),
    )
    monkeypatch.setattr(processor, "ECHO_PROMPT_TO_CHAT", False)
    monkeypatch.setattr(unified, "_redis_lpush", push)

    async def process(raw):
        await processor._process_response(claim, raw, bot, "summary")
        return claim.settle.await_args.args

    return SimpleNamespace(
        send=send, ask=ask, push=push, process=process, checkpoints=checkpoints, processor=processor
    )


def test_blank_model_reply_is_retried_before_delivery(voice_reply):
    reply = voice_reply
    reply.ask.side_effect = ["", "answer"]
    raw = json.dumps({"unique_id": "id", "message": "prompt"})
    original, queue, retry = asyncio.run(reply.process(raw))
    assert (original, queue, json.loads(retry)["attempt"]) == (raw, "voice", 2)
    assert not reply.checkpoints
    reply.send.assert_not_awaited()
    reply.push.assert_not_awaited()

    assert asyncio.run(reply.process(retry)) == (retry,)
    assert asyncio.run(reply.process(raw)) == (raw,)
    assert reply.ask.await_count == 2
    reply.send.assert_awaited_once()
    assert reply.send.await_args.args == ("answer",)
    reply.push.assert_awaited_once()
    assert json.loads(reply.push.await_args.args[1])["text"] == "answer"


def test_repeated_empty_replies_are_dead_lettered(voice_reply):
    reply = voice_reply
    reply.ask.side_effect = [None, "", " \t\n"]
    raw = json.dumps({"unique_id": "id", "message": "prompt"})
    for attempt in range(1, reply.processor.MAX_PIPELINE_ATTEMPTS + 1):
        original, destination, payload = asyncio.run(reply.process(raw))
        assert original == raw
        if attempt < reply.processor.MAX_PIPELINE_ATTEMPTS:
            assert destination == "voice"
            raw = payload
    assert destination == reply.processor.VOICE_RESPONSE_DEAD_QUEUE
    assert json.loads(payload)["dead_reason"] == "pipeline_error:EmptyModelResponse"
    assert reply.ask.await_count == reply.processor.MAX_PIPELINE_ATTEMPTS
    assert not reply.checkpoints
    reply.send.assert_not_awaited()
    reply.push.assert_not_awaited()


def test_blank_legacy_checkpoint_regenerates_without_repeating_prompt(voice_reply, monkeypatch):
    reply = voice_reply
    monkeypatch.setattr(reply.processor, "ECHO_PROMPT_TO_CHAT", True)
    reply.ask.return_value = "answer"
    reply.send.side_effect = [None, ConnectionError("retry chat"), None]
    raw = json.dumps({
        "unique_id": "id", "message": "prompt", "llm_response": "", "chat_sent": True,
        "final_for_voice": "",
    })
    _, _, retry = asyncio.run(reply.process(raw))
    assert asyncio.run(reply.process(retry)) == (retry,)
    reply.ask.assert_awaited_once()
    assert [call.args[0] for call in reply.send.await_args_list] == ["prompt", "answer", "answer"]
    assert reply.send.await_args_list[1] == reply.send.await_args_list[2]
    reply.push.assert_awaited_once()


@pytest.mark.parametrize("restart", [False, True])
def test_voice_response_resumes_from_its_last_discord_chunk(monkeypatch, restart):
    from bot.pipelines import unified
    from bot.workers import voice_queue_processor as processor

    raw = json.dumps({"unique_id": "id", "message": "prompt"})
    checkpoints = {}
    delivered = {}
    sends = []
    fail_on_last_chunk = True

    async def save(key, value, *, ex):
        checkpoints[key] = value

    async def send(text, *, nonce):
        nonlocal fail_on_last_chunk
        sends.append((text, nonce))
        delivered.setdefault(nonce, text)
        if text == "tail" and fail_on_last_chunk:
            fail_on_last_chunk = False
            if restart:
                raise asyncio.CancelledError
            raise ConnectionError("Discord accepted the message but its reply was lost")

    response = "a" * 2000 + "tail"
    llm = AsyncMock(return_value=response)
    bot = SimpleNamespace(
        persona="derf",
        statemanager=None,
        llm=SimpleNamespace(get_response=llm),
        voice_session=SimpleNamespace(room=ROOM, has_listeners=lambda _: False),
        get_channel=lambda _: SimpleNamespace(guild=SimpleNamespace(id=1), send=send),
    )
    redis = SimpleNamespace(get=AsyncMock(side_effect=checkpoints.get), set=AsyncMock(side_effect=save))
    claim = SimpleNamespace(redis=redis, name="voice", settle=AsyncMock())
    monkeypatch.setattr(processor, "ECHO_PROMPT_TO_CHAT", True)
    monkeypatch.setattr(unified, "summarize_if_needed", AsyncMock(return_value=response))

    async def scenario():
        if restart:
            with pytest.raises(asyncio.CancelledError):
                await processor._process_response(claim, raw, bot, "summary")
            claim.settle.assert_not_awaited()
            retry = raw
        else:
            await processor._process_response(claim, raw, bot, "summary")
            original, queue, retry = claim.settle.await_args.args
            assert (original, queue, json.loads(retry)["attempt"]) == (raw, "voice", 2)

        await processor._process_response(claim, retry, bot, "summary")
        claim.settle.assert_awaited_with(retry)
        # A duplicate delivery after completion should only acknowledge the claim.
        await processor._process_response(claim, raw, bot, "summary")
        claim.settle.assert_awaited_with(raw)

    asyncio.run(scenario())

    llm.assert_awaited_once_with("prompt")
    assert [text for text, _ in sends] == ["prompt", "a" * 2000, "tail", "tail"]
    assert sends[-1] == sends[-2]
    assert list(delivered.values()) == ["prompt", "a" * 2000, "tail"]


@pytest.mark.parametrize("raw", ["[]", '{"unique_id":"id","message":"hi","attempt":"broken"}'])
def test_invalid_voice_response_is_settled_to_dead_letters(raw):
    from bot.workers import voice_queue_processor as processor

    queue = SimpleNamespace(name="voice", settle=AsyncMock())
    bot = SimpleNamespace(voice_session=SimpleNamespace(room=ROOM))
    asyncio.run(processor._process_response(queue, raw, bot, "summary"))

    claimed, destination, payload = queue.settle.await_args.args
    assert claimed == raw
    assert destination == processor.VOICE_RESPONSE_DEAD_QUEUE
    assert json.loads(payload)["dead_reason"] == "invalid_job"
