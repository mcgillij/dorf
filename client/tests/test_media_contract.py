import asyncio
import io
import json
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from bot import constants
from bot.media import media_dir
import bot.redis_client as redis_module
from bot.tools import image_generation
from bot.tools.context import ToolContext, build_tool_context, use_tool_context
from bot.tools.links import record_tool_link
from bot.tools.media import (
    collect_tool_media,
    normalize_tool_media,
    record_tool_media,
)
from bot.workers import process_response_worker as worker


def _png(width=16, height=10):
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), (10, 20, 30)).save(buffer, format="PNG")
    return buffer.getvalue()


def _patch_image(monkeypatch, tmp_path):
    image_generation.reset_image_state()
    monkeypatch.setenv("IMAGE_OUTPUT_DIR", str(tmp_path / "generated"))
    monkeypatch.setattr(image_generation, "_missing_assets", lambda: [])
    monkeypatch.setattr(
        image_generation, "_build_workflow", lambda prompt: {"prompt": prompt}
    )
    render = AsyncMock(return_value=[_png()])
    monkeypatch.setattr(image_generation, "_render_comfyui", render)
    return render


def test_image_tool_registers_media_key_file_and_collector_descriptor(
    monkeypatch, tmp_path, caplog
):
    caplog.set_level(logging.DEBUG)
    _patch_image(monkeypatch, tmp_path)
    prompt_marker = "private-media-prompt-marker"
    context = ToolContext(user_id=7, source="android", request_id="req-media-1")
    with use_tool_context(context), collect_tool_media() as media:
        result = image_generation.generate_image(prompt_marker)
    assert "Image generated:" in result
    assert prompt_marker not in result
    assert prompt_marker not in caplog.text
    assert len(media) == 1
    descriptor = media[0]
    media_id = descriptor["id"]
    assert descriptor == {
        "id": media_id,
        "url": f"/api/media/{media_id}",
        "kind": "image",
        "mime": "image/png",
        "bytes": len(_png()),
        "width": 16,
        "height": 10,
    }
    raw = redis_module.redis_client.get(f"{constants.MEDIA_KEY_PREFIX}:{media_id}")
    assert raw is not None
    assert 0 < redis_module.redis_client.ttl(f"{constants.MEDIA_KEY_PREFIX}:{media_id}") <= constants.MEDIA_OUTPUT_TTL_S
    meta = json.loads(raw)
    assert meta["media_id"] == media_id
    assert meta["request_id"] == "req-media-1"
    assert meta["mime"] == "image/png"
    assert "path" not in meta
    assert str(media_dir()) not in raw
    assert prompt_marker not in raw
    stored = media_dir() / f"{media_id}.png"
    assert stored.is_file()
    assert stored.read_bytes() == _png()
    assert str(media_dir()) not in caplog.text
    image_generation.reset_image_state()


def test_image_tool_media_failure_keeps_human_result_and_logs_no_paths(
    monkeypatch, tmp_path, caplog
):
    caplog.set_level(logging.DEBUG)
    _patch_image(monkeypatch, tmp_path)
    monkeypatch.setattr(constants, "MEDIA_MAX_BYTES", 10)
    with collect_tool_media() as media:
        result = image_generation.generate_image("tiny limit")
    assert "Image generated:" in result
    assert media == []
    assert "tool.image_media_failed" in caplog.text
    assert str(media_dir()) not in caplog.text
    assert "ValueError" in caplog.text
    image_generation.reset_image_state()


