import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot import config, lms
from bot.tools import registry
from bot.tools.links import collect_tool_links, extract_links, record_tool_link
from bot.tools.selection import (
    model_tool_selection_eligible,
    model_tool_selection_enabled,
)
from bot.workers import process_response_worker as worker


def _queue(name="response_queue"):
    return SimpleNamespace(
        name=name,
        redis=SimpleNamespace(exists=AsyncMock(return_value=False), set=AsyncMock()),
    )


def _run(monkeypatch, payload, bot=None, queue=None):
    publish = AsyncMock()
    monkeypatch.setattr(worker, "_publish_result", publish)
    if bot is None:
        bot = SimpleNamespace(
            llm=SimpleNamespace(get_response=AsyncMock(return_value="chat reply")),
            persona="derf",
        )
    asyncio.run(
        worker._answer_request(
            queue or _queue(), json.dumps(payload), "response", bot
        )
    )
    return publish, bot


def test_model_tool_selection_env_toggle(monkeypatch):
    monkeypatch.delenv("MODEL_TOOL_SELECTION", raising=False)
    assert model_tool_selection_enabled() is True
    for value in ("1", "true", "yes", "on", "unexpected"):
        monkeypatch.setenv("MODEL_TOOL_SELECTION", value)
        assert model_tool_selection_enabled() is True
    for value in ("0", "false", "no", "off", " FALSE "):
        monkeypatch.setenv("MODEL_TOOL_SELECTION", value)
        assert model_tool_selection_enabled() is False
    assert model_tool_selection_eligible(source=None) is True
    assert model_tool_selection_eligible(source="android") is True
    assert model_tool_selection_eligible(source="godot") is True
    assert model_tool_selection_eligible(source="custom-untrusted") is False


def test_regex_fast_path_still_routes_mandatory_tools(monkeypatch):
    monkeypatch.setenv("MODEL_TOOL_SELECTION", "1")
    calls = []

    async def fake_query(message, *, allow_diagnostics=False, **kwargs):
        calls.append((message, allow_diagnostics, kwargs))
        return "tool answer"

    monkeypatch.setattr(worker, "query_with_tools", fake_query)
    monkeypatch.setattr(worker, "uses_tools", lambda _message: True)
    publish, bot = _run(
        monkeypatch, {"unique_id": "regex", "message": "container logs"}
    )
    assert calls == [("container logs", False, {})]
    assert publish.await_args.args[3] == "tool answer"
    bot.llm.get_response.assert_not_awaited()


@pytest.mark.parametrize("source", ["android", "godot", None])
def test_model_selection_enabled_uses_optional_tool_path(monkeypatch, source):
    monkeypatch.setenv("MODEL_TOOL_SELECTION", "1")
    calls = []

    async def fake_query(message, *, allow_diagnostics=False, optional=False, source=None):
        calls.append((message, allow_diagnostics, optional))
        return "tool answer"

    monkeypatch.setattr(worker, "query_with_tools", fake_query)
    monkeypatch.setattr(worker, "uses_tools", lambda _message: False)
    payload = {"unique_id": "select", "message": "tell me a fun fact about dwarves"}
    if source is not None:
        payload["source"] = source
    publish, bot = _run(monkeypatch, payload)
    assert calls == [("tell me a fun fact about dwarves", False, True)]
    bot.llm.get_response.assert_not_awaited()
    if source == "android":
        result = json.loads(publish.await_args.args[3])
        assert result["response"] == "tool answer"
    else:
        assert publish.await_args.args[3] == "tool answer"


def test_model_selection_disabled_falls_back_to_normal_chat(monkeypatch):
    monkeypatch.setenv("MODEL_TOOL_SELECTION", "0")
    query = AsyncMock(return_value="should not be used")
    monkeypatch.setattr(worker, "query_with_tools", query)
    monkeypatch.setattr(worker, "uses_tools", lambda _message: False)
    publish, bot = _run(
        monkeypatch,
        {"unique_id": "disabled", "message": "tell me a fun fact about dwarves"},
    )
    query.assert_not_awaited()
    bot.llm.get_response.assert_awaited_once()
    assert publish.await_args.args[3] == "chat reply"


