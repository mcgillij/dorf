"""Exercise the real Lua handoffs against a disposable Redis 8 server."""
import asyncio
import os

import pytest
from redis.asyncio import Redis

from bot.workers.process_response_worker import _publish_result
from bot.workers.speech_queue import SpeechQueue

PORT = os.getenv("DORF_TEST_REDIS_PORT")
pytestmark = pytest.mark.skipif(not PORT, reason="run via scripts/run-redis-tests.sh")


def test_recovered_claim_publishes_once_even_if_ack_is_lost():
    async def scenario():
        async with Redis(host="127.0.0.1", port=int(PORT), decode_responses=True) as db:
            queue = SpeechQueue(db, "test_jobs", "test")
            await db.lpush(queue.name, "first", "second")
            assert await queue.receive() == ("first", False)
            recovered = SpeechQueue(db, queue.name, queue.stage)
            assert await recovered.receive() == ("first", True)

            async def publish():
                await _publish_result(recovered, "first", "result", "ok", 60, marker="done", pet_audio="audio")

            await asyncio.gather(publish(), publish())
            assert await db.get("result") == "ok"
            assert 0 < await db.ttl("result") <= 60
            assert 0 < await db.ttl("done") <= 60
            assert await db.llen("pet_tts_queue") == 1
            assert await recovered.receive() == ("second", False)
            await recovered.settle("second", "destination", "payload", marker="settled")
            await recovered.settle("second", "destination", "payload", marker="settled")
            assert await db.lrange("destination", 0, -1) == ["payload"]
            assert await db.llen(queue.inflight) == 0
            assert await db.llen(queue.name) == 0

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_whisper_routes_expire_from_capture_and_dead_letters_are_bounded(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    import whisper_worker as worker

    async def scenario():
        async with Redis(host="127.0.0.1", port=int(PORT), decode_responses=True) as db:
            await db.set("lease", "mine", ex=30)
            seconds, micros = await db.time()
            now_us = seconds * 1_000_000 + micros

            async def dispatch(trace, persona, age_seconds):
                await db.lpush("claims", trace)
                return await db.eval(
                    worker._DISPATCH_LUA, 7, "claims", "replies", f"done:{trace}",
                    "pending", "session", "captured", "lease", trace, trace,
                    persona, 60, 86400, "mine", now_us - age_seconds * 1_000_000,
                )

            assert await dispatch("expired", "derf", 65) == 1
            assert not await db.exists("session")
            assert await dispatch("recent", "nic", 15) == 1
            assert await dispatch("older", "derf", 20) == 1
            assert await dispatch("recent", "nic", 0) == 2
            assert await db.get("session") == "nic"
            assert await db.get("captured") == str(now_us - 15_000_000)
            assert 40_000 < await db.pttl("session") <= 45_000
            assert 40_000 < await db.pttl("captured") <= 45_000
            assert await db.llen("replies") == 3
            for i in range(3):
                await db.lpush("claims", str(i))
                assert await db.eval(
                    worker._MOVE_JOB_LUA, 3, "claims", "dead", "lease", i, i, "mine", 2
                ) == 1
            assert await db.lrange("dead", 0, -1) == ["2", "1"]
            assert not await db.exists("claims")

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_expired_mobile_work_cannot_poison_new_replay(tmp_path, monkeypatch):
    import json
    import time
    from pathlib import Path
    from bot.workers import process_response_worker as worker

    monkeypatch.setenv("AUDIO_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(worker, "synthesize", lambda text, voice, path: Path(path).write_bytes(b"audio"))

    async def scenario():
        async with Redis(host="127.0.0.1", port=int(PORT), decode_responses=True) as db:
            queue = SpeechQueue(db, "replay", "speech")
            await db.set("pet_tts_requested:race", "new", ex=600)
            expired = {"unique_id": "race", "response": "hello", "expires_at": 0}
            for job in (expired, dict(expired, attempt="old"), dict(expired, attempt="new", expires_at=time.time()+600)):
                await db.lpush(queue.name, json.dumps(job))
            for _ in range(2):
                raw, _ = await queue.receive()
                await worker._serve_pet_tts(queue, raw)
                assert not await db.exists("pet_tts:race")
            raw, _ = await queue.receive()
            await worker._serve_pet_tts(queue, raw)
            assert Path(await db.get("pet_tts:race")).read_bytes() == b"audio"
            assert 0 < await db.ttl("pet_tts:race") <= 600
            assert not await db.exists(queue.inflight, queue.name)

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_interrupted_invalid_settlement_then_good_and_blank_replies(monkeypatch):
    import json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from bot.workers import process_response_worker as worker

    async def scenario():
        async with Redis(host="127.0.0.1", port=int(PORT), decode_responses=True) as db:
            queue = SpeechQueue(db, "broken_and_valid", "text_response")
            bot = SimpleNamespace(llm=SimpleNamespace(get_response=AsyncMock(side_effect=["answer", "  "])))
            jobs = [dict(unique_id=uid, source="android", message="hello") for uid in ("bad", "good", "blank")]
            jobs[0]["context"] = {"question": "incomplete"}
            await db.lpush(queue.name, *map(json.dumps, jobs))
            raw, _ = await queue.receive()
            with monkeypatch.context() as patch:
                patch.setattr(queue, "settle", AsyncMock(side_effect=ConnectionError("offline")))
                with pytest.raises(ConnectionError):
                    await worker._answer_request(queue, raw, "response", bot)
            assert await queue.receive() == (raw, True)
            await worker._answer_request(queue, raw, "response", bot)
            assert await db.llen(worker.VOICE_RESPONSE_DEAD_QUEUE) == 1
            for expected in ("answer", ""):
                raw, _ = await queue.receive()
                await worker._answer_request(queue, raw, "response", bot)
                key = "pet_result:" + json.loads(raw)["unique_id"]
                assert json.loads(await db.get(key))["response"] == expected
                assert 0 < await db.ttl(key) <= 3600
            assert not await db.exists(queue.inflight, queue.name)

    asyncio.run(asyncio.wait_for(scenario(), 5))
