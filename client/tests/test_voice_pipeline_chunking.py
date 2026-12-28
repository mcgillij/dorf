import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot import voice_jobs
from bot.pipelines import unified
from bot.voice_jobs import PlaybackJob, SpeechRequest, TTSJob, VoiceRoom

ROOM = VoiceRoom(1, 10)


def _speech(persona="derf", **kwargs):
    return SpeechRequest(ROOM, persona, "trace", 100, **kwargs)


def _long_sentences(count=3):
    return " ".join(
        f"Sentence {i} begins with details "
        + "and continues with more words " * 4
        + "then stops."
        for i in range(1, count + 1)
    )


def _ctx(speech):
    return unified.RequestContext(
        "trace",
        guild_id=ROOM.guild_id,
        channel_id=ROOM.channel_id,
        user_id=42,
        source="voice",
        persona=speech.persona,
        speech=speech,
    )


def _decoded_jobs(push):
    return [
        TTSJob.decode(call.args[1], room=ROOM, persona="derf")
        for call in push.await_args_list
    ]


def test_split_speech_chunks_keeps_sentence_order_and_bounds():
    text = _long_sentences(4)
    chunks = unified.split_speech_chunks(text)

    assert len(chunks) == 4
    assert " ".join(chunks) == " ".join(text.split())
    assert all(0 < len(chunk) <= unified.SPEECH_CHUNK_HARD_MAX_CHARS for chunk in chunks)
    for index, chunk in enumerate(chunks, start=1):
        assert f"Sentence {index} begins with details" in chunk


@pytest.mark.parametrize(
    "text",
    [
        ("This is a long sentence without sentence punctuation " + "with extra words " * 80).strip(),
        "x" * 850,
    ],
)
def test_split_speech_chunks_long_text_never_drops_content(text):
    chunks = unified.split_speech_chunks(text)

    assert len(chunks) > 1
    assert all(0 < len(chunk) <= unified.SPEECH_CHUNK_HARD_MAX_CHARS for chunk in chunks)
    assert "".join("".join(chunks).split()) == "".join(text.split())


def test_split_speech_chunks_handles_abbreviations_urls_and_blank_text():
    text = (
        "Dr. Smith met Mrs. Jones at 5 p.m. while reading "
        "https://example.com/a/b?x=1&y=2 today. Then they went home."
    )
    normalized = " ".join(text.split())
    assert unified._split_sentences(normalized) == [
        "Dr. Smith met Mrs. Jones at 5 p.m. while reading "
        "https://example.com/a/b?x=1&y=2 today.",
        "Then they went home.",
    ]

    chunks = unified.split_speech_chunks(text)
    assert any("https://example.com/a/b?x=1&y=2" in chunk for chunk in chunks)
    assert " ".join(chunks) == normalized

    narrow = unified.split_speech_chunks(text, max_chars=60)
    assert all(0 < len(chunk) <= 60 for chunk in narrow)
    assert any("https://example.com/a/b?x=1&y=2" in chunk for chunk in narrow)
    assert "".join("".join(narrow).split()) == "".join(text.split())
    assert not any(chunk.endswith(("Dr.", "Mrs.", "p.m.")) for chunk in narrow)

    assert unified.split_speech_chunks(" \n\t ") == []


def test_spoken_response_respects_nic_cap_and_persona_max_chars(monkeypatch):
    nic = _speech("nic")
    nic_text = "This is a sentence that keeps going. " * 20
    nic_spoken = unified._spoken_response(nic_text, nic)
    assert 0 < len(nic_spoken) <= unified.NIC_VOICE_MAX_CHARS
    nic_chunks = unified.split_speech_chunks(nic_spoken)
    assert " ".join(nic_chunks) == " ".join(nic_spoken.split())
    assert all(len(chunk) <= unified.SPEECH_CHUNK_HARD_MAX_CHARS for chunk in nic_chunks)

    monkeypatch.setattr(
        unified.personas,
        "get_persona",
        lambda name: SimpleNamespace(max_spoken_chars=70),
    )
    derf = _speech("derf")
    capped = unified._spoken_response(
        "One short sentence. " + "Another long sentence with many words in it. " * 4,
        derf,
    )
    assert 0 < len(capped) <= 70
    capped_chunks = unified.split_speech_chunks(capped)
    assert " ".join(capped_chunks) == " ".join(capped.split())


def test_enqueue_tts_orders_messages_and_skips_blank_chunks(monkeypatch):
    push = AsyncMock()
    monkeypatch.setattr(unified, "_redis_lpush", push)
    speech = _speech()

    asyncio.run(
        unified.enqueue_tts(
            audio_queue_name="audio",
            unique_id="id",
            messages=["one", "  \n", "two", "three"],
            speech=speech,
        )
    )

    jobs = _decoded_jobs(push)
    assert [job.line_number for job in jobs] == [1, 2, 3]
    assert [job.text for job in jobs] == ["one", "two", "three"]
    assert all(call.args[0] == "audio" for call in push.await_args_list)


