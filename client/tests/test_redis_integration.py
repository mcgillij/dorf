"""Exercise the real Lua handoffs against a disposable Redis 8 server."""
import asyncio
import os
import wave
from types import SimpleNamespace

import pytest
from redis import Redis as SyncRedis
from redis.asyncio import Redis

from bot import processing
from bot.workers import process_response_worker
from bot.workers.process_response_worker import _publish_result
from bot.workers.speech_queue import SpeechQueue

PORT = os.getenv("DORF_TEST_REDIS_PORT")
pytestmark = pytest.mark.skipif(not PORT, reason="run via scripts/run-redis-tests.sh")


def test_response_worker_readiness_is_removed_on_shutdown(monkeypatch):
    async def scenario():
        async with Redis(host="127.0.0.1", port=int(PORT), decode_responses=True) as db:
            monkeypatch.setattr(process_response_worker, "async_redis_client", db)
            ready = "worker_ready:test_ready"
            task = asyncio.create_task(process_response_worker.process_response_queue("test_ready", "response", None))
            try:
                async with asyncio.timeout(2):
                    while not await db.exists(ready):
                        await asyncio.sleep(0.01)
                assert 0 < await db.ttl(ready) <= 15
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            assert not await db.exists(ready)

    asyncio.run(scenario())


def test_concurrent_discord_submissions_are_bounded_without_orphaned_mention_maps(monkeypatch):
    with SyncRedis(host="127.0.0.1", port=int(PORT), decode_responses=True) as db:
        monkeypatch.setattr(processing, "redis_client", db)
        monkeypatch.setattr(processing, "_QUEUE_LIMIT", 3)
        ctx = SimpleNamespace(author=SimpleNamespace(id=42))

        async def submit():
            return await asyncio.gather(*(
                processing.queue_message_processing(ctx, "hello", "test_discord_admission") for _ in range(12)
            ))

        admitted = [uid for uid in asyncio.run(submit()) if uid]
        assert len(admitted) == db.llen("test_discord_admission") == 3
        assert set(db.scan_iter("mention_map:*")) == {f"mention_map:{uid}" for uid in admitted}
        db.delete("test_discord_admission", *(f"mention_map:{uid}" for uid in admitted))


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

    def synthesize(text, voice, path):
        with wave.open(path, "wb") as output:
            output.setparams((1, 2, 24000, 0, "NONE", ""))
            output.writeframes(b"\0\0")

    monkeypatch.setattr(worker, "synthesize", synthesize)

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
            assert worker._valid_wav(Path(await db.get("pet_tts:race")))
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


