"""TTS warm-up, Redis readiness/error markers, fallback chain, and failures.

Torch-free by design: providers are registered inside tests using fakes and
Redis is always an in-memory fake.
"""

import asyncio
import importlib
import json
import logging
import os
import struct
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

import bot.tts as tts_pkg
from bot.tts import health
from bot.tts.base import PROVIDER_CLASSES, TTSProvider, register_tts

RESPONSE_WORKER = "bot.workers.process_response_worker"


def _tiny_wav(path: str) -> None:
    import io

    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(struct.pack("<h", 0))
    Path(path).write_bytes(buf.getvalue())


class _AsyncRedis:
    def __init__(self):
        self.data = {}
        self.ttls = {}
        self.set_calls = []
        self.eval_calls = []
        self.fail_set = False

    async def set(self, key, value, ex=None, nx=False):
        if self.fail_set:
            raise ConnectionError("redis unavailable")
        if nx and key in self.data:
            return None
        self.data[key] = value
        self.ttls[key] = ex
        self.set_calls.append((key, value, ex))
        return True

    async def get(self, key):
        return self.data.get(key)

    async def exists(self, *keys):
        return sum(key in self.data for key in keys)

    async def delete(self, *keys):
        for key in keys:
            self.data.pop(key, None)
            self.ttls.pop(key, None)
        return len(keys)

    async def eval(self, script, count, *args):
        self.eval_calls.append((script, count, args))
        if "DEL" in script and count == 1:
            key, expected = args
            if self.data.get(key) == expected:
                del self.data[key]
                self.ttls.pop(key, None)
                return 1
            return 0
        return 0


class _QueueRedis:
    """Captures SpeechQueue.dead_letter settle payloads."""

    def __init__(self):
        self.payloads = []

    async def eval(self, script, count, *args):
        keys = args[:count]
        raw, payload, _limit = args[count:]
        self.payloads.append((keys, raw, json.loads(payload)))
        return 1


class _PetRedis:
    """Handles pet TTS publication plus failure marker writes."""

    def __init__(self):
        self.data = {}
        self.ttls = {}
        self.set_calls = []

    async def exists(self, key):
        return key in self.data

    async def set(self, key, value, ex=None, nx=False):
        if nx and key in self.data:
            return None
        self.data[key] = value
        self.ttls[key] = ex
        self.set_calls.append((key, value, ex))
        return True

    async def eval(self, script, count, *args):
        keys = args[:count]
        argv = args[count:]
        if count == 3 and keys[0].endswith(":inflight"):
            key, status, ttl = keys[1], argv[1], argv[2]
            self.data[key] = status
            self.ttls[key] = ttl
            return 1
        return 1


@pytest.fixture(autouse=True)
def isolated_registry():
    classes = dict(PROVIDER_CLASSES)
    instances = dict(tts_pkg._INSTANCES)
    yield
    PROVIDER_CLASSES.clear()
    PROVIDER_CLASSES.update(classes)
    tts_pkg._INSTANCES.clear()
    tts_pkg._INSTANCES.update(instances)


def _register(name, *, synthesize=None, warm_up=None, health_fn=None):
    synth_fn = synthesize or (lambda text, voice, output: _tiny_wav(output))

    class FakeProvider(TTSProvider):
        def synthesize(self, text, voice, output):
            synth_fn(text, voice, output)

        def warm_up(self):
            if warm_up is not None:
                warm_up()

        def health(self):
            if health_fn is not None:
                return health_fn()
            return {"provider": name, "ready": True}

    FakeProvider.name = name
    return register_tts(FakeProvider)


def _worker_mod():
    return importlib.import_module(RESPONSE_WORKER)


