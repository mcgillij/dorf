"""Exercise response-worker cancel checks against a disposable Redis server."""
import asyncio
import json
import os
import time
from types import SimpleNamespace

import pytest
from redis.asyncio import Redis

from bot.workers import process_response_worker as worker
from bot.workers.speech_queue import SpeechQueue

PORT = os.getenv("DORF_TEST_REDIS_PORT")
pytestmark = pytest.mark.skipif(not PORT, reason="run via scripts/run-redis-tests.sh")


def test_cancel_marker_blocks_result_and_speech_publication(monkeypatch):
    async def scenario():
        async with Redis(host="127.0.0.1", port=int(PORT), decode_responses=True) as db:
            await db.flushdb()
            queue = SpeechQueue(db, "response_queue", "text_response")
            raw = json.dumps({"unique_id": "cancel-job", "message": "hi", "source": "android"})
            await db.lpush(queue.name, raw)
            got, _ = await queue.receive()
            assert got == raw
            await db.set("request_cancel:cancel-job", "1", ex=60)
            published = await worker._publish_result(
                queue, raw, "pet_result:cancel-job", "answer", 60
            )
            assert published == 0
            assert not await db.exists("pet_result:cancel-job")
            assert not await db.llen(queue.inflight)
            assert await db.exists("request_cancel:cancel-job")

            await db.set("pet_tts_requested:cancel-job", "attempt", ex=60)
            await db.lpush(
                "pet_tts_queue",
                json.dumps({
                    "unique_id": "cancel-job",
                    "response": "answer",
                    "expires_at": time.time() + 60,
                    "attempt": "attempt",
                }),
            )
            audio = SpeechQueue(db, "pet_tts_queue", "pet_tts")
            speech_raw, _ = await audio.receive()
            published = await db.eval(
                worker._PUBLISH_SPEECH,
                3,
                audio.inflight,
                "pet_tts:cancel-job",
                "pet_tts_requested:cancel-job",
                speech_raw,
                "/tmp/unused.wav",
                60,
                "attempt",
            )
            assert published == 0
            assert not await db.exists("pet_tts:cancel-job")
            assert not await db.llen(audio.inflight)
            await db.flushdb()

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_worker_cancel_before_model_settles_and_cleans_marker(monkeypatch):
    async def scenario():
        async with Redis(host="127.0.0.1", port=int(PORT), decode_responses=True) as db:
            await db.flushdb()
            await db.lpush(
                "response_queue",
                json.dumps({"unique_id": "cancel-real", "message": "hi", "source": "godot"}),
            )
            queue = SpeechQueue(db, "response_queue", "text_response")
            raw, _ = await queue.receive()
            await db.set("request_cancel:cancel-real", "1", ex=60)
            bot = SimpleNamespace(
                llm=SimpleNamespace(get_response=monkeypatch_async_raises()),
                persona="derf",
            )
            await worker._answer_request(queue, raw, "response", bot)
            assert not await db.llen(queue.inflight)
            assert not await db.exists("request_cancel:cancel-real")
            assert not await db.exists("pet_response:cancel-real")
            await db.flushdb()

    asyncio.run(asyncio.wait_for(scenario(), 5))


def monkeypatch_async_raises():
    async def fail(*args, **kwargs):
        raise AssertionError("model must not run after cancellation")

    return fail
