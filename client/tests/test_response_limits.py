import asyncio
import json
import time
from hashlib import sha256
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot import config, history, lms, memory, processing, utilities
from bot.workers import process_response_worker as worker
from bot.workers.process_summarizer_worker import _summarize


def queue(name="response_queue"):
    return SimpleNamespace(name=name, redis=SimpleNamespace(exists=AsyncMock(return_value=False), set=AsyncMock()))


@pytest.fixture
def isolated_memory_db(tmp_path, monkeypatch):
    db_path = str(tmp_path / "chat.db")
    monkeypatch.setattr(config, "CHAT_HISTORY_DB", db_path)
    return db_path


def _text_ctx(guild, channel, author):
    return SimpleNamespace(
        guild=SimpleNamespace(id=guild),
        channel=SimpleNamespace(id=channel),
        author=SimpleNamespace(id=author, display_name=f"user{author}"),
    )


def test_default_memory_off_keeps_requests_stateless(monkeypatch, isolated_memory_db):
    redis = Mock()
    monkeypatch.setattr(processing, "redis_client", redis)
    monkeypatch.setattr(worker, "_publish_result", AsyncMock())
    calls = []

    async def fake_get_response(self, message, **kwargs):
        calls.append((message, kwargs))
        return "hello"

    monkeypatch.setattr(utilities.LLMClient, "get_response", fake_get_response)
    bot = SimpleNamespace(llm=utilities.LLMClient("derf"), persona="derf")

    async def scenario():
        for guild, channel, author in [(1, 2, 3), (1, 4, 3), (6, 2, 3)]:
            ctx = _text_ctx(guild, channel, author)
            await processing.queue_derf_message_processing(ctx, "hello")
            raw = redis.eval.call_args.args[-1]
            queued = json.loads(raw)
            assert queued["discord_guild_id"] == guild
            assert queued["discord_channel_id"] == channel
            assert queued["discord_author_id"] == author
            assert queued["discord_author_name"] == f"user{author}"
            await worker._answer_request(queue(), raw, "response", bot)
        for payload in [
            {"unique_id": "android", "message": "hello", "source": "android", "session_id": "abc"},
            {"unique_id": "godot", "message": "hello", "source": "godot", "session_id": "abc"},
            {"unique_id": "legacy", "message": "hello", "discord_session": "0" * 64},
        ]:
            await worker._answer_request(queue(), json.dumps(payload), "response", bot)

    asyncio.run(scenario())
    assert len(calls) == 6
    assert all(message == "hello" and kwargs == {} for message, kwargs in calls)


def test_legacy_text_job_without_new_metadata_stays_stateless(monkeypatch, isolated_memory_db):
    monkeypatch.setattr(worker, "_publish_result", AsyncMock())
    get_response = AsyncMock(return_value="legacy reply")
    bot = SimpleNamespace(llm=SimpleNamespace(get_response=get_response), persona="derf")
    raw = json.dumps({
        "unique_id": "legacy",
        "message": "hello",
        "discord_session": "a" * 64,
    })

    asyncio.run(worker._answer_request(queue(), raw, "response", bot))

    get_response.assert_awaited_once_with("hello")


def test_text_memory_user_mode_scopes_each_author(monkeypatch, isolated_memory_db):
    redis = Mock()
    monkeypatch.setattr(processing, "redis_client", redis)
    monkeypatch.setattr(worker, "_publish_result", AsyncMock())
    calls = []

    async def fake_get_response(self, message, **kwargs):
        calls.append((message, kwargs))
        return "hello"

    monkeypatch.setattr(utilities.LLMClient, "get_response", fake_get_response)
    bot = SimpleNamespace(llm=utilities.LLMClient("derf"), persona="derf")
    scopes = [
        (10, 20, 30),
        (10, 20, 30),
        (10, 21, 30),
        (10, 20, 31),
        (11, 20, 30),
    ]
    for guild, channel, _author in scopes:
        memory.set_text_mode("derf", guild, channel, "user")
    queued_ids = []

    async def scenario():
        for guild, channel, author in scopes:
            ctx = _text_ctx(guild, channel, author)
            await processing.queue_derf_message_processing(ctx, "hello")
            raw = redis.eval.call_args.args[-1]
            queued_ids.append(json.loads(raw)["unique_id"])
            await worker._answer_request(queue(), raw, "response", bot)

    asyncio.run(scenario())
    assert len(calls) == len(scopes)
    expected_ids = [
        sha256(f"response_queue:{guild}:{channel}:{author}".encode()).hexdigest()
        for guild, channel, author in scopes
    ]
    actual_ids = [kwargs["conversation_id"] for _, kwargs in calls]
    assert actual_ids == expected_ids
    assert actual_ids[0] == actual_ids[1]
    assert len(set(actual_ids)) == 4
    for index, ((message, kwargs), (guild, channel, author)) in enumerate(
        zip(calls, scopes, strict=True)
    ):
        assert message == "hello"
        assert kwargs["guild_id"] == guild
        assert kwargs["channel_id"] == channel
        assert kwargs["user_id"] == author
        assert kwargs["author_name"] == f"user{author}"
        assert kwargs["source"] == "text"
        assert kwargs["turn_id"] == queued_ids[index]
        assert "session_id" not in kwargs