def test_tts_health_import_stays_backend_free():
    """Importing bot.tts and bot.tts.health must not load a backend."""
    code = (
        "import sys, bot.tts, bot.tts.health; "
        "assert not any(m == 'kokoro' or m.startswith('kokoro.') or m == 'torch' "
        "for m in sys.modules)"
    )
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, PYTHONPATH=str(root))
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_warm_up_publishes_ready_key_off_event_loop(monkeypatch):
    calls = {"warm": 0, "health": 0, "thread": None}
    loop_thread = {}

    def warm():
        calls["warm"] += 1
        calls["thread"] = threading.get_ident()

    def health_fn():
        calls["health"] += 1
        return {"provider": "warmok", "ready": True}

    _register("warmok", warm_up=warm, health_fn=health_fn)
    redis = _AsyncRedis()

    async def scenario():
        loop_thread["id"] = threading.get_ident()
        return await health.warm_up_and_publish(
            redis, "warmok", "am_adam", owner="owner-1"
        )

    payload = asyncio.run(scenario())
    assert payload is not None
    assert calls["warm"] == 1
    assert calls["health"] == 1
    assert calls["thread"] != loop_thread["id"]
    key = health.tts_ready_key("warmok")
    stored = json.loads(redis.data[key])
    assert stored["status"] == "ready"
    assert stored["provider"] == "warmok"
    assert stored["voice"] == "am_adam"
    assert stored["owner"] == "owner-1"
    assert isinstance(stored["warmed_at"], float)
    assert redis.ttls[key] == health.TTS_READY_TTL_S
    assert health.tts_error_key("warmok") not in redis.data


def test_warm_up_failure_publishes_bounded_error_marker():
    def warm():
        raise ValueError("model missing: " + "x" * 500)

    _register("broken", warm_up=warm)
    redis = _AsyncRedis()
    payload = asyncio.run(
        health.warm_up_and_publish(redis, "broken", "af_nicole", owner="owner-2")
    )
    assert payload is None
    assert health.tts_ready_key("broken") not in redis.data
    key = health.tts_error_key("broken")
    stored = json.loads(redis.data[key])
    assert stored["provider"] == "broken"
    assert stored["voice"] == "af_nicole"
    assert stored["error_type"] == "ValueError"
    assert stored["message"].startswith("model missing:")
    assert len(stored["message"]) <= health.TTS_ERROR_MESSAGE_MAX
    assert stored["source"] == "warmup"
    assert isinstance(stored["time"], float)
    assert redis.ttls[key] == health.TTS_ERROR_TTL_S


def test_warm_up_health_not_ready_is_an_error_and_redis_outage_is_tolerated():
    _register("unready", warm_up=lambda: None, health_fn=lambda: {"ready": False})
    redis = _AsyncRedis()
    assert asyncio.run(health.warm_up_and_publish(redis, "unready", "v")) is None
    stored = json.loads(redis.data[health.tts_error_key("unready")])
    assert stored["error_type"] == "RuntimeError"

    _register("redisdown", warm_up=lambda: None)
    down = _AsyncRedis()
    down.fail_set = True
    payload = asyncio.run(health.warm_up_and_publish(down, "redisdown", "v"))
    assert payload is not None  # warm-up succeeded; publish failure is non-fatal
    assert health.tts_ready_key("redisdown") not in down.data


def test_readiness_heartbeat_refreshes_ttl_and_cleans_up_on_shutdown():
    _register("hb", warm_up=lambda: None)
    redis = _AsyncRedis()
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) >= 2:
            raise asyncio.CancelledError
        await asyncio.sleep(0)

    async def scenario():
        with pytest.raises(asyncio.CancelledError):
            await health.tts_readiness_loop(
                redis,
                "hb",
                "voice-a",
                owner="owner-hb",
                sleep=fake_sleep,
            )

    asyncio.run(scenario())
    key = health.tts_ready_key("hb")
    ready_sets = [call for call in redis.set_calls if call[0] == key]
    assert len(ready_sets) == 2  # startup publish + one TTL refresh
    assert all(ex == health.TTS_READY_TTL_S for _, _, ex in ready_sets)
    assert sleeps == [
        health.TTS_HEARTBEAT_INTERVAL_S,
        health.TTS_HEARTBEAT_INTERVAL_S,
    ]
    assert key not in redis.data
    assert redis.eval_calls and redis.eval_calls[-1][1] == 1