def test_tool_media_collector_is_request_scoped_and_bounded():
    valid = {
        "id": "media123",
        "url": "/api/media/media123",
        "kind": "image",
        "mime": "image/png",
        "bytes": 100,
        "width": 16,
        "height": 10,
    }
    with collect_tool_media() as media:
        record_tool_media(valid)
        record_tool_media({**valid})  # duplicate id ignored
        record_tool_media({**valid, "id": "bad/id"})
        record_tool_media({**valid, "id": "other123", "url": "https://evil.invalid/x"})
        record_tool_media({**valid, "id": "other123", "mime": "image/svg+xml"})
        record_tool_media({**valid, "id": "other123", "bytes": constants.MEDIA_MAX_BYTES + 1})
        record_tool_media({**valid, "id": "other123", "width": constants.MEDIA_MAX_DIMENSION + 1})
        for index in range(10):
            extra_id = f"extra{index}"
            record_tool_media(
                {**valid, "id": extra_id, "url": f"/api/media/{extra_id}"}
            )
    assert len(media) == constants.MEDIA_MAX_REQUEST_ATTACHMENTS
    assert media[0]["id"] == "media123"
    record_tool_media({**valid, "id": "outside123"})
    assert len(media) == constants.MEDIA_MAX_REQUEST_ATTACHMENTS
    normalized = normalize_tool_media([valid, valid, {**valid, "id": "bad/id"}])
    assert normalized == [valid]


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
        return 1


def _queue(fake):
    return SimpleNamespace(
        name="response_queue",
        stage="text_response",
        redis=fake,
        inflight="response_queue:inflight",
        settle=AsyncMock(),
    )


def _stage(fake, uid, source="android"):
    fake.data[f"request_stage:{uid}"] = json.dumps(
        {
            "request_id": uid,
            "stage": "queued",
            "source": source,
            "client": source,
            "queue": "response_queue",
            "queued_at": time.time() - 2,
            "updated_at": time.time() - 2,
            "cancelled": False,
        }
    )


def test_worker_mobile_result_includes_registered_media_without_private_logs(
    monkeypatch, tmp_path, caplog
):
    caplog.set_level(logging.DEBUG)
    _patch_image(monkeypatch, tmp_path)
    publish = AsyncMock(return_value=1)
    monkeypatch.setattr(worker, "_publish_result", publish)
    monkeypatch.setattr(worker, "uses_tools", lambda _message: True)
    prompt_marker = "private-worker-image-prompt"

    async def fake_query(message, *, allow_diagnostics=False):
        assert prompt_marker in message
        return image_generation.generate_image(prompt_marker)

    monkeypatch.setattr(worker, "query_with_tools", fake_query)
    fake = FakeAsyncRedis()
    uid = "media-worker-1"
    _stage(fake, uid)
    queue = _queue(fake)
    bot = SimpleNamespace(
        llm=SimpleNamespace(get_response=AsyncMock(return_value="unused")),
        persona="derf",
    )
    raw = json.dumps(
        {
            "unique_id": uid,
            "message": prompt_marker,
            "source": "android",
            "language": "en",
        }
    )
    asyncio.run(worker._answer_request(queue, raw, "response", bot))
    result = json.loads(publish.await_args.args[3])
    assert result["speech_on_demand"] is True
    assert "Image generated:" in result["response"]
    assert len(result["media"]) == 1
    descriptor = result["media"][0]
    media_id = descriptor["id"]
    assert descriptor["url"] == f"/api/media/{media_id}"
    assert descriptor["kind"] == "image"
    assert descriptor["mime"] == "image/png"
    assert (descriptor["width"], descriptor["height"]) == (16, 10)
    assert redis_module.redis_client.get(f"{constants.MEDIA_KEY_PREFIX}:{media_id}") is not None
    meta = json.loads(redis_module.redis_client.get(f"{constants.MEDIA_KEY_PREFIX}:{media_id}"))
    assert meta["request_id"] == uid
    assert (media_dir() / f"{media_id}.png").is_file()
    assert prompt_marker not in caplog.text
    assert str(media_dir()) not in caplog.text
    assert str(tmp_path) not in caplog.text
    image_generation.reset_image_state()


