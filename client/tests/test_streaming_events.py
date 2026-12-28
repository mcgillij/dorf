import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bot import request_events
from bot.workers import process_response_worker as worker


class FakeAsyncRedis:
    def __init__(self):
        self.data = {}
        self.lists = {}
        self.ttls = {}

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value, ex=None, nx=False):
        if nx and key in self.data:
            return None
        self.data[key] = value
        if ex is not None:
            self.ttls[key] = ex
        return True

    async def exists(self, key):
        return int(key in self.data or key in self.lists)

    async def delete(self, *keys):
        removed = 0
        for key in keys:
            if key in self.data:
                del self.data[key]
                removed += 1
            if key in self.lists:
                del self.lists[key]
                removed += 1
        return removed

    async def incr(self, key):
        value = int(self.data.get(key, 0)) + 1
        self.data[key] = str(value)
        return value

    async def rpush(self, key, *values):
        items = self.lists.setdefault(key, [])
        items.extend(values)
        return len(items)

    async def lrange(self, key, start, end):
        items = list(self.lists.get(key, []))
        if end == -1:
            return items[start:]
        return items[start : end + 1]

    async def ltrim(self, key, start, end):
        items = self.lists.get(key, [])
        if end == -1:
            self.lists[key] = items[start:]
        else:
            self.lists[key] = items[start : end + 1]
        return True

    async def lrem(self, key, count, value):
        items = self.lists.get(key, [])
        removed = items.count(value)
        self.lists[key] = [item for item in items if item != value]
        return removed

    async def expire(self, key, seconds):
        self.ttls[key] = seconds
        return key in self.data or key in self.lists

    async def eval(self, script, count, *args):
        if script == worker._CLEAR_READINESS:
            key, owner = args[:2]
            if self.data.get(key) == owner:
                self.data.pop(key, None)
            return 1
        if script == worker._PUBLISH_SPEECH:
            keys = args[:count]
            argv = args[count:]
            self.data[keys[1]] = argv[1]
            self.ttls[keys[1]] = int(argv[2])
            self.data[keys[2]] = argv[3]
            return 1
        return 1


def _events(fake, uid):
    return [
        json.loads(item)
        for item in fake.lists.get(f"request_event:{uid}", [])
    ]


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
        "source": "android",
        "client": "android",
        "queue": "response_queue",
        "queued_at": time.time() - 2,
        "updated_at": time.time() - 2,
        "cancelled": False,
    }
    stage.update(fields)
    fake.data[f"request_stage:{uid}"] = json.dumps(stage)


def test_worker_publishes_text_events_before_ready_stage(monkeypatch):
    fake = FakeAsyncRedis()
    uid = "stream-mobile"
    _stage(fake, uid)
    publish = AsyncMock(return_value=1)
    monkeypatch.setattr(worker, "_publish_result", publish)
    bot = SimpleNamespace(
        llm=SimpleNamespace(get_response=AsyncMock(return_value="streamed answer")),
        persona="derf",
    )
    queue = _queue(fake=fake)
    raw = json.dumps({"unique_id": uid, "message": "hello", "source": "android"})

    asyncio.run(worker._answer_request(queue, raw, "response", bot))

    events = _events(fake, uid)
    types = [event["type"] for event in events]
    assert "stage" in types
    assert "text_delta" in types and "text_final" in types
    assert types[-3:] == ["text_delta", "text_final", "stage"]
    delta = next(event for event in events if event["type"] == "text_delta")
    final = next(event for event in events if event["type"] == "text_final")
    assert delta["text"] == "streamed answer"
    assert delta["final"] is True
    assert final["text"] == "streamed answer"
    assert events[-1]["stage"] == "ready"
    assert events[-1].get("tts_status") is None
    assert all("hello" not in json.dumps(event) for event in events)
    assert 0 < fake.ttls[f"request_event:{uid}"] <= worker.REQUEST_STAGE_TTL_S
    assert 0 < fake.ttls[f"request_event_seq:{uid}"] <= worker.REQUEST_STAGE_TTL_S