def test_readiness_cleanup_leaves_another_workers_heartbeat_alone():
    _register("hb2", warm_up=lambda: None)
    redis = _AsyncRedis()
    key = health.tts_ready_key("hb2")
    seen = {"n": 0}

    async def fake_sleep(_seconds):
        seen["n"] += 1
        if seen["n"] == 1:
            redis.data[key] = "another-owner-payload"
            raise asyncio.CancelledError
        await asyncio.sleep(0)

    async def scenario():
        with pytest.raises(asyncio.CancelledError):
            await health.tts_readiness_loop(
                redis, "hb2", "voice-b", owner="owner-hb2", sleep=fake_sleep
            )

    asyncio.run(scenario())
    assert redis.data[key] == "another-owner-payload"


def test_synthesize_falls_back_cleans_partial_and_logs_provider_voice(
    monkeypatch, tmp_path, caplog
):
    calls = []

    def primary_synthesize(text, voice, output):
        calls.append("primary")
        Path(output).write_bytes(b"RIFF-partial")
        raise RuntimeError("primary exploded")

    def fallback_synthesize(text, voice, output):
        calls.append(("fallback", Path(output).exists()))
        _tiny_wav(output)

    _register("primary", synthesize=primary_synthesize)
    _register("fallback", synthesize=fallback_synthesize)
    monkeypatch.setattr(tts_pkg, "TTS_PROVIDER", "primary")
    monkeypatch.setenv("TTS_FALLBACK_PROVIDER", " fallback , fallback ")
    out = tmp_path / "speech.wav"

    with caplog.at_level(logging.WARNING):
        tts_pkg.synthesize("hello", "am_adam", str(out))

    assert calls == ["primary", ("fallback", False)]  # partial removed before retry
    assert out.exists()
    assert any(
        "tts.provider_failed" in record.message
        and "provider=primary" in record.message
        and "voice=am_adam" in record.message
        and "error=RuntimeError" in record.message
        for record in caplog.records
    )


def test_fallback_backend_is_not_instantiated_when_primary_succeeds(monkeypatch, tmp_path):
    _register("primary_ok")
    started = []

    class UnusedProvider(TTSProvider):
        name = "unused"

        def __init__(self):
            started.append(True)
            super().__init__()

        def synthesize(self, text, voice, output_wav):
            _tiny_wav(output_wav)

    register_tts(UnusedProvider)
    monkeypatch.setattr(tts_pkg, "TTS_PROVIDER", "primary_ok")
    monkeypatch.setenv("TTS_FALLBACK_PROVIDER", "unused")
    out = tmp_path / "speech.wav"
    tts_pkg.synthesize("hello", "voice", str(out))
    assert out.exists()
    assert started == []


def test_synthesize_total_failure_raises_and_logs_every_attempt(
    monkeypatch, tmp_path, caplog
):
    def primary_synthesize(text, voice, output):
        Path(output).write_bytes(b"partial")
        raise RuntimeError("primary exploded")

    def fallback_synthesize(text, voice, output):
        raise ValueError("fallback exploded")

    _register("p_fail", synthesize=primary_synthesize)
    _register("f_fail", synthesize=fallback_synthesize)
    monkeypatch.setattr(tts_pkg, "TTS_PROVIDER", "p_fail")
    monkeypatch.setenv("TTS_FALLBACK_PROVIDER", "f_fail")
    out = tmp_path / "speech.wav"

    with caplog.at_level(logging.WARNING):
        with pytest.raises(tts_pkg.TTSSynthesisError) as excinfo:
            tts_pkg.synthesize("hello", "af_nicole", str(out))

    error = excinfo.value
    assert error.provider == "f_fail"
    assert error.voice == "af_nicole"
    assert error.error_type == "ValueError"
    assert [attempt["provider"] for attempt in error.attempts] == ["p_fail", "f_fail"]
    assert isinstance(error.__cause__, ValueError)
    assert not out.exists()
    joined = "\n".join(record.message for record in caplog.records)
    assert "provider=p_fail voice=af_nicole error=RuntimeError" in joined
    assert "provider=f_fail voice=af_nicole error=ValueError" in joined