def test_voice_pipeline_enqueues_ordered_chunk_jobs(monkeypatch):
    response = _long_sentences(3)
    speech = _speech()
    ask = AsyncMock(return_value=response)
    send = AsyncMock()
    push = AsyncMock()
    monkeypatch.setattr(unified, "_redis_lpush", push)
    progress = {}

    asyncio.run(
        unified.run_unified_response_pipeline(
            bot_instance=SimpleNamespace(llm=SimpleNamespace(get_response=ask)),
            send=send,
            prompt_text="prompt",
            unique_id="id",
            summarizer_queue_name="summary",
            audio_queue_name="audio",
            ctx=_ctx(speech),
            echo_prompt_to_chat=False,
            progress=progress,
        )
    )

    expected = unified.split_speech_chunks(unified._spoken_response(response, speech))
    assert len(expected) >= 2
    jobs = _decoded_jobs(push)
    assert [job.line_number for job in jobs] == list(range(1, len(expected) + 1))
    assert [job.text for job in jobs] == expected
    assert all(job.unique_id == "id" and job.speech == speech for job in jobs)
    assert all(call.args[0] == "audio" for call in push.await_args_list)
    assert progress["tts_enqueued"] is True
    ask.assert_awaited_once()


def test_pipeline_partial_enqueue_resumes_without_duplicate_chunks(monkeypatch):
    response = _long_sentences(3)
    speech = _speech()
    ask = AsyncMock(return_value=response)
    send = AsyncMock()
    successful = []
    fail_line_two = [True]
    saved = {}

    async def push(queue, payload):
        job = TTSJob.decode(payload, room=ROOM, persona="derf")
        if job.line_number == 2 and fail_line_two[0]:
            fail_line_two[0] = False
            raise ConnectionError("redis blip")
        successful.append(job)

    monkeypatch.setattr(unified, "_redis_lpush", push)
    bot = SimpleNamespace(llm=SimpleNamespace(get_response=ask))

    def run(progress):
        async def save_progress():
            saved["json"] = json.dumps(progress)

        return asyncio.run(
            unified.run_unified_response_pipeline(
                bot_instance=bot,
                send=send,
                prompt_text="prompt",
                unique_id="id",
                summarizer_queue_name="summary",
                audio_queue_name="audio",
                ctx=_ctx(speech),
                echo_prompt_to_chat=False,
                progress=progress,
                save_progress=save_progress,
            )
        )

    with pytest.raises(ConnectionError):
        run({})
    assert [job.line_number for job in successful] == [1]
    first_checkpoint = json.loads(saved["json"])
    assert first_checkpoint["tts_enqueued_chunks"] == 1
    assert not first_checkpoint.get("tts_enqueued")

    resumed = json.loads(saved["json"])
    run(resumed)
    assert [job.line_number for job in successful] == [1, 2, 3]
    assert resumed["tts_enqueued"] is True
    assert [job.text for job in successful] == unified.split_speech_chunks(
        unified._spoken_response(response, speech)
    )

    completed = json.loads(saved["json"])
    run(completed)
    assert [job.line_number for job in successful] == [1, 2, 3]
    ask.assert_awaited_once()


def test_deliver_existing_response_chunks_tts_jobs(monkeypatch):
    response = _long_sentences(3)
    speech = _speech()
    send = AsyncMock()
    push = AsyncMock()
    monkeypatch.setattr(unified, "_redis_lpush", push)
    ctx = unified.RequestContext(
        "trace",
        guild_id=ROOM.guild_id,
        channel_id=ROOM.channel_id,
        user_id=42,
        source="text",
        persona="derf",
        speech=speech,
    )

    asyncio.run(
        unified.deliver_existing_response(
            send=send,
            response_text=response,
            unique_id="id",
            summarizer_queue_name="summary",
            audio_queue_name="audio",
            ctx=ctx,
        )
    )

    expected = unified.split_speech_chunks(unified._spoken_response(response, speech))
    assert len(expected) >= 2
    assert [call.args[0] for call in send.await_args_list] == [response]
    jobs = _decoded_jobs(push)
    assert [job.line_number for job in jobs] == list(range(1, len(expected) + 1))
    assert [job.text for job in jobs] == expected
    assert all(job.speech == speech for job in jobs)


class RecordingAudioQueue:
    def __init__(self):
        self.redis = SimpleNamespace(exists=AsyncMock(return_value=False))
        self.settled = []
        self.dead = []

    async def settle(self, raw, destination=None, payload="", **kwargs):
        self.settled.append((raw, destination, payload, kwargs))

    async def dead_letter(self, raw, reason, job=None, extra=None):
        self.dead.append((raw, reason))