def test_worker_publishes_error_and_cancelled_stage(monkeypatch):
    fake = FakeAsyncRedis()
    uid = "stream-cancel"
    _stage(fake, uid)
    fake.data[f"request_cancel:{uid}"] = "1"
    bot = SimpleNamespace(
        llm=SimpleNamespace(get_response=AsyncMock(return_value="never")),
        persona="derf",
    )
    queue = _queue(fake=fake)
    raw = json.dumps({"unique_id": uid, "message": "hello", "source": "android"})

    asyncio.run(worker._answer_request(queue, raw, "response", bot))

    bot.llm.get_response.assert_not_awaited()
    events = _events(fake, uid)
    types = [event["type"] for event in events]
    assert "error" in types and "stage" in types
    assert next(event for event in events if event["type"] == "error")["code"] == "cancelled"
    assert events[-1]["stage"] == "cancelled"
    assert events[-1]["cancelled"] is True


def test_failed_reply_publishes_error_event(monkeypatch):
    fake = FakeAsyncRedis()
    uid = "stream-failed"
    _stage(fake, uid)
    monkeypatch.setattr(worker, "_publish_result", AsyncMock(return_value=1))
    bot = SimpleNamespace(
        llm=SimpleNamespace(get_response=AsyncMock(side_effect=RuntimeError("down"))),
        persona="derf",
    )
    queue = _queue(fake=fake)
    raw = json.dumps({"unique_id": uid, "message": "hello", "source": "godot"})

    asyncio.run(worker._answer_request(queue, raw, "response", bot))

    events = _events(fake, uid)
    error = next(event for event in events if event["type"] == "error")
    assert error["code"] == "empty_response"
    assert events[-1]["stage"] == "failed"
    assert not any(event["type"] == "text_final" for event in events)


def test_pet_tts_publishes_tts_ready_event(monkeypatch, tmp_path):
    from pathlib import Path

    monkeypatch.setenv("AUDIO_OUTPUT_DIR", str(tmp_path))

    def synthesize(text, voice, path):
        Path(path).write_bytes(b"wav")

    monkeypatch.setattr(worker, "synthesize", synthesize)
    monkeypatch.setattr(worker, "_valid_wav", lambda path: path.is_file())
    fake = FakeAsyncRedis()
    uid = "stream-tts"
    _stage(fake, uid, source="godot", stage="ready", finished_at=time.time())
    queue = _queue(name=worker.PET_TTS_QUEUE, fake=fake)
    raw = json.dumps({
        "unique_id": uid,
        "response": "spoken answer",
        "expires_at": time.time() + 60,
        "attempt": "attempt-1",
    })

    asyncio.run(worker._serve_pet_tts(queue, raw))

    events = _events(fake, uid)
    ready = next(event for event in events if event["type"] == "tts_ready")
    assert ready["status"] == "tts_ready"
    assert ready["url"] == f"/api/tts/{uid}"
    assert events[-1].get("tts_status") == "tts_ready"


def test_request_event_helper_is_bounded_and_validates_types():
    fake = FakeAsyncRedis()

    async def scenario():
        for index in range(5):
            event = await request_events.publish_request_event(
                fake, "bounded-id", "stage", max_events=3, ttl_s=30,
                stage="queued", step=index,
            )
            assert event and event["step"] == index
        assert await request_events.publish_request_event(fake, "bad/id", "stage") is None
        assert await request_events.publish_request_event(fake, "ok", "bogus") is None
        stored = [
            json.loads(item)
            for item in fake.lists["request_event:bounded-id"]
        ]
        assert [item["id"] for item in stored] == [3, 4, 5]
        assert stored[-1]["step"] == 4
        assert fake.ttls["request_event:bounded-id"] == 30
        assert fake.ttls["request_event_seq:bounded-id"] == 30

    asyncio.run(scenario())