@pytest.mark.parametrize(
    "result_or_error",
    ["", "   ", RuntimeError("private-tool-failure-marker")],
)
def test_optional_tool_failure_or_empty_falls_back_to_chat(
    monkeypatch, caplog, result_or_error
):
    monkeypatch.setenv("MODEL_TOOL_SELECTION", "1")
    query = AsyncMock()
    if isinstance(result_or_error, Exception):
        query.side_effect = result_or_error
    else:
        query.return_value = result_or_error
    monkeypatch.setattr(worker, "query_with_tools", query)
    monkeypatch.setattr(worker, "uses_tools", lambda _message: False)
    publish, bot = _run(
        monkeypatch,
        {"unique_id": "fallback", "message": "tell me a fun fact about dwarves"},
    )
    query.assert_awaited_once()
    bot.llm.get_response.assert_awaited_once()
    assert publish.await_args.args[3] == "chat reply"
    assert "private-tool-failure-marker" not in caplog.text


def test_mandatory_tool_empty_falls_back_to_chat(monkeypatch):
    monkeypatch.setattr(worker, "query_with_tools", AsyncMock(return_value=""))
    monkeypatch.setattr(worker, "uses_tools", lambda _message: True)
    publish, bot = _run(
        monkeypatch, {"unique_id": "empty-regex", "message": "container logs"}
    )
    bot.llm.get_response.assert_awaited_once()
    assert publish.await_args.args[3] == "chat reply"


