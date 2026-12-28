import asyncio
import io
import json
import time
import wave
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock


from bot.workers import process_response_worker as worker


class FakeAsyncRedis:
    def __init__(self):
        self.data = {}
        self.ttls = {}
        self.stage_writes = []

    async def exists(self, key):
        return key in self.data

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value, ex=None, nx=False):
        if nx and key in self.data:
            return None
        self.data[key] = value
        if ex is not None:
            self.ttls[key] = ex
        if key.startswith("request_stage:"):
            try:
                parsed = json.loads(value)
            except (TypeError, ValueError):
                parsed = None
            if isinstance(parsed, dict):
                self.stage_writes.append(parsed)
        return True

    async def delete(self, *keys):
        removed = 0
        for key in keys:
            if key in self.data:
                del self.data[key]
                removed += 1
        return removed

    async def eval(self, script, count, *args):
        if script == worker._PUBLISH_SPEECH:
            keys = args[:count]
            argv = args[count:]
            self.data[keys[1]] = argv[1]
            self.ttls[keys[1]] = int(argv[2])
            return 1
        return 1


def _queue(name="response_queue", fake=None):
    return SimpleNamespace(
        name=name,
        redis=fake,
        inflight=f"{name}:inflight",
        settle=AsyncMock(),
    )


def _stage(fake, uid, **fields):
    stage = {
        "request_id": uid,
        "stage": "queued",
        "source": "godot",
        "client": "godot",
        "queue": "response_queue",
        "queued_at": time.time() - 5,
        "updated_at": time.time() - 5,
        "cancelled": False,
    }
    stage.update(fields)
    fake.data[f"request_stage:{uid}"] = json.dumps(stage)


def _bot(response="hello", *, error=None):
    if error is not None:
        get_response = AsyncMock(side_effect=error)
    else:
        get_response = AsyncMock(return_value=response)
    return SimpleNamespace(
        llm=SimpleNamespace(get_response=get_response),
        persona="derf",
    )


def _tiny_wav(path):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(24000)
        wav.writeframes(b"\0\0")
    from pathlib import Path

    Path(path).write_bytes(buf.getvalue())


def test_worker_cancels_before_model_and_clears_marker(monkeypatch):
    fake = FakeAsyncRedis()
    uid = "cancel-before-model"
    _stage(fake, uid, source="godot")
    fake.data[f"request_cancel:{uid}"] = json.dumps({"reason": "user_cancelled"})
    queue = _queue(fake=fake)
    bot = _bot("should not run")
    publish = AsyncMock()
    monkeypatch.setattr(worker, "_publish_result", publish)
    raw = json.dumps({"unique_id": uid, "message": "hello", "source": "godot"})

    asyncio.run(worker._answer_request(queue, raw, "response", bot))

    bot.llm.get_response.assert_not_awaited()
    publish.assert_not_awaited()
    queue.settle.assert_awaited_once_with(raw)
    assert f"request_cancel:{uid}" not in fake.data
    assert f"pet_response:{uid}" not in fake.data
    stage = json.loads(fake.data[f"request_stage:{uid}"])
    assert stage["stage"] == "cancelled"
    assert stage["cancelled"] is True
    assert stage["finished_at"] >= stage["queued_at"]
    assert stage["cancel_reason"] == "client_cancelled"


def test_worker_checks_cancel_after_model_before_publish(monkeypatch):
    fake = FakeAsyncRedis()
    uid = "cancel-after-model"
    _stage(fake, uid, source="godot")

    async def respond(*args, **kwargs):
        fake.data[f"request_cancel:{uid}"] = "1"
        return "model answer"

    bot = _bot()
    bot.llm.get_response = AsyncMock(side_effect=respond)
    publish = AsyncMock()
    monkeypatch.setattr(worker, "_publish_result", publish)
    queue = _queue(fake=fake)
    raw = json.dumps({"unique_id": uid, "message": "hello", "source": "godot"})

    asyncio.run(worker._answer_request(queue, raw, "response", bot))

    bot.llm.get_response.assert_awaited_once()
    publish.assert_not_awaited()
    queue.settle.assert_awaited_once_with(raw)
    assert f"request_cancel:{uid}" not in fake.data
    assert f"pet_response:{uid}" not in fake.data
    stage = json.loads(fake.data[f"request_stage:{uid}"])
    assert stage["stage"] == "cancelled"


def test_desktop_stage_records_timestamps_generating_and_ready(monkeypatch):
    fake = FakeAsyncRedis()
    uid = "desktop-stage"
    queued_at = time.time() - 5
    _stage(fake, uid, source="godot", queued_at=queued_at, updated_at=queued_at)
    fake.data[f"pet_stage:{uid}"] = "queued"
    publish = AsyncMock(return_value=1)
    monkeypatch.setattr(worker, "_publish_result", publish)
    queue = _queue(fake=fake)
    bot = _bot("desktop answer")
    raw = json.dumps({
        "unique_id": uid,
        "message": "hello",
        "source": "godot",
        "queued_at": queued_at,
    })

    asyncio.run(worker._answer_request(queue, raw, "response", bot))

    publish.assert_awaited_once()
    final = json.loads(fake.data[f"request_stage:{uid}"])
    assert final["stage"] == "ready"
    assert final["source"] == final["client"] == "godot"
    assert final["queued_at"] == queued_at
    assert final["started_at"] >= queued_at
    assert final["finished_at"] >= final["started_at"]
    assert final["updated_at"] >= final["started_at"]
    assert final["cancelled"] is False
    assert final["tts_status"] == "tts_queued"
    stages = [entry["stage"] for entry in fake.stage_writes]
    assert "generating" in stages
    assert stages[-1] == "ready"
    assert fake.data[f"pet_stage:{uid}"] == "queued"
    assert fake.ttls[f"request_stage:{uid}"] == worker.REQUEST_STAGE_TTL_S