def test_text_memory_channel_mode_shares_conversation_across_authors(
    monkeypatch, isolated_memory_db
):
    redis = Mock()
    monkeypatch.setattr(processing, "redis_client", redis)
    monkeypatch.setattr(worker, "_publish_result", AsyncMock())
    calls = []

    async def fake_get_response(self, message, **kwargs):
        calls.append((message, kwargs))
        return "hello"

    monkeypatch.setattr(utilities.LLMClient, "get_response", fake_get_response)
    bot = SimpleNamespace(llm=utilities.LLMClient("derf"), persona="derf")
    memory.set_text_mode("derf", 50, 60, "channel")
    scopes = [(50, 60, 70), (50, 60, 71)]
    queued_ids = []

    async def scenario():
        for guild, channel, author in scopes:
            ctx = _text_ctx(guild, channel, author)
            await processing.queue_derf_message_processing(ctx, "hello")
            raw = redis.eval.call_args.args[-1]
            queued_ids.append(json.loads(raw)["unique_id"])
            await worker._answer_request(queue(), raw, "response", bot)

    asyncio.run(scenario())
    expected_id = sha256(b"response_queue:50:60").hexdigest()
    assert len(calls) == len(scopes)
    for index, ((message, kwargs), (guild, channel, author)) in enumerate(
        zip(calls, scopes, strict=True)
    ):
        assert message == "hello"
        assert kwargs["conversation_id"] == expected_id
        assert kwargs["guild_id"] == guild
        assert kwargs["channel_id"] == channel
        assert kwargs["user_id"] == author
        assert kwargs["author_name"] == f"user{author}"
        assert kwargs["source"] == "text"
        assert kwargs["turn_id"] == queued_ids[index]


def test_pet_memory_scopes_valid_session_and_source(monkeypatch, isolated_memory_db):
    monkeypatch.setattr(worker, "_publish_result", AsyncMock())
    get_response = AsyncMock(return_value="hello")
    bot = SimpleNamespace(llm=SimpleNamespace(get_response=get_response), persona="derf")
    memory.set_pet_mode("derf", "pet")

    async def scenario():
        await worker._answer_request(queue(), json.dumps({
            "unique_id": "pet1",
            "message": "hello",
            "source": "godot",
            "session_id": "abc",
        }), "response", bot)

    asyncio.run(scenario())
    get_response.assert_awaited_once_with(
        "hello",
        conversation_id=sha256(b"pet:derf:godot:abc").hexdigest(),
        turn_id="pet1",
        guild_id=None,
        channel_id=None,
        user_id=None,
        author_name=None,
        source="godot",
    )


def test_pet_memory_invalid_session_or_mode_off_is_stateless(monkeypatch, isolated_memory_db):
    monkeypatch.setattr(worker, "_publish_result", AsyncMock())
    get_response = AsyncMock(return_value="hello")
    bot = SimpleNamespace(llm=SimpleNamespace(get_response=get_response), persona="derf")

    async def scenario():
        memory.set_pet_mode("derf", "pet")
        await worker._answer_request(queue(), json.dumps({
            "unique_id": "bad",
            "message": "hello",
            "source": "godot",
            "session_id": "bad/session",
        }), "response", bot)
        await worker._answer_request(queue(), json.dumps({
            "unique_id": "missing",
            "message": "hello",
            "source": "godot",
        }), "response", bot)
        memory.set_pet_mode("derf", "none")
        await worker._answer_request(queue(), json.dumps({
            "unique_id": "off",
            "message": "hello",
            "source": "android",
            "session_id": "abc",
        }), "response", bot)

    asyncio.run(scenario())
    assert get_response.await_count == 3
    for call in get_response.await_args_list:
        assert call.args == ("hello",)
        assert call.kwargs == {}


def test_mobile_context_falls_back_only_without_stored_history(monkeypatch, isolated_memory_db):
    monkeypatch.setattr(worker, "_publish_result", AsyncMock())
    get_response = AsyncMock(return_value="hello")
    bot = SimpleNamespace(llm=SimpleNamespace(get_response=get_response), persona="derf")
    memory.set_pet_mode("derf", "pet")
    with_history = "sess-history"
    without_history = "sess-new"
    conv_with = sha256(f"pet:derf:android:{with_history}".encode()).hexdigest()
    history.record_exchange(
        conv_with, "derf", "Earlier Q?", "Earlier A.", source="android",
    )
    context = {"question": "Earlier Q?", "answer": "Earlier A."}

    async def scenario():
        await worker._answer_request(queue(), json.dumps({
            "unique_id": "turn-1",
            "message": "follow up",
            "source": "android",
            "session_id": with_history,
            "context": context,
        }), "response", bot)
        await worker._answer_request(queue(), json.dumps({
            "unique_id": "turn-2",
            "message": "follow up",
            "source": "android",
            "session_id": without_history,
            "context": context,
        }), "response", bot)

    asyncio.run(scenario())
    assert get_response.await_count == 2
    first, second = get_response.await_args_list
    assert first.args == ("follow up",)
    assert first.kwargs["conversation_id"] == conv_with
    assert first.kwargs["source"] == "android"
    prefixed = (
        "Earlier question: Earlier Q?\nEarlier reply: Earlier A.\n"
        "Follow-up question: follow up"
    )
    assert second.args == (prefixed,)
    assert second.kwargs["conversation_id"] == sha256(
        f"pet:derf:android:{without_history}".encode()
    ).hexdigest()
    assert second.kwargs["source"] == "android"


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