def test_optional_tool_timeout_leaves_budget_for_chat_fallback(monkeypatch):
    monkeypatch.setenv("MODEL_TOOL_SELECTION", "1")

    async def stall(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(worker, "query_with_tools", stall)
    monkeypatch.setattr(worker, "uses_tools", lambda _message: False)
    publish = AsyncMock()
    monkeypatch.setattr(worker, "_publish_result", publish)
    bot = SimpleNamespace(
        llm=SimpleNamespace(get_response=AsyncMock(return_value="chat fallback"))
    )
    payload = {
        "unique_id": "slow-optional",
        "message": "tell me a fun fact about dwarves",
        "deadline": time.time() + 0.6,
    }
    asyncio.run(worker._answer_request(_queue(), json.dumps(payload), "response", bot))
    bot.llm.get_response.assert_awaited_once()
    assert publish.await_args.args[3] == "chat fallback"


@pytest.mark.parametrize(
    "fields, allowed",
    [
        ({}, False),
        ({"allow_diagnostics": True}, False),
        ({"allow_diagnostics": True, "discord_author_id": 12}, True),
        ({"allow_diagnostics": True, "discord_author_id": 34}, False),
        ({"source": "godot"}, False),
        ({"source": "godot", "allow_diagnostics": True}, True),
        ({"source": "android"}, False),
        ({"source": "android", "allow_diagnostics": True}, True),
    ],
)
def test_model_selection_respects_diagnostic_authorization(monkeypatch, fields, allowed):
    monkeypatch.setenv("MODEL_TOOL_SELECTION", "1")
    monkeypatch.setattr(config, "OWNER_DISCORD_ID", "12")
    act = AsyncMock(return_value="done")
    monkeypatch.setattr(lms, "get_model", AsyncMock())
    monkeypatch.setattr(lms, "wrap_model_act", act)
    publish = AsyncMock()
    monkeypatch.setattr(worker, "_publish_result", publish)
    payload = {
        "unique_id": "diagnostics",
        "message": "tell me a fun fact about dwarves",
        **fields,
    }
    asyncio.run(
        worker._answer_request(
            _queue(), json.dumps(payload), "response", SimpleNamespace(persona="derf")
        )
    )
    tools = set(act.await_args.args[2])
    assert registry.web_search in tools
    assert registry.knowledge_search in tools
    assert registry.translate_text in tools
    assert registry.generate_image in tools
    if allowed:
        assert registry.get_container_logs in tools
        assert registry.get_service_health in tools
    else:
        assert registry.get_container_logs not in tools
        assert registry.get_service_health not in tools
    query_text = act.await_args.args[1]
    assert registry.TOOL_OPTIONAL_SUFFIX in query_text
    assert act.await_args.args[2] == registry.resolve_tools(
        allow_diagnostics=allowed,
        source=(
            "discord"
            if "source" not in fields and fields.get("discord_author_id") == 12
            else fields.get("source")
        ),
    )


def test_unknown_source_is_not_eligible_for_model_selection(monkeypatch):
    monkeypatch.setenv("MODEL_TOOL_SELECTION", "1")
    query = AsyncMock(return_value="should not be used")
    monkeypatch.setattr(worker, "query_with_tools", query)
    monkeypatch.setattr(worker, "uses_tools", lambda _message: False)
    publish, bot = _run(
        monkeypatch,
        {
            "unique_id": "unknown-source",
            "message": "tell me a fun fact about dwarves",
            "source": "untrusted",
        },
    )
    query.assert_not_awaited()
    bot.llm.get_response.assert_awaited_once()
    assert publish.await_args.args[3] == "chat reply"


def test_lms_optional_query_uses_optional_suffix_and_policy(monkeypatch):
    act = AsyncMock(return_value="done")
    monkeypatch.setattr(lms, "get_model", AsyncMock())
    monkeypatch.setattr(lms, "wrap_model_act", act)
    asyncio.run(
        lms.query_with_tools(
            "hello",
            allow_diagnostics=True,
            optional=True,
            source="untrusted",
        )
    )
    assert registry.TOOL_OPTIONAL_SUFFIX in act.await_args.args[1]
    assert registry.TOOL_QUERY_SUFFIX not in act.await_args.args[0]
    assert set(act.await_args.args[2]) == set(registry.PUBLIC_TOOLS)

    asyncio.run(
        lms.query_with_tools(
            "hello", allow_diagnostics=True, optional=False, source="discord"
        )
    )
    assert registry.TOOL_QUERY_SUFFIX in act.await_args.args[1]
    assert set(act.await_args.args[2]) == set(registry.DIAGNOSTIC_TOOLS)


def test_mobile_result_includes_bounded_links_from_response_and_tools(monkeypatch):
    monkeypatch.setattr(worker, "uses_tools", lambda _message: True)

    async def fake_query(message, **kwargs):
        record_tool_link("https://tools.example/source")
        return (
            "Sources: [One](https://example.org/a), https://example.org/b?x=1. "
            "Repeat https://example.org/a and "
            + " ".join(f"https://example.org/{i}" for i in range(2, 10))
        )

    monkeypatch.setattr(worker, "query_with_tools", fake_query)
    publish, _bot = _run(
        monkeypatch,
        {"unique_id": "links", "message": "search", "source": "android"},
        bot=SimpleNamespace(llm=SimpleNamespace(get_response=AsyncMock())),
    )
    result = json.loads(publish.await_args.args[3])
    assert result["response"].startswith("Sources:")
    assert result["speech_on_demand"] is True
    assert result["links"][:2] == [
        "https://example.org/a",
        "https://example.org/b?x=1",
    ]
    assert len(result["links"]) == 5
    assert len(set(result["links"])) == 5


def test_desktop_response_remains_plain_string_without_links_field(monkeypatch):
    monkeypatch.setattr(worker, "uses_tools", lambda _message: True)
    monkeypatch.setattr(
        worker,
        "query_with_tools",
        AsyncMock(return_value="See https://example.org/a for details."),
    )
    publish, _bot = _run(
        monkeypatch,
        {"unique_id": "desktop", "message": "search"},
        bot=SimpleNamespace(llm=SimpleNamespace(get_response=AsyncMock())),
    )
    assert publish.await_args.args[3] == "See https://example.org/a for details."


def test_extract_links_deduplicates_strips_punctuation_and_bounds():
    text = (
        "[Doc](https://example.org/a) "
        "https://example.org/b). "
        "https://example.org/a "
        "javascript:alert(1)"
    )
    extra = [
        "https://example.org/c",
        "https://example.org/d",
        "https://example.org/e",
        "https://example.org/f",
        f"https://example.org/{'x' * 3000}",
    ]
    links = extract_links(text, extra)
    assert links == [
        "https://example.org/a",
        "https://example.org/b",
        "https://example.org/c",
        "https://example.org/d",
        "https://example.org/e",
    ]
    assert max(len(url) for url in links) <= 2048


def test_collect_tool_links_is_request_scoped():
    with collect_tool_links() as links:
        record_tool_link("https://example.org/a")
        record_tool_link("not-a-url")
    assert links == ["https://example.org/a"]
    record_tool_link("https://example.org/outside")
    assert links == ["https://example.org/a"]


def test_collect_tool_links_propagates_to_model_tool_thread():
    with collect_tool_links() as links:
        asyncio.run(
            lms._run_tool_call(
                lambda: record_tool_link("https://example.org/from-thread")
            )
        )
    assert links == ["https://example.org/from-thread"]
