import asyncio
import json
import time
from hashlib import sha256
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot import lms, processing, utilities
from bot.workers import process_response_worker as worker
from bot.workers.process_summarizer_worker import _summarize


def queue(name="response_queue"):
    return SimpleNamespace(name=name, redis=SimpleNamespace(exists=AsyncMock(return_value=False), set=AsyncMock()))


def test_discord_scope_and_stateless_private_calls(monkeypatch):
    redis = Mock()
    monkeypatch.setattr(processing, "redis_client", redis)
    monkeypatch.setattr(worker, "_publish_result", AsyncMock())
    calls = []

    async def fake_get_response(self, message, **kwargs):
        calls.append((message, kwargs))
        return "hello"

    monkeypatch.setattr(utilities.LLMClient, "get_response", fake_get_response)
    bot = SimpleNamespace(llm=utilities.LLMClient("derf"))
    scopes = [
        (1, 2, 3),
        (1, 2, 3),
        (1, 4, 3),
        (1, 2, 5),
        (6, 2, 3),
        (None, 7, 3),
    ]

    async def scenario():
        for guild, channel, author in scopes:
            ctx = SimpleNamespace(
                guild=SimpleNamespace(id=guild),
                channel=SimpleNamespace(id=channel),
                author=SimpleNamespace(id=author, display_name=f"user{author}"),
            )
            await processing.queue_derf_message_processing(ctx, "hello")
            raw = redis.eval.call_args.args[-1]
            queued = json.loads(raw)
            assert queued["discord_guild_id"] == guild
            assert queued["discord_channel_id"] == channel
            assert queued["discord_author_id"] == author
            assert queued["discord_author_name"] == f"user{author}"
            await worker._answer_request(queue(), raw, "response", bot)
        for source in ("android", "android", "godot", "text"):
            raw = json.dumps({
                "unique_id": "test",
                "message": "hello",
                "source": source,
                "discord_session": "0" * 64,
            })
            await worker._answer_request(queue(), raw, "response", bot)
        await bot.llm.get_response("voice")
        await bot.llm.get_response("voice")

    asyncio.run(scenario())
    assert len(calls) == 12

    text_calls = calls[: len(scopes)]
    expected_ids = [
        sha256(f"response_queue:{guild}:{channel}:{author}".encode()).hexdigest()
        for guild, channel, author in scopes
    ]
    actual_ids = [kwargs["conversation_id"] for _, kwargs in text_calls]
    assert actual_ids == expected_ids
    assert actual_ids[0] == actual_ids[1]
    assert len(set(actual_ids)) == 5
    for (message, kwargs), (guild, channel, author) in zip(
        text_calls, scopes, strict=True
    ):
        assert message == "hello"
        assert kwargs["guild_id"] == guild
        assert kwargs["channel_id"] == channel
        assert kwargs["user_id"] == author
        assert kwargs["author_name"] == f"user{author}"
        assert kwargs["source"] == "text"
        assert kwargs["turn_id"]
        assert "session_id" not in kwargs

    stateless = calls[len(scopes):]
    assert len(stateless) == 6
    assert all(kwargs == {} for _, kwargs in stateless)


def test_legacy_text_job_without_new_metadata_uses_session(monkeypatch):
    monkeypatch.setattr(worker, "_publish_result", AsyncMock())
    get_response = AsyncMock(return_value="legacy reply")
    bot = SimpleNamespace(llm=SimpleNamespace(get_response=get_response))
    session = "a" * 64
    raw = json.dumps({"unique_id": "legacy", "message": "hello", "discord_session": session})

    asyncio.run(worker._answer_request(queue(), raw, "response", bot))

    get_response.assert_awaited_once_with(
        "hello",
        conversation_id=session,
        turn_id="legacy",
        guild_id=None,
        channel_id=None,
        user_id=None,
        author_name=None,
        source="text",
    )


def test_stalled_tool_does_not_block_quick_check_or_start_late_fallback(monkeypatch):
    started = asyncio.Event()
    publish = AsyncMock()
    monkeypatch.setattr(worker, "_publish_result", publish)

    async def stall(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(worker, "query_with_tools", stall)
    check = AsyncMock(return_value=("ok", {"rows": []}))
    monkeypatch.setitem(worker.CHECKS, "gpu load", ("checking_gpu", check))
    bot = SimpleNamespace(llm=SimpleNamespace(get_response=AsyncMock()))

    async def scenario():
        raw = json.dumps({"unique_id": "slow", "message": "container logs", "deadline": time.time() + 0.1})
        slow = asyncio.create_task(worker._answer_request(queue(), raw, "response", bot))
        await asyncio.wait_for(started.wait(), 1)
        card = json.dumps({"unique_id": "fast", "message": "GPU load", "source": "android",
                           "allow_diagnostics": True})
        await worker._answer_request(queue(worker.PET_CHECK_QUEUE), card, "response", bot)
        assert not slow.done()
        assert json.loads(publish.await_args.args[3])["response"] == "ok"
        await asyncio.wait_for(slow, 1)
        assert publish.await_args.args[3] == ""
        expired = json.dumps({"unique_id": "expired", "message": "hello", "deadline": time.time() - 1})
        await worker._answer_request(queue(), expired, "response", bot)
        bot.llm.get_response.assert_not_called()

    asyncio.run(scenario())


def test_cancelled_tool_holds_slot_until_actual_thread_finishes():
    release = Event()
    entered = [Event(), Event()]

    def run(index):
        entered[index].set()
        release.wait(3)

    async def scenario():
        calls = [asyncio.create_task(lms._run_tool_call(lambda i=i: run(i))) for i in range(2)]
        try:
            for event in entered:
                assert await asyncio.to_thread(event.wait, 1)
            for call in calls:
                call.cancel()
            await asyncio.gather(*calls, return_exceptions=True)
            with pytest.raises(RuntimeError, match="capacity"):
                await lms._run_tool_call(lambda: 0)
        finally:
            release.set()

    asyncio.run(scenario())


def test_summarizer_drops_expired_work_and_bounds_generation():
    async def generate(text):
        if text == "stall":
            await asyncio.Event().wait()
        return text

    generate_mock = AsyncMock(side_effect=generate)
    bot = SimpleNamespace(llm=SimpleNamespace(get_summarizer_response=generate_mock))

    async def scenario():
        assert await _summarize({"message": "old", "deadline": time.time() - 1}, bot) is None
        generate_mock.assert_not_called()
        assert await _summarize({"message": "stall", "deadline": time.time() + 0.05}, bot) is None
        assert await _summarize({"message": "next", "deadline": time.time() + 1}, bot) == "next"

    asyncio.run(asyncio.wait_for(scenario(), 1))


def test_summary_budget_includes_enqueue_and_preserves_full_fallback(monkeypatch, caplog):
    from bot.pipelines import unified

    async def stall(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(unified, "_redis_lpush", stall)
    monkeypatch.setattr(unified, "SUMMARIZER_MAX_WAIT_S", 0.05)
    text = "a" * 1500

    async def scenario():
        return await asyncio.wait_for(unified.summarize_if_needed(
            response_text=text, unique_id="late", summarizer_queue="test",
            ctx=unified.RequestContext("trace"),
        ), 1)

    assert asyncio.run(scenario()) == text
    assert "fallback_chars=1500" in caplog.text
    assert text not in caplog.text
