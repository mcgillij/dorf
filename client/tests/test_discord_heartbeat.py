import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bot import bots


def test_discord_heartbeat_publishes_timestamp_and_clears_on_cancel(monkeypatch):
    published = asyncio.Event()
    fake_redis = SimpleNamespace(set=AsyncMock(), delete=AsyncMock())

    async def record_set(key, value, *, ex):
        fake_redis.set.recorded = (key, value, ex)
        published.set()

    fake_redis.set.side_effect = record_set
    monkeypatch.setattr(bots, "async_redis_client", fake_redis)

    async def scenario():
        task = asyncio.create_task(
            bots.discord_heartbeat_task(SimpleNamespace(name="derfbot"))
        )
        await asyncio.wait_for(published.wait(), timeout=1)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(scenario())
    key, value, ex = fake_redis.set.recorded
    assert key == "discord_heartbeat:derfbot"
    assert float(value) > 1_000_000_000
    assert ex == bots.WORKER_READY_TTL_S
    fake_redis.delete.assert_awaited_once_with(key)


def test_discord_heartbeat_survives_redis_errors(monkeypatch):
    published = asyncio.Event()
    fake_redis = SimpleNamespace(set=AsyncMock(), delete=AsyncMock())
    fake_redis.set.side_effect = RuntimeError("redis down")
    real_sleep = asyncio.sleep

    async def advance(_delay):
        published.set()
        await real_sleep(0)

    monkeypatch.setattr(bots, "async_redis_client", fake_redis)
    monkeypatch.setattr(bots.asyncio, "sleep", advance)

    async def scenario():
        task = asyncio.create_task(
            bots.discord_heartbeat_task(SimpleNamespace(name="nic_bot"))
        )
        await asyncio.wait_for(published.wait(), timeout=1)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(scenario())
    fake_redis.set.assert_awaited()
    fake_redis.delete.assert_awaited_once()
