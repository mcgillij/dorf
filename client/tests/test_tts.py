"""TTS provider registry + response-worker pet branch.

Torch-free by design: these tests import bot.tts.base (and the lazy
bot.tts entry point) and must never trigger a backend import — see
docs/modular_tts.md §2/§7. FakeProviders are registered inside a fixture
(never at module import) and the registry/instance cache is snapshotted and
restored around each test so nothing leaks into the global registry.
"""

import asyncio
import io
import json
import os
import struct
import sys
import time
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot.tts import get_provider
from bot.tts.base import PROVIDER_CLASSES, TTSProvider, register_tts
import bot.tts as tts_pkg

RESPONSE_WORKER = "bot.workers.process_response_worker"


def _tiny_wav(path: str) -> None:
    """Write a valid 16-bit PCM wav with stdlib only — no backends."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(struct.pack("<h", 0))
    Path(path).write_bytes(buf.getvalue())


class _FakeRedis:
    """Record the result and optional audio job from a publication call."""

    def __init__(self):
        self._data = {}
        self.audio_jobs = []

    async def exists(self, name):
        return name in self._data

    def get(self, name):
        return self._data.get(name)

    async def eval(self, script, count, *arguments):
        _, result_key, marker, *destination = arguments[:count]
        _, result, ttl, audio = arguments[count:]
        assert ttl > 0
        self._data[result_key] = result
        if marker != result_key and not marker.startswith("pet_tts_requested:"):
            self._data[marker] = "1"
        if destination:
            self.audio_jobs.append(audio)
        return 1


@pytest.fixture
def isolated_registry():
    """Snapshot PROVIDER_CLASSES + instance cache; restore on teardown."""
    classes = dict(PROVIDER_CLASSES)
    instances = dict(tts_pkg._INSTANCES)
    yield
    PROVIDER_CLASSES.clear()
    PROVIDER_CLASSES.update(classes)
    tts_pkg._INSTANCES.clear()
    tts_pkg._INSTANCES.update(instances)


@pytest.fixture
def fake_provider(isolated_registry):
    @register_tts
    class FakeProvider(TTSProvider):
        name = "fake"

        def synthesize(self, text: str, voice: str, output_wav: str) -> None:
            _tiny_wav(output_wav)

    return FakeProvider


def test_bot_tts_import_stays_backend_free():
    """The whole lazy-import trick: importing bot.tts must not load any
    backend (torch weight) — only get_provider() may."""
    import bot.tts  # noqa: F401

    assert "bot.tts.base" in sys.modules
    assert not any(
        m == "kokoro" or m.startswith("kokoro.") or m == "torch"
        for m in sys.modules
    )


def test_get_provider_selects_and_caches(fake_provider):
    p1 = get_provider("fake")
    p2 = get_provider("fake")
    assert isinstance(p1, fake_provider)
    assert p1 is p2  # instance cache, not a new provider per call


def test_provider_selection_via_env(fake_provider, monkeypatch):
    """get_provider() with no name falls back to the TTS_PROVIDER binding —
    the env-driven engine swap must need zero call-site changes."""
    monkeypatch.setattr(tts_pkg, "TTS_PROVIDER", "fake")
    assert isinstance(tts_pkg.get_provider(), fake_provider)


def test_unknown_provider_raises_with_available_list(fake_provider):
    with pytest.raises(KeyError) as excinfo:
        get_provider("bogus")
    assert "fake" in str(excinfo.value)  # the available list is in the error


def _worker_mod():
    import importlib

    return importlib.import_module(RESPONSE_WORKER)


def _run_one_task(worker, item, bot_stub, monkeypatch, tmp_path, provider):
    def _synth(text, voice, output_wav):
        provider().synthesize(text, voice, output_wav)

    monkeypatch.setattr(worker, "synthesize", _synth)
    monkeypatch.setenv("AUDIO_OUTPUT_DIR", str(tmp_path))
    redis = _FakeRedis()

    async def scenario():
        claim = worker.SpeechQueue(redis, "response_queue", "text_response")
        await worker._answer_request(claim, json.dumps(item), "response", bot_stub)
        # Returning from the response handler leaves audio for the other worker.
        assert not list(tmp_path.rglob("*.wav"))
        if item.get("source") == "godot":
            assert await redis.exists(f"pet_response:{item['unique_id']}")
            (audio,) = redis.audio_jobs
            audio_claim = worker.SpeechQueue(redis, worker.PET_TTS_QUEUE, "pet_tts")
            await worker._serve_pet_tts(audio_claim, audio)

    asyncio.run(scenario())
    return redis


def _bot_stub(response: str):
    async def get_response(message):
        return response

    return SimpleNamespace(llm=SimpleNamespace(get_response=get_response))


def test_godot_source_synthesizes_and_publishes_key(
    fake_provider, monkeypatch, tmp_path
):
    worker = _worker_mod()
    fake = _run_one_task(
        worker,
        dict(unique_id="u1", message="hi", source="godot"),
        _bot_stub("hello pet"),
        monkeypatch,
        tmp_path,
        fake_provider,
    )
    assert fake.get("pet_response:u1") == "hello pet"
    assert fake.get("response:u1") is None
    wav = fake.get("pet_tts:u1")
    assert wav is not None and Path(wav).is_absolute()
    assert wav == str(tmp_path / "pet-speech" / "pet_u1.wav")
    assert Path(wav).exists()  # the fake provider really wrote the wav


def test_pet_speech_atomically_regenerates_a_corrupt_cached_wav(monkeypatch, tmp_path):
    worker = _worker_mod()
    monkeypatch.setenv("AUDIO_OUTPUT_DIR", str(tmp_path))
    path = tmp_path / "pet-speech" / "pet_u1.wav"
    path.parent.mkdir()
    path.write_bytes(b"RIFF")
    synthesize = Mock(side_effect=lambda text, voice, output: _tiny_wav(output))
    monkeypatch.setattr(worker, "synthesize", synthesize)
    raw = json.dumps({"unique_id": "u1", "response": "ready", "expires_at": time.time() + 60})
    db = _FakeRedis()
    queue = worker.SpeechQueue(db, worker.PET_TTS_QUEUE, "pet_tts")
    asyncio.run(worker._serve_pet_tts(queue, raw))
    synthesize.assert_called_once()
    assert worker._valid_wav(path)
    assert db.get("pet_tts:u1") == str(path)


def test_godot_source_empty_response_marks_failed(fake_provider, monkeypatch, tmp_path):
    worker = _worker_mod()
    fake = _run_one_task(
        worker,
        dict(unique_id="u2", message="hi", source="godot"),
        _bot_stub(""),
        monkeypatch,
        tmp_path,
        fake_provider,
    )
    assert fake.get("pet_response:u2") == ""
    assert fake.get("pet_tts:u2") == "failed"


def test_godot_source_synth_failure_marks_failed(
    fake_provider, monkeypatch, tmp_path
):
    class ExplodingProvider(TTSProvider):
        name = "explode"

        def synthesize(self, text, voice, output_wav):
            raise RuntimeError("backend exploded")

    worker = _worker_mod()
    fake = _run_one_task(
        worker,
        dict(unique_id="u3", message="hi", source="godot"),
        _bot_stub("hello pet"),
        monkeypatch,
        tmp_path,
        ExplodingProvider,
    )
    assert fake.get("pet_tts:u3") == "failed"


def test_discord_source_untouched(monkeypatch, tmp_path):
    """No source tag = Discord text command: response published, pet_tts
    never touched, synthesize never called."""

    def must_not_be_called():
        raise AssertionError("provider must not resolve for non-godot sources")

    worker = _worker_mod()
    fake = _run_one_task(
        worker,
        dict(unique_id="u4", message="hi"),
        _bot_stub("hello discord"),
        monkeypatch,
        tmp_path,
        must_not_be_called,
    )
    assert fake.get("response:u4") == "hello discord"
    assert not fake.audio_jobs
    assert "pet_tts:u4" not in fake._data


def test_pet_audio_skips_expired_jobs(monkeypatch, tmp_path):
    worker = _worker_mod()
    monkeypatch.setenv("AUDIO_OUTPUT_DIR", str(tmp_path))
    redis = _FakeRedis()
    queue = worker.SpeechQueue(redis, worker.PET_TTS_QUEUE, "pet_tts")
    job = json.dumps({"unique_id": "old", "response": "stale", "expires_at": 0})

    asyncio.run(worker._serve_pet_tts(queue, job))

    assert redis.get("pet_tts:old") == "failed"
    assert not list(tmp_path.rglob("*.wav"))


def test_pet_audio_sweeper_only_deletes_managed_wavs_without_live_keys(monkeypatch, tmp_path):
    worker = _worker_mod()
    monkeypatch.setenv("AUDIO_OUTPUT_DIR", str(tmp_path))
    managed = tmp_path / "pet-speech"
    managed.mkdir()
    expired = managed / "pet_expired.wav"
    active = managed / "pet_active.wav"
    fresh = managed / "pet_fresh.wav"
    unrelated = managed / "recording.wav"
    legacy = tmp_path / "pet_legacy.wav"
    link = managed / "pet_link.wav"
    cutoff = time.time() - worker.PET_TTS_TTL_S - worker._PET_AUDIO_GRACE_S - 1
    for path in (expired, active, unrelated, legacy):
        path.touch()
        os.utime(path, (cutoff, cutoff))
    fresh.touch()
    link.symlink_to(legacy)

    async def statuses(keys):
        return [str(active) if key == "pet_tts:active" else None for key in keys]

    redis = SimpleNamespace(mget=AsyncMock(side_effect=statuses))
    asyncio.run(worker._sweep_pet_audio(redis))

    assert not expired.exists()
    assert all(path.exists() for path in (active, fresh, unrelated, legacy, link))
    assert set(redis.mget.await_args.args[0]) == {"pet_tts:active", "pet_tts:expired"}


def test_text_response_acknowledges_a_duplicate_after_the_result_was_fetched():
    worker = _worker_mod()
    redis = _FakeRedis()
    queue = worker.SpeechQueue(redis, "response_queue", "text_response")
    queue.settle = AsyncMock()
    generate = AsyncMock(return_value="hello")
    bot = SimpleNamespace(llm=SimpleNamespace(get_response=generate))
    raw = json.dumps({"unique_id": "u5", "message": "hi"})

    async def scenario():
        await worker._answer_request(queue, raw, "response", bot)
        assert redis._data.pop("response:u5") == "hello"
        await worker._answer_request(queue, raw, "response", bot)

    asyncio.run(scenario())

    generate.assert_awaited_once_with("hi")
    queue.settle.assert_awaited_once_with(raw)
    assert redis.get("response:u5") is None


def test_mobile_checks_and_context_skip_automatic_audio(monkeypatch):
    worker = _worker_mod()
    card = {"kind": "gpu", "checked_at": 123, "rows": [{"label": "local", "detail": "56°C", "attention": False}]}
    check = AsyncMock(return_value=("One GPU", card))
    monkeypatch.setitem(worker.CHECKS, "gpu load", ("checking_gpu", check))
    bot = SimpleNamespace(llm=SimpleNamespace(get_response=AsyncMock(return_value="It was 56°C.")))
    redis = _FakeRedis()
    redis.set = AsyncMock()
    queue = worker.SpeechQueue(redis, "response_queue", "text_response")
    job = {"unique_id": "gpu", "message": "GPU load", "source": "android", "allow_diagnostics": True}
    asyncio.run(worker._answer_request(queue, json.dumps(job), "response", bot))
    assert redis.set.await_args.args == ("pet_stage:gpu", "checking_gpu")
    assert json.loads(redis.get("pet_result:gpu")) == {"response": "One GPU", "card": card, "speech_on_demand": True}
    follow = dict(job, unique_id="follow", message="How hot was it?", context={"question": "GPU load", "answer": "56°C"})
    asyncio.run(worker._answer_request(queue, json.dumps(follow), "response", bot))
    assert redis.set.await_args.args == ("pet_stage:follow", "working")
    assert "56°C" in bot.llm.get_response.await_args.args[0]
    assert follow["message"] in bot.llm.get_response.await_args.args[0]
    assert redis.audio_jobs == []


@pytest.mark.parametrize("context", [
    {}, ["not a mapping"], {"question": "missing answer"},
    {"question": 1, "answer": "invalid"},
    {"question": "q", "answer": "x" * 4001},
    {"question": "x" * 1001, "answer": "a"},
])
def test_invalid_mobile_context_does_not_block_next_job(context):
    worker = _worker_mod()
    redis = _FakeRedis()
    redis.set = AsyncMock()
    queue = worker.SpeechQueue(redis, "response_queue", "text_response")
    queue.settle = AsyncMock()
    bot = _bot_stub("next reply")
    invalid = json.dumps({"unique_id": "bad", "source": "android", "message": "hi", "context": context})
    valid = json.dumps({"unique_id": "good", "message": "hi"})

    async def scenario():
        await worker._answer_request(queue, invalid, "response", bot)
        await worker._answer_request(queue, valid, "response", bot)

    asyncio.run(scenario())
    redis.set.assert_awaited_once()
    key, result = redis.set.await_args.args
    assert key == "pet_result:bad" and json.loads(result)["response"] == ""
    assert redis.set.await_args.kwargs == {"nx": True, "ex": 3600}
    queue.settle.assert_awaited_once()
    raw, destination, record = queue.settle.await_args.args
    assert raw == invalid and destination == worker.VOICE_RESPONSE_DEAD_QUEUE
    assert json.loads(record)["dead_reason"] == "invalid_job"
    assert queue.settle.await_args.kwargs["limit"] == 200
    assert redis.get("response:good") == "next reply"
