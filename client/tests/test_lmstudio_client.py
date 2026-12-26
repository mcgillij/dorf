"""Tests for direct LM Studio chat, history, retries, and private logging."""

import asyncio
import logging
import sqlite3
import time
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock
from types import SimpleNamespace

import pytest

from bot import config, history, lms, utilities
from bot.prompts import load_prompt
from bot.utilities import LLMClient, LLMRequestError


@pytest.fixture(autouse=True)
def isolated_history(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CHAT_HISTORY_DB", str(tmp_path / "chat.db"))
    monkeypatch.setattr(config, "CHAT_HISTORY_MAX_MESSAGES", 40)
    monkeypatch.setattr(config, "CHAT_HISTORY_MAX_AGE_DAYS", 14.0)
    monkeypatch.setattr(config, "CHAT_HISTORY_MAX_CHARS", 8000)
    monkeypatch.setattr(config, "CHAT_HISTORY_RETENTION_DAYS", 90.0)
    monkeypatch.setattr(utilities, "_RETRY_BACKOFF_S", 0)


def chat_messages(chat):
    """Return [(role, text), ...] from an lmstudio Chat via its history API."""
    return [
        (entry["role"], "".join(part.get("text", "") for part in entry["content"]))
        for entry in chat._get_history()["messages"]
    ]


def test_llm_request_error_is_reexported():
    assert utilities.LLMRequestError is lms.LLMRequestError
    assert issubclass(LLMRequestError, Exception)


def test_system_prompt_and_history_order_and_save(monkeypatch):
    captured = []

    async def fake_respond(chat, *, timeout=None):
        captured.append(chat)
        return "new answer"

    monkeypatch.setattr(lms, "respond_chat", fake_respond)
    conv = "1" * 64
    history.record_exchange(
        conv,
        "derf",
        "old question",
        "old answer",
        guild_id=1,
        channel_id=2,
        user_id=111,
        author_name="OldUser",
        turn_id="old-turn",
        now=int(time.time()) - 100,
    )

    client = LLMClient("derf", prompt="SYSTEM MARKER")
    result = asyncio.run(
        client.get_response(
            "new question",
            conversation_id=conv,
            turn_id="new-turn",
            guild_id=7,
            channel_id=8,
            user_id=222,
            author_name="NewUser",
            source="text",
        )
    )

    assert result == "new answer"
    assert len(captured) == 1
    assert chat_messages(captured[0]) == [
        ("system", "SYSTEM MARKER"),
        ("user", "111: old question"),
        ("assistant", "old answer"),
        ("user", "222: new question"),
    ]

    with closing(sqlite3.connect(config.CHAT_HISTORY_DB)) as conn:
        rows = conn.execute(
            """
            SELECT conversation_id, persona, guild_id, channel_id, user_id,
                   author_name, role, content, source, turn_id
            FROM chat_messages WHERE turn_id = 'new-turn' ORDER BY id
            """
        ).fetchall()
    assert rows == [
        (conv, "derf", 7, 8, 222, "NewUser", "user", "new question", "text", "new-turn"),
        (
            conv,
            "derf",
            7,
            8,
            222,
            "NewUser",
            "assistant",
            "new answer",
            "text",
            "new-turn",
        ),
    ]


def test_default_prompt_loaded_for_persona(monkeypatch):
    captured = []

    async def fake_respond(chat, *, timeout=None):
        captured.append(chat)
        return "ok"

    monkeypatch.setattr(lms, "respond_chat", fake_respond)
    client = LLMClient("nic")
    assert asyncio.run(client.get_response("hello")) == "ok"
    assert chat_messages(captured[0])[0] == ("system", load_prompt("nic"))


def test_stateless_call_does_not_touch_db_or_label_without_user_id(tmp_path, monkeypatch):
    missing_db = tmp_path / "never-created.db"
    monkeypatch.setattr(config, "CHAT_HISTORY_DB", str(missing_db))
    captured = []

    async def fake_respond(chat, *, timeout=None):
        captured.append(chat)
        return "voice reply"

    monkeypatch.setattr(lms, "respond_chat", fake_respond)
    client = LLMClient("derf", prompt="SYS")

    assert asyncio.run(client.get_response("spoken text")) == "voice reply"
    assert asyncio.run(client.get_response("empty conv", conversation_id="")) == "voice reply"
    assert not missing_db.exists()
    assert chat_messages(captured[0]) == [
        ("system", "SYS"),
        ("user", "spoken text"),
    ]
    assert chat_messages(captured[1])[-1] == ("user", "empty conv")


def test_user_label_without_conversation_id(monkeypatch):
    captured = []

    async def fake_respond(chat, *, timeout=None):
        captured.append(chat)
        return "ok"

    monkeypatch.setattr(lms, "respond_chat", fake_respond)
    client = LLMClient("derf", prompt="SYS")
    asyncio.run(client.get_response("hi", user_id=42))
    assert chat_messages(captured[0])[-1] == ("user", "42: hi")


def test_history_without_user_ids_replays_raw_content(monkeypatch):
    captured = []

    async def fake_respond(chat, *, timeout=None):
        captured.append(chat)
        return "ok"

    monkeypatch.setattr(lms, "respond_chat", fake_respond)
    conv = "2" * 64
    history.record_exchange(
        conv, "derf", "raw question", "raw answer", now=int(time.time()) - 10
    )
    client = LLMClient("derf", prompt="SYS")
    asyncio.run(client.get_response("follow up", conversation_id=conv))
    assert chat_messages(captured[0]) == [
        ("system", "SYS"),
        ("user", "raw question"),
        ("assistant", "raw answer"),
        ("user", "follow up"),
    ]


def test_retries_once_on_request_error(monkeypatch):
    calls = []

    async def flaky(chat, *, timeout=None):
        calls.append(chat)
        if len(calls) == 1:
            raise LLMRequestError("transient")
        return "second try"

    monkeypatch.setattr(lms, "respond_chat", flaky)
    client = LLMClient("derf", prompt="SYS")
    assert asyncio.run(client.get_response("hello")) == "second try"
    assert len(calls) == 2


def test_retries_then_raises_without_saving(monkeypatch):
    calls = []

    async def always_fail(chat, *, timeout=None):
        calls.append(chat)
        raise LLMRequestError("still down")

    monkeypatch.setattr(lms, "respond_chat", always_fail)
    client = LLMClient("derf", prompt="SYS")
    with pytest.raises(LLMRequestError):
        asyncio.run(client.get_response("hello", conversation_id="conv"))
    assert len(calls) == 2
    assert history.load_history("conv") == []


def test_config_error_propagates_without_retry(monkeypatch):
    calls = []

    async def bad_model(chat, *, timeout=None):
        calls.append(chat)
        raise lms.LLMConfigError("bosToken missing")

    monkeypatch.setattr(lms, "respond_chat", bad_model)
    client = LLMClient("derf", prompt="SYS")
    with pytest.raises(lms.LLMConfigError):
        asyncio.run(client.get_response("hello", conversation_id="conv"))
    assert len(calls) == 1
    assert history.load_history("conv") == []


@pytest.mark.parametrize("empty", ["", "   ", None])
def test_empty_response_raises_request_error(monkeypatch, empty):
    calls = []

    async def empty_respond(chat, *, timeout=None):
        calls.append(chat)
        return empty

    monkeypatch.setattr(lms, "respond_chat", empty_respond)
    client = LLMClient("derf", prompt="SYS")
    with pytest.raises(LLMRequestError):
        asyncio.run(client.get_response("hello", conversation_id="conv"))
    assert len(calls) == 2
    assert history.load_history("conv") == []


def test_history_failures_do_not_fail_reply_or_leak(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    leaked = "private-history-marker"

    async def fake_respond(chat, *, timeout=None):
        return "reply"

    def broken_load(*args, **kwargs):
        raise RuntimeError(leaked)

    def broken_record(*args, **kwargs):
        raise RuntimeError(leaked)

    monkeypatch.setattr(lms, "respond_chat", fake_respond)
    monkeypatch.setattr(history, "load_history", broken_load)
    monkeypatch.setattr(history, "record_exchange", broken_record)
    client = LLMClient("derf", prompt="SYS")
    assert asyncio.run(client.get_response("hello", conversation_id="conv")) == "reply"
    assert "llm.history_load_failed error=RuntimeError" in caplog.text
    assert "llm.history_save_failed error=RuntimeError" in caplog.text
    assert leaked not in caplog.text


def test_invalid_client_prompt_inputs():
    with pytest.raises(FileNotFoundError):
        LLMClient("no-such-persona")
    with pytest.raises(ValueError):
        LLMClient("derf", prompt="")
    with pytest.raises(ValueError):
        LLMClient("")


def test_summarizer_uses_prompt_and_no_history(monkeypatch, tmp_path):
    captured = []
    db_path = tmp_path / "unused.db"
    monkeypatch.setattr(config, "CHAT_HISTORY_DB", str(db_path))

    async def fake_respond(chat, *, timeout=None):
        captured.append(chat)
        return "short summary"

    monkeypatch.setattr(lms, "respond_chat", fake_respond)
    client = LLMClient("derf", prompt="SYS")
    assert asyncio.run(client.get_summarizer_response("long text")) == "short summary"
    assert chat_messages(captured[0]) == [
        ("system", load_prompt("summarizer")),
        ("user", "long text"),
    ]
    assert not db_path.exists()


@pytest.mark.parametrize("error", [LLMRequestError("x"), lms.LLMConfigError("y")])
def test_summarizer_returns_empty_on_error(monkeypatch, error):
    calls = []

    async def failing(chat, *, timeout=None):
        calls.append(chat)
        raise error

    monkeypatch.setattr(lms, "respond_chat", failing)
    client = LLMClient("derf", prompt="SYS")
    assert asyncio.run(client.get_summarizer_response("text")) == ""
    assert len(calls) == 1


def test_no_private_content_in_logs(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    markers = [
        "private-prompt-marker",
        "private-message-marker",
        "private-answer-marker",
        "private-author-marker",
        "private-error-marker",
        "private-system-marker",
        "private-summary-marker",
        "private-summary-error-marker",
    ]

    async def respond_ok(chat, *, timeout=None):
        return markers[2]

    monkeypatch.setattr(lms, "respond_chat", respond_ok)
    client = LLMClient("derf", prompt=markers[5])
    assert (
        asyncio.run(
            client.get_response(
                markers[1],
                conversation_id="conv",
                user_id=1,
                author_name=markers[3],
            )
        )
        == markers[2]
    )

    async def respond_error(chat, *, timeout=None):
        raise LLMRequestError(f"{markers[4]} {markers[1]} {markers[2]}")

    monkeypatch.setattr(lms, "respond_chat", respond_error)
    with pytest.raises(LLMRequestError):
        asyncio.run(client.get_response(markers[1], conversation_id="conv"))
    assert asyncio.run(client.get_summarizer_response(markers[6])) == ""

    async def respond_summary_error(chat, *, timeout=None):
        raise lms.LLMConfigError(markers[7])

    monkeypatch.setattr(lms, "respond_chat", respond_summary_error)
    assert asyncio.run(client.get_summarizer_response(markers[6])) == ""

    assert "llm.request_failed" in caplog.text
    assert "summarizer.failed error=LLMConfigError" in caplog.text
    for marker in markers:
        assert marker not in caplog.text


def test_respond_chat_uses_model_and_extracts_content(monkeypatch):
    seen = []

    class FakeModel:
        def respond(self, chat):
            seen.append(chat)
            return SimpleNamespace(content="model answer")

    async def get_model():
        return FakeModel()

    monkeypatch.setattr(lms, "get_model", get_model)
    chat = lms.Chat("SYS")
    chat.add_user_message("hello")
    assert asyncio.run(lms.respond_chat(chat)) == "model answer"
    assert seen == [chat]


def test_respond_chat_handles_string_and_dict_results(monkeypatch):
    class FakeModel:
        def __init__(self, result):
            self.result = result

        def respond(self, chat):
            return self.result

    async def get_model_str():
        return FakeModel("plain")

    monkeypatch.setattr(lms, "get_model", get_model_str)
    assert asyncio.run(lms.respond_chat(lms.Chat("SYS"))) == "plain"

    async def get_model_dict():
        return FakeModel({"content": "from dict"})

    monkeypatch.setattr(lms, "get_model", get_model_dict)
    assert asyncio.run(lms.respond_chat(lms.Chat("SYS"))) == "from dict"


def test_recorded_turn_replays_without_calling_model(monkeypatch):
    conv = "3" * 64
    history.record_exchange(
        conv,
        "derf",
        "question",
        "stored answer",
        user_id=7,
        turn_id="saved-turn",
    )
    called = []

    async def fail_respond(chat, *, timeout=None):
        called.append(chat)
        raise AssertionError("model should not be called for a recorded turn")

    monkeypatch.setattr(lms, "respond_chat", fail_respond)
    client = LLMClient("derf", prompt="SYS")
    result = asyncio.run(
        client.get_response("question again", conversation_id=conv, turn_id="saved-turn")
    )
    assert result == "stored answer"
    assert called == []
    with closing(sqlite3.connect(config.CHAT_HISTORY_DB)) as conn:
        count = conn.execute(
            "SELECT count(*) FROM chat_messages WHERE turn_id = 'saved-turn'"
        ).fetchone()[0]
    assert count == 2


def test_get_model_failure_is_retried_once(monkeypatch):
    attempts = []

    async def down():
        attempts.append(1)
        raise RuntimeError("LM Studio down")

    monkeypatch.setattr(lms, "get_model", down)
    with pytest.raises(LLMRequestError):
        asyncio.run(lms.respond_chat(lms.Chat("SYS")))
    assert len(attempts) == 1

    attempts.clear()
    client = LLMClient("derf", prompt="SYS")
    with pytest.raises(LLMRequestError):
        asyncio.run(client.get_response("hello"))
    assert len(attempts) == 2


def test_get_model_config_error_propagates_without_retry(monkeypatch):
    attempts = []

    async def misconfigured():
        attempts.append(1)
        raise lms.LLMConfigError("bosToken missing")

    monkeypatch.setattr(lms, "get_model", misconfigured)
    client = LLMClient("derf", prompt="SYS")
    with pytest.raises(lms.LLMConfigError):
        asyncio.run(client.get_response("hello"))
    assert len(attempts) == 1


def test_respond_chat_bounds_concurrent_model_calls(monkeypatch):
    started = []
    lock = Lock()
    release = Event()
    workers = config.LLM_MAX_CONCURRENCY
    pool = ThreadPoolExecutor(max_workers=workers)
    monkeypatch.setattr(lms, "_chat_pool", pool)

    class BlockingModel:
        def respond(self, chat):
            with lock:
                started.append(chat)
            release.wait(2)
            return SimpleNamespace(content="ok")

    async def get_model():
        return BlockingModel()

    monkeypatch.setattr(lms, "get_model", get_model)

    async def scenario():
        tasks = [
            asyncio.create_task(lms.respond_chat(lms.Chat("SYS"), timeout=2))
            for _ in range(workers + 1)
        ]
        await asyncio.sleep(0.05)
        assert len(started) == workers
        release.set()
        try:
            results = await asyncio.gather(*tasks)
        finally:
            pool.shutdown(wait=True)
        assert results == ["ok"] * (workers + 1)

    asyncio.run(scenario())


def test_respond_chat_config_errors(monkeypatch):
    class BadModel:
        def __init__(self, message):
            self.message = message

        def respond(self, chat):
            raise RuntimeError(self.message)

    for message in ("bosToken missing", "ValidationError: bad"):
        async def _get_model(message=message):
            return BadModel(message)

        monkeypatch.setattr(lms, "get_model", _get_model)
        with pytest.raises(lms.LLMConfigError):
            asyncio.run(lms.respond_chat(lms.Chat("SYS")))


def test_respond_chat_wraps_failures_and_logs_type_only(monkeypatch, caplog):
    marker = "private-model-error-marker"
    caplog.set_level(logging.DEBUG)

    class BadModel:
        def respond(self, chat):
            raise RuntimeError(marker)

    async def get_bad():
        return BadModel()

    monkeypatch.setattr(lms, "get_model", get_bad)
    with pytest.raises(lms.LLMRequestError):
        asyncio.run(lms.respond_chat(lms.Chat("SYS")))
    assert "model.failed stage=respond_chat error=RuntimeError" in caplog.text
    assert marker not in caplog.text


def test_respond_chat_timeout_raises_request_error(monkeypatch):
    class SlowModel:
        def respond(self, chat):
            time.sleep(0.2)
            return SimpleNamespace(content="too late")

    async def get_slow():
        return SlowModel()

    monkeypatch.setattr(lms, "get_model", get_slow)
    with pytest.raises(lms.LLMRequestError):
        asyncio.run(lms.respond_chat(lms.Chat("SYS"), timeout=0.01))
