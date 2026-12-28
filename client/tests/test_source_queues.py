"""Source/priority queue topology tests for the bot worker and admin views."""

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot import admin_commands, bots, constants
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

    async def eval(self, _script, _count, *args):
        return 1


def _queue(name, fake):
    return SimpleNamespace(
        name=name,
        redis=fake,
        inflight=f"{name}:inflight",
        settle=AsyncMock(),
    )


def _bot(response="hello"):
    return SimpleNamespace(
        llm=SimpleNamespace(get_response=AsyncMock(return_value=response)),
        persona="derf",
    )


def test_source_queue_constants_match_contract():
    assert constants.RESPONSE_QUEUE == constants.QUEUE_SOURCES["discord"]
    assert constants.ANDROID_RESPONSE_QUEUE == constants.QUEUE_SOURCES["android"]
    assert constants.DESKTOP_RESPONSE_QUEUE == constants.QUEUE_SOURCES["desktop"]
    assert constants.PET_CHECK_QUEUE == constants.QUEUE_SOURCES["quick"]
    assert constants.DERF_RESPONSE_KEY_PREFIX == constants.RESPONSE_QUEUE
    assert len(set(constants.QUEUE_SOURCES.values())) == 4


def test_response_queue_wrappers_use_one_distinct_queue_each(monkeypatch):
    calls = []

    async def fake_process(queue_name, response_key_prefix, bot):
        calls.append((queue_name, response_key_prefix, bot))

    monkeypatch.setattr(worker, "process_response_queue", fake_process)
    bot = object()

    async def scenario():
        await worker.process_derf_response_queue(bot)
        await worker.process_android_response_queue(bot)
        await worker.process_desktop_response_queue(bot)
        await worker.process_pet_check_queue(bot)
        await worker.process_nic_response_queue(bot)

    asyncio.run(scenario())
    assert calls == [
        (constants.RESPONSE_QUEUE, constants.DERF_RESPONSE_KEY, bot),
        (constants.ANDROID_RESPONSE_QUEUE, constants.DERF_RESPONSE_KEY, bot),
        (constants.DESKTOP_RESPONSE_QUEUE, constants.DERF_RESPONSE_KEY, bot),
        (constants.PET_CHECK_QUEUE, constants.DERF_RESPONSE_KEY, bot),
        (constants.NIC_RESPONSE_KEY_PREFIX, constants.NIC_RESPONSE_KEY, bot),
    ]
    assert len({entry[0] for entry in calls}) == len(calls)


def test_derf_bot_spawns_each_source_consumer_once(monkeypatch):
    async def base_on_ready(self):
        return None

    monkeypatch.setattr(bots.BaseBot, "on_ready", base_on_ready)
    bot = object.__new__(bots.DerfBot)
    bot.name = "derfbot"
    bot.persona = "derf"
    bot._workers_started = False
    bot._BotBase__extensions = {name: object() for name in bots.EXTENTIONS}
    bot.get_cog = lambda _name: object()
    bot.voice_session = SimpleNamespace(reconcile=AsyncMock())
    spawn = Mock()
    bot.spawn_workers = spawn

    async def scenario():
        await bot.on_ready()
        await bot.on_ready()

    asyncio.run(scenario())
    spawn.assert_called_once()
    factories = dict(spawn.call_args.args[0])
    assert len(factories) == len(spawn.call_args.args[0])
    assert "derf_response_worker" in factories
    assert "pet_android_worker" in factories
    assert "pet_desktop_worker" in factories
    assert "pet_checks" in factories
    assert "pet_tts_worker" in factories
    assert factories["derf_response_worker"] is worker.process_derf_response_queue
    assert factories["pet_android_worker"] is worker.process_android_response_queue
    assert factories["pet_desktop_worker"] is worker.process_desktop_response_queue
    assert factories["pet_checks"] is worker.process_pet_check_queue
    for factory in (
        worker.process_derf_response_queue,
        worker.process_android_response_queue,
        worker.process_desktop_response_queue,
        worker.process_pet_check_queue,
        worker.pet_tts_task,
    ):
        assert list(factories.values()).count(factory) == 1


@pytest.mark.parametrize(
    "queue_name,source,result_prefix,expects_audio",
    [
        (constants.DESKTOP_RESPONSE_QUEUE, "godot", "pet_response", True),
        (constants.ANDROID_RESPONSE_QUEUE, "android", "pet_result", False),
        # Old pet jobs left on the Discord/legacy response queue still work.
        (constants.RESPONSE_QUEUE, "godot", "pet_response", True),
        (constants.RESPONSE_QUEUE, "android", "pet_result", False),
    ],
)
def test_worker_serves_source_and_legacy_jobs_with_correct_keys(
    monkeypatch, queue_name, source, result_prefix, expects_audio
):
    fake = FakeAsyncRedis()
    queue = _queue(queue_name, fake)
    publish = AsyncMock(return_value=1)
    monkeypatch.setattr(worker, "_publish_result", publish)
    monkeypatch.setattr(worker, "uses_tools", lambda _message: False)
    monkeypatch.setattr(worker, "model_tool_selection_enabled", lambda: False)
    uid = f"job-{source}-{queue_name}"
    now = time.time()
    if source == "android":
        fake.data[f"pet_stage:{uid}"] = "queued"
    raw = json.dumps({
        "unique_id": uid,
        "message": "hello",
        "source": source,
        "queued_at": now,
        "deadline": now + 120,
    })
    bot = _bot(f"{source} answer")

    asyncio.run(worker._answer_request(queue, raw, "response", bot))

    assert publish.await_args.args[2] == f"{result_prefix}:{uid}"
    if result_prefix == "pet_response":
        assert publish.await_args.args[3] == f"{source} answer"
    else:
        result = json.loads(publish.await_args.args[3])
        assert result == {
            "response": f"{source} answer",
            "speech_on_demand": True,
        }
    pet_audio = publish.await_args.kwargs.get("pet_audio")
    if expects_audio:
        audio = json.loads(pet_audio)
        assert audio["unique_id"] == uid
        assert audio["response"] == f"{source} answer"
    else:
        assert pet_audio is None

    stage = json.loads(fake.data[f"request_stage:{uid}"])
    assert stage["stage"] == "ready"
    assert stage["source"] == source
    assert stage["queue"] == queue_name
    if source == "godot":
        assert stage["tts_status"] == "tts_queued"
    if source == "android":
        assert fake.data[f"pet_stage:{uid}"] in ("working", "queued")


def test_admin_health_and_requeue_recognize_source_queues():
    for queue in (
        constants.RESPONSE_QUEUE,
        constants.ANDROID_RESPONSE_QUEUE,
        constants.DESKTOP_RESPONSE_QUEUE,
        constants.PET_CHECK_QUEUE,
    ):
        assert queue in admin_commands.RESPONSE_QUEUES
        assert queue in admin_commands.HEALTH_QUEUES
        assert queue in admin_commands.WORKER_READY_QUEUES

    for queue in (constants.ANDROID_RESPONSE_QUEUE, constants.DESKTOP_RESPONSE_QUEUE):
        dead = json.dumps({
            "raw": json.dumps({"unique_id": "u1", "message": "hi"}),
            "queue": queue,
            "stage": "text_response",
        })
        destination, payload, error = admin_commands.build_requeue_payload(
            dead, "response", "derf"
        )
        assert error is None
        assert destination == queue
        assert json.loads(payload)["unique_id"] == "u1"