def test_mobile_check_stage_preserves_raw_pet_stage_and_updates_unified_stage(monkeypatch):
    fake = FakeAsyncRedis()
    uid = "gpu-check"
    _stage(fake, uid, source="android", client="android")
    fake.data[f"pet_stage:{uid}"] = "queued"
    card = {"kind": "gpu", "checked_at": 123, "rows": []}
    check = AsyncMock(return_value=("One GPU", card))
    monkeypatch.setitem(worker.CHECKS, "gpu load", ("checking_gpu", check))
    publish = AsyncMock(return_value=1)
    monkeypatch.setattr(worker, "_publish_result", publish)
    queue = _queue(fake=fake)
    bot = _bot()
    raw = json.dumps({
        "unique_id": uid,
        "message": "GPU load",
        "source": "android",
        "allow_diagnostics": True,
    })

    asyncio.run(worker._answer_request(queue, raw, "response", bot))

    check.assert_awaited_once()
    assert fake.data[f"pet_stage:{uid}"] == "checking_gpu"
    final = json.loads(fake.data[f"request_stage:{uid}"])
    assert final["stage"] == "ready"
    assert final["source"] == "android"
    stages = [entry["stage"] for entry in fake.stage_writes]
    assert "checking_gpu" in stages
    assert "working" not in stages


def test_failed_generation_marks_stage_failed(monkeypatch):
    fake = FakeAsyncRedis()
    uid = "failed-stage"
    _stage(fake, uid, source="godot")
    publish = AsyncMock(return_value=1)
    monkeypatch.setattr(worker, "_publish_result", publish)
    queue = _queue(fake=fake)
    bot = _bot(error=RuntimeError("model down"))
    raw = json.dumps({"unique_id": uid, "message": "hello", "source": "godot"})

    asyncio.run(worker._answer_request(queue, raw, "response", bot))

    final = json.loads(fake.data[f"request_stage:{uid}"])
    assert final["stage"] == "failed"
    assert final["error"] == "empty_response"
    assert final["finished_at"] >= final["started_at"]


def test_tts_cancel_before_synthesis_skips_work(monkeypatch):
    fake = FakeAsyncRedis()
    uid = "tts-cancel"
    _stage(fake, uid, source="godot", stage="ready", finished_at=time.time())
    fake.data[f"request_cancel:{uid}"] = "1"
    synth = Mock()
    monkeypatch.setattr(worker, "synthesize", synth)
    queue = _queue(name=worker.PET_TTS_QUEUE, fake=fake)
    raw = json.dumps({
        "unique_id": uid,
        "response": "hello",
        "expires_at": time.time() + 60,
    })

    asyncio.run(worker._serve_pet_tts(queue, raw))

    synth.assert_not_called()
    queue.settle.assert_awaited_once_with(raw)
    assert f"request_cancel:{uid}" not in fake.data
    assert f"pet_tts:{uid}" not in fake.data
    stage = json.loads(fake.data[f"request_stage:{uid}"])
    assert stage["tts_status"] == "tts_cancelled"


def test_tts_cancel_after_synthesis_does_not_publish(monkeypatch, tmp_path):
    fake = FakeAsyncRedis()
    uid = "tts-cancel-late"
    _stage(fake, uid, source="godot", stage="ready", finished_at=time.time())
    monkeypatch.setenv("AUDIO_OUTPUT_DIR", str(tmp_path))

    def synth(text, voice, path):
        _tiny_wav(path)
        fake.data[f"request_cancel:{uid}"] = "1"

    monkeypatch.setattr(worker, "synthesize", synth)
    queue = _queue(name=worker.PET_TTS_QUEUE, fake=fake)
    raw = json.dumps({
        "unique_id": uid,
        "response": "hello",
        "expires_at": time.time() + 60,
    })

    asyncio.run(worker._serve_pet_tts(queue, raw))

    assert f"pet_tts:{uid}" not in fake.data
    assert f"request_cancel:{uid}" not in fake.data
    stage = json.loads(fake.data[f"request_stage:{uid}"])
    assert stage["tts_status"] == "tts_cancelled"


def test_tts_success_and_failure_update_tts_stage(monkeypatch, tmp_path):
    fake = FakeAsyncRedis()
    uid = "tts-ok"
    _stage(fake, uid, source="android", client="android", stage="ready", finished_at=time.time())
    monkeypatch.setenv("AUDIO_OUTPUT_DIR", str(tmp_path))

    def synth(text, voice, path):
        _tiny_wav(path)

    monkeypatch.setattr(worker, "synthesize", synth)
    queue = _queue(name=worker.PET_TTS_QUEUE, fake=fake)
    raw = json.dumps({
        "unique_id": uid,
        "response": "hello",
        "expires_at": time.time() + 60,
    })
    asyncio.run(worker._serve_pet_tts(queue, raw))
    assert fake.data[f"pet_tts:{uid}"]
    stage = json.loads(fake.data[f"request_stage:{uid}"])
    assert stage["tts_status"] == "tts_ready"

    failed_uid = "tts-fail"
    _stage(fake, failed_uid, source="godot", stage="ready", finished_at=time.time())
    monkeypatch.setattr(
        worker, "synthesize", Mock(side_effect=RuntimeError("provider failed"))
    )
    raw_failed = json.dumps({
        "unique_id": failed_uid,
        "response": "hello",
        "expires_at": time.time() + 60,
    })
    asyncio.run(worker._serve_pet_tts(queue, raw_failed))
    assert fake.data[f"pet_tts:{failed_uid}"] == "failed"
    stage = json.loads(fake.data[f"request_stage:{failed_uid}"])
    assert stage["tts_status"] == "tts_failed"