def test_audio_worker_synthesizes_next_chunks_while_first_chunk_plays(
    monkeypatch, tmp_path
):
    from bot.workers import audio_worker, playback_worker

    speech = _speech()
    jobs = [TTSJob("id", line, f"chunk {line}", speech) for line in (1, 2, 3)]
    queue = RecordingAudioQueue()
    synthesized = []

    def fake_synthesize_opus(text, voice, opus_path):
        synthesized.append(text)
        with open(opus_path, "wb") as output:
            output.write(b"opus")

    monkeypatch.setattr(audio_worker, "_synthesize_opus", fake_synthesize_opus)
    monkeypatch.setattr(audio_worker, "stop_requested", AsyncMock(return_value=False))
    session = SimpleNamespace(
        room=ROOM,
        has_listeners=lambda _: True,
        speech_cancelled=lambda _: False,
    )
    audio_bot = SimpleNamespace(persona="derf", voice_session=session, statemanager=None)

    async def scenario():
        await audio_worker._process_audio_job(
            queue, jobs[0].encode(), audio_bot, "voice", str(tmp_path), "audio", "playback"
        )
        _, destination, payload, _ = queue.settled[0]
        assert destination == "playback"
        first_playback = PlaybackJob.decode(payload, room=ROOM, persona="derf")
        assert first_playback.line_number == 1

        room_playback = SimpleNamespace(turn=asyncio.Lock())
        playback_bot = SimpleNamespace(
            persona="derf",
            voice_session=SimpleNamespace(room_playback=room_playback),
        )
        started = asyncio.Event()
        release = asyncio.Event()

        async def blocked_play_in_room(bot_instance, playback_job):
            started.set()
            await release.wait()
            return True

        monkeypatch.setattr(playback_worker, "_play_in_room", blocked_play_in_room)
        playing = asyncio.create_task(
            playback_worker._play_item(playback_bot, first_playback)
        )
        await asyncio.wait_for(started.wait(), timeout=1)
        assert room_playback.turn.locked()

        # The audio worker is not blocked by the active playback turn and
        # queues later chunks while the first is still playing.
        for job in jobs[1:]:
            await audio_worker._process_audio_job(
                queue, job.encode(), audio_bot, "voice", str(tmp_path), "audio", "playback"
            )
        playback_jobs = [
            PlaybackJob.decode(entry[2], room=ROOM, persona="derf")
            for entry in queue.settled
            if entry[1] == "playback"
        ]
        assert [job.line_number for job in playback_jobs] == [1, 2, 3]
        assert synthesized == ["chunk 1", "chunk 2", "chunk 3"]
        assert not playing.done()

        release.set()
        assert await playing is True

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["stopped", "expired"])
def test_audio_worker_stop_or_expiry_cancels_remaining_chunks(
    monkeypatch, tmp_path, mode
):
    from bot.workers import audio_worker

    speech = SpeechRequest(ROOM, "derf", "trace", 100, expires_at_us=1_000_000)
    jobs = [TTSJob("id", line, f"chunk {line}", speech) for line in (1, 2, 3)]
    queue = RecordingAudioQueue()
    synthesized = []

    def fake_synthesize_opus(text, voice, opus_path):
        synthesized.append(text)
        with open(opus_path, "wb") as output:
            output.write(b"opus")

    monkeypatch.setattr(audio_worker, "_synthesize_opus", fake_synthesize_opus)
    stop_calls = [0]

    async def stop_requested(_speech):
        stop_calls[0] += 1
        return mode == "stopped" and stop_calls[0] > 2

    monkeypatch.setattr(audio_worker, "stop_requested", stop_requested)
    clock = [100]
    monkeypatch.setattr(voice_jobs, "voice_time_us", lambda: clock[0])
    session = SimpleNamespace(
        room=ROOM,
        has_listeners=lambda _: True,
        speech_cancelled=lambda _: False,
    )
    bot = SimpleNamespace(persona="derf", voice_session=session, statemanager=None)

    async def scenario():
        await audio_worker._process_audio_job(
            queue, jobs[0].encode(), bot, "voice", str(tmp_path), "audio", "playback"
        )
        if mode == "expired":
            clock[0] = speech.expires_at_us + 1
        for job in jobs[1:]:
            await audio_worker._process_audio_job(
                queue, job.encode(), bot, "voice", str(tmp_path), "audio", "playback"
            )

    asyncio.run(scenario())

    playback_jobs = [
        PlaybackJob.decode(entry[2], room=ROOM, persona="derf")
        for entry in queue.settled
        if entry[1] == "playback"
    ]
    assert [job.line_number for job in playback_jobs] == [1]
    assert synthesized == ["chunk 1"]
    dropped = [entry for entry in queue.settled if entry[1] is None]
    assert len(dropped) == 2
    assert len(list(tmp_path.glob("*.opus"))) == 1