def test_source_queue_consumers_publish_results_stages_tts_and_legacy_jobs(monkeypatch):
    async def scenario():
        import json
        import time
        from unittest.mock import AsyncMock

        from bot import constants
        from bot.workers import process_response_worker as worker

        async with Redis(host="127.0.0.1", port=int(PORT), decode_responses=True) as db:
            monkeypatch.setattr(worker, "async_redis_client", db)
            monkeypatch.setattr(worker, "uses_tools", lambda _message: False)
            monkeypatch.setattr(worker, "model_tool_selection_enabled", lambda: False)
            queues = (
                constants.RESPONSE_QUEUE,
                constants.ANDROID_RESPONSE_QUEUE,
                constants.DESKTOP_RESPONSE_QUEUE,
                constants.PET_TTS_QUEUE,
            )
            for queue in queues:
                await db.delete(queue, f"{queue}:inflight")

            bot = SimpleNamespace(
                llm=SimpleNamespace(get_response=AsyncMock(return_value="source answer")),
                persona="derf",
            )
            tasks = [
                asyncio.create_task(worker.process_android_response_queue(bot)),
                asyncio.create_task(worker.process_desktop_response_queue(bot)),
                asyncio.create_task(
                    worker.process_response_queue(
                        constants.RESPONSE_QUEUE, constants.DERF_RESPONSE_KEY, bot
                    )
                ),
            ]
            try:
                for queue in (
                    constants.RESPONSE_QUEUE,
                    constants.ANDROID_RESPONSE_QUEUE,
                    constants.DESKTOP_RESPONSE_QUEUE,
                ):
                    async with asyncio.timeout(2):
                        while not await db.exists(f"worker_ready:{queue}"):
                            await asyncio.sleep(0.01)

                now = time.time()
                jobs = [
                    (constants.ANDROID_RESPONSE_QUEUE, "src-android", "android"),
                    (constants.DESKTOP_RESPONSE_QUEUE, "src-desktop", "godot"),
                    # Legacy pet jobs already on response_queue still drain.
                    (constants.RESPONSE_QUEUE, "src-legacy-phone", "android"),
                    (constants.RESPONSE_QUEUE, "src-legacy-pet", "godot"),
                ]
                for queue, uid, source in jobs:
                    await db.lpush(
                        queue,
                        json.dumps({
                            "unique_id": uid,
                            "message": "hello",
                            "source": source,
                            "queued_at": now,
                            "deadline": now + 120,
                        }),
                    )

                expected_keys = [
                    "pet_result:src-android",
                    "pet_response:src-desktop",
                    "pet_result:src-legacy-phone",
                    "pet_response:src-legacy-pet",
                ]
                async with asyncio.timeout(5):
                    while not all(
                        [await db.exists(key) for key in expected_keys]
                    ):
                        await asyncio.sleep(0.02)

                android_result = json.loads(await db.get("pet_result:src-android"))
                assert android_result == {
                    "response": "source answer",
                    "speech_on_demand": True,
                }
                legacy_phone = json.loads(await db.get("pet_result:src-legacy-phone"))
                assert legacy_phone["response"] == "source answer"
                assert await db.get("pet_response:src-desktop") == "source answer"
                assert await db.get("pet_response:src-legacy-pet") == "source answer"

                android_stage = json.loads(await db.get("request_stage:src-android"))
                assert android_stage["queue"] == constants.ANDROID_RESPONSE_QUEUE
                assert android_stage["stage"] == "ready"
                assert android_stage["source"] == "android"
                desktop_stage = json.loads(await db.get("request_stage:src-desktop"))
                assert desktop_stage["queue"] == constants.DESKTOP_RESPONSE_QUEUE
                assert desktop_stage["stage"] == "ready"
                assert desktop_stage["tts_status"] == "tts_queued"
                legacy_stage = json.loads(await db.get("request_stage:src-legacy-phone"))
                assert legacy_stage["queue"] == constants.RESPONSE_QUEUE
                assert legacy_stage["stage"] == "ready"

                audio_jobs = [
                    json.loads(item)
                    for item in await db.lrange(constants.PET_TTS_QUEUE, 0, -1)
                ]
                audio_ids = {job["unique_id"] for job in audio_jobs}
                assert {"src-desktop", "src-legacy-pet"} <= audio_ids
                assert "src-android" not in audio_ids
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                for uid in (
                    "src-android",
                    "src-desktop",
                    "src-legacy-phone",
                    "src-legacy-pet",
                ):
                    await db.delete(
                        f"pet_result:{uid}",
                        f"pet_response:{uid}",
                        f"request_stage:{uid}",
                        f"pet_stage:{uid}",
                        f"request_event:{uid}",
                        f"request_event_seq:{uid}",
                    )
                for queue in queues:
                    await db.delete(queue, f"{queue}:inflight")
                for queue in (
                    constants.RESPONSE_QUEUE,
                    constants.ANDROID_RESPONSE_QUEUE,
                    constants.DESKTOP_RESPONSE_QUEUE,
                ):
                    await db.delete(f"worker_ready:{queue}")

            for queue in (
                constants.RESPONSE_QUEUE,
                constants.ANDROID_RESPONSE_QUEUE,
                constants.DESKTOP_RESPONSE_QUEUE,
            ):
                assert not await db.exists(f"worker_ready:{queue}")

    asyncio.run(asyncio.wait_for(scenario(), 15))


def test_real_redis_generated_media_key_registration(tmp_path, monkeypatch):
    from bot import constants, media

    monkeypatch.setenv("API_MEDIA_DIR", str(tmp_path / "api-media"))
    with SyncRedis(host="127.0.0.1", port=int(PORT), decode_responses=True) as db:
        monkeypatch.setattr(media, "redis_client", db)
        payload = b"GIF89a\x01\x00\x01\x00\x00\x00\x00;"
        descriptor = media.register_media_bytes(
            payload,
            mime="image/gif",
            width=1,
            height=1,
            request_id="realmedia1",
            source="android",
        )
        media_id = descriptor["id"]
        assert descriptor["url"] == f"/api/media/{media_id}"
        key = f"{constants.MEDIA_KEY_PREFIX}:{media_id}"
        assert db.get(key) is not None
        assert 0 < db.ttl(key) <= constants.MEDIA_OUTPUT_TTL_S
        metadata = __import__("json").loads(db.get(key))
        assert metadata["request_id"] == "realmedia1"
        assert "path" not in metadata
        stored = media.media_dir() / f"{media_id}.gif"
        assert stored.read_bytes() == payload
        db.delete(key)