def test_worker_attachment_markers_context_and_privacy(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    publish = AsyncMock(return_value=1)
    monkeypatch.setattr(worker, "_publish_result", publish)
    monkeypatch.setattr(worker, "uses_tools", lambda _message: False)
    monkeypatch.setattr(worker, "model_tool_selection_enabled", lambda: False)
    attachment = {
        "attachment_id": "attachment123",
        "media_id": "attachment123",
        "kind": "image",
        "mime": "image/png",
        "bytes": 123,
        "width": 16,
        "height": 10,
        "name": "private-photo-name.png",
        "expires_at": int(time.time()) + 600,
    }
    seen = []

    async def respond(message, **kwargs):
        seen.append(message)
        return "I received an image attachment."

    fake = FakeAsyncRedis()
    uid = "attach-worker-1"
    _stage(fake, uid)
    queue = _queue(fake)
    bot = SimpleNamespace(
        llm=SimpleNamespace(get_response=AsyncMock(side_effect=respond)),
        persona="derf",
    )
    raw = json.dumps(
        {
            "unique_id": uid,
            "message": "what is this?",
            "source": "android",
            "language": "en",
            "attachments": [attachment],
        }
    )
    asyncio.run(worker._answer_request(queue, raw, "response", bot))
    assert len(seen) == 1
    prompt = seen[0]
    assert prompt.startswith("what is this?")
    assert "private-photo-name.png (image/png, 16x10, 123 bytes)" in prompt
    assert "pixel/vision inspection is not available" in prompt
    assert "attachment123" not in prompt
    private_path = str(media_dir())
    assert private_path not in prompt
    result = json.loads(publish.await_args.args[3])
    assert "media" not in result
    assert private_path not in caplog.text

    context = build_tool_context(
        {
            "unique_id": "ctx-attach",
            "source": "android",
            "attachments": [attachment],
        },
        "derf",
        None,
    )
    assert context.attachments == (
        {
            "attachment_id": "attachment123",
            "media_id": "attachment123",
            "kind": "image",
            "mime": "image/png",
            "bytes": 123,
            "width": 16,
            "height": 10,
            "name": "private-photo-name.png",
        },
    )


@pytest.mark.parametrize(
    "bad_attachment",
    [
        {"kind": "audio"},
        {"mime": "image/svg+xml"},
        {"bytes": 0},
        {"bytes": constants.MEDIA_MAX_BYTES + 1},
        {"width": 0},
        {"width": constants.MEDIA_MAX_DIMENSION + 1},
        {"name": "x" * 129},
    ],
)
def test_worker_invalid_attachments_deadletter(monkeypatch, bad_attachment):
    monkeypatch.setattr(worker, "_publish_result", AsyncMock(return_value=1))
    fake = FakeAsyncRedis()
    queue = _queue(fake)
    bot = SimpleNamespace(
        llm=SimpleNamespace(get_response=AsyncMock()),
        persona="derf",
    )
    attachment = {
        "attachment_id": "attachbad",
        "media_id": "attachbad",
        "kind": "image",
        "mime": "image/png",
        "bytes": 100,
        "width": 16,
        "height": 10,
    }
    attachment.update(bad_attachment)
    raw = json.dumps(
        {
            "unique_id": "bad-attach",
            "message": "hello",
            "source": "android",
            "attachments": [attachment],
        }
    )
    asyncio.run(worker._answer_request(queue, raw, "response", bot))
    bot.llm.get_response.assert_not_awaited()
    assert queue.settle.await_args.args[1] == worker.VOICE_RESPONSE_DEAD_QUEUE


def test_worker_desktop_stays_plain_text_even_with_tool_media(monkeypatch):
    publish = AsyncMock(return_value=1)
    monkeypatch.setattr(worker, "_publish_result", publish)
    monkeypatch.setattr(worker, "uses_tools", lambda _message: True)
    descriptor = {
        "id": "deskmedia",
        "url": "/api/media/deskmedia",
        "kind": "image",
        "mime": "image/png",
        "bytes": 100,
        "width": 16,
        "height": 10,
    }

    async def fake_query(message, *, allow_diagnostics=False):
        record_tool_link("https://example.org/source")
        record_tool_media(descriptor)
        return "desktop image answer"

    monkeypatch.setattr(worker, "query_with_tools", fake_query)
    fake = FakeAsyncRedis()
    queue = _queue(fake)
    bot = SimpleNamespace(
        llm=SimpleNamespace(get_response=AsyncMock()),
        persona="derf",
    )
    raw = json.dumps(
        {
            "unique_id": "desk-media",
            "message": "draw something",
            "source": "godot",
            "speech": False,
        }
    )
    asyncio.run(worker._answer_request(queue, raw, "response", bot))
    assert publish.await_args.args[3] == "desktop image answer"