def test_synthesize_failure_without_fallback_still_raises(monkeypatch, tmp_path):
    def synthesize(text, voice, output):
        Path(output).write_bytes(b"partial")
        raise RuntimeError("only provider failed")

    _register("solo", synthesize=synthesize)
    monkeypatch.setattr(tts_pkg, "TTS_PROVIDER", "solo")
    monkeypatch.delenv("TTS_FALLBACK_PROVIDER", raising=False)
    out = tmp_path / "speech.wav"
    with pytest.raises(tts_pkg.TTSSynthesisError) as excinfo:
        tts_pkg.synthesize("hello", "am_adam", str(out))
    assert excinfo.value.provider == "solo"
    assert not out.exists()


def test_dead_letter_record_includes_provider_voice_metadata():
    from bot.workers.speech_queue import SpeechQueue

    redis = _QueueRedis()
    queue = SpeechQueue(redis, "audio_queue", "synthesis")
    job = SimpleNamespace(
        unique_id="u1",
        attempt=2,
        speech=SimpleNamespace(trace_id="trace-1"),
    )
    metadata = {
        "provider": "kokoro",
        "voice": "am_adam",
        "error_type": "RuntimeError",
        "attempts": [{"provider": "kokoro", "error_type": "RuntimeError"}],
    }
    asyncio.run(
        queue.dead_letter("raw-job", "synthesis_failed", job, extra=metadata)
    )
    keys, raw, record = redis.payloads[-1]
    assert raw == "raw-job"
    assert keys[1] == "voice_speech_dead_queue"
    assert record["dead_reason"] == "synthesis_failed"
    assert record["unique_id"] == "u1"
    assert record["trace_id"] == "trace-1"
    assert record["provider"] == "kokoro"
    assert record["voice"] == "am_adam"
    assert record["error_type"] == "RuntimeError"
    assert record["attempts"] == metadata["attempts"]


def test_pet_tts_failure_keeps_public_key_and_writes_provider_metadata(
    monkeypatch, tmp_path, caplog
):
    worker = _worker_mod()
    monkeypatch.setenv("AUDIO_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(worker, "TTS_PROVIDER", "kokoro_test")
    monkeypatch.setattr(worker, "TTS_VOICE", "am_adam")

    def explode(text, voice, output):
        raise RuntimeError("pet backend exploded")

    monkeypatch.setattr(worker, "synthesize", explode)
    redis = _PetRedis()
    queue = worker.SpeechQueue(redis, worker.PET_TTS_QUEUE, "pet_tts")
    raw = json.dumps(
        {"unique_id": "p1", "response": "hello", "expires_at": time.time() + 60}
    )

    with caplog.at_level(logging.ERROR):
        asyncio.run(worker._serve_pet_tts(queue, raw))

    assert redis.data["pet_tts:p1"] == "failed"  # public contract unchanged
    assert redis.ttls["pet_tts:p1"] == worker.PET_TTS_TTL_S
    for key, ttl in (
        ("tts_error:kokoro_test", health.TTS_ERROR_TTL_S),
        ("pet_tts_error:p1", health.PET_TTS_ERROR_TTL_S),
    ):
        stored = json.loads(redis.data[key])
        assert stored["provider"] == "kokoro_test"
        assert stored["voice"] == "am_adam"
        assert stored["error_type"] == "RuntimeError"
        assert "pet backend exploded" in stored["message"]
        assert isinstance(stored["time"], float)
        assert redis.ttls[key] == ttl
    assert json.loads(redis.data["pet_tts_error:p1"])["unique_id"] == "p1"
    assert any(
        "response_worker.pet_tts_failed" in record.message
        and "provider=kokoro_test" in record.message
        and "voice=am_adam" in record.message
        and "error=RuntimeError" in record.message
        for record in caplog.records
    )
