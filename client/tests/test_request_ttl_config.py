import asyncio
import io
import json
import os
import time
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bot import constants
from bot.contract import CONTRACT
from bot.workers import process_response_worker as worker


class FakeAsyncRedis:
    def __init__(self):
        self.data = {}
        self.ttls = {}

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


def _queue(fake, name="response_queue"):
    return SimpleNamespace(
        name=name,
        redis=fake,
        inflight=f"{name}:inflight",
        settle=AsyncMock(),
    )


def _tiny_wav(path):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(24000)
        wav.writeframes(b"\0\0")
    Path(path).write_bytes(buf.getvalue())


def test_ttl_constants_match_contract_and_env_helper(monkeypatch):
    limits = CONTRACT["limits"]
    assert constants.REQUEST_STAGE_TTL_S == int(
        os.getenv("REQUEST_STAGE_TTL_S", str(limits["request_stage_ttl_s"]))
    )
    assert constants.REQUEST_CANCEL_TTL_S == int(
        os.getenv("REQUEST_CANCEL_TTL_S", str(limits["request_cancel_ttl_s"]))
    )
    assert constants.RESPONSE_TTL_S == int(
        os.getenv("RESPONSE_TTL_S", str(limits["response_ttl_s"]))
    )
    assert constants.PET_TTS_TTL_S == int(
        os.getenv("PET_TTS_TTL_S", str(limits["pet_tts_ttl_s"]))
    )
    assert constants.REQUEST_HISTORY_TTL_S == int(
        os.getenv("REQUEST_HISTORY_TTL_S", str(limits["request_history_ttl_s"]))
    )
    assert constants.REQUEST_HISTORY_MAX == int(
        os.getenv("REQUEST_HISTORY_MAX", str(limits["request_history_max"]))
    )
    assert worker.REQUEST_STAGE_TTL_S == constants.REQUEST_STAGE_TTL_S
    assert worker.REQUEST_CANCEL_TTL_S == constants.REQUEST_CANCEL_TTL_S
    assert worker._RESPONSE_TTL_S == constants.RESPONSE_TTL_S
    assert worker.PET_TTS_TTL_S == constants.PET_TTS_TTL_S

    monkeypatch.setenv("REQUEST_STAGE_TTL_S", "77")
    assert constants.env_positive_int("REQUEST_STAGE_TTL_S", 3600) == 77
    monkeypatch.setenv("REQUEST_STAGE_TTL_S", "bad")
    assert constants.env_positive_int("REQUEST_STAGE_TTL_S", 3600) == 3600
    monkeypatch.setenv("REQUEST_STAGE_TTL_S", "0")
    assert constants.env_positive_int("REQUEST_STAGE_TTL_S", 3600) == 1


def test_worker_uses_configured_stage_and_tts_ttls(monkeypatch, tmp_path):
    fake = FakeAsyncRedis()
    monkeypatch.setattr(worker, "REQUEST_STAGE_TTL_S", 77)
    uid = "ttl-stage"
    assert asyncio.run(
        worker._record_stage(
            fake, uid, stage="working", source="godot", create=True
        )
    )
    assert fake.ttls[f"request_stage:{uid}"] == 77

    monkeypatch.setenv("AUDIO_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(worker, "PET_TTS_TTL_S", 55)
    fake.data[f"request_stage:{uid}"] = json.dumps({
        "request_id": uid,
        "stage": "ready",
        "source": "godot",
        "caller": "phone",
        "finished_at": time.time(),
    })

    def synth(text, voice, path):
        _tiny_wav(path)

    monkeypatch.setattr(worker, "synthesize", synth)
    raw = json.dumps({
        "unique_id": uid,
        "response": "hello",
        "expires_at": time.time() + 60,
    })
    asyncio.run(worker._serve_pet_tts(_queue(fake, worker.PET_TTS_QUEUE), raw))
    assert fake.ttls[f"pet_tts:{uid}"] == 55
    assert 0 < int(fake.ttls[f"pet_tts:{uid}"]) <= 55
    stage = json.loads(fake.data[f"request_stage:{uid}"])
    assert stage["tts_status"] == "tts_ready"
    assert stage["caller"] == "phone"


def test_worker_does_not_resurrect_purged_stage(monkeypatch):
    fake = FakeAsyncRedis()
    uid = "purged-request"
    assert (
        asyncio.run(
            worker._record_stage(
                fake, uid, stage="working", tts_status="tts_queued", create=False
            )
        )
        is False
    )
    assert f"request_stage:{uid}" not in fake.data
    assert f"pet_stage:{uid}" not in fake.data

    # Simulate a purge that deleted the inflight claim and result keys while a
    # worker was still finishing; create=False writes must not recreate stage.
    fake.data[f"request_cancel:{uid}"] = "1"
    queue = _queue(fake)
    raw = json.dumps({"unique_id": uid, "message": "hi", "source": "godot"})
    asyncio.run(worker._settle_cancelled(queue, raw, uid, "godot"))
    assert f"request_cancel:{uid}" not in fake.data
    assert f"pet_response:{uid}" not in fake.data
    assert json.loads(fake.data[f"request_stage:{uid}"])["stage"] == "cancelled"
