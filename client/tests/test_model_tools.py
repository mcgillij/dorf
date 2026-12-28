import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot import config, lms, processing, services
from bot.tools import registry
from bot.workers import process_response_worker as worker


def _assistant(*parts):
    return SimpleNamespace(role="assistant", content=list(parts))


def _text(text):
    return SimpleNamespace(type="text", text=text)


def test_only_final_tool_answer_is_returned_even_when_it_mentions_json():
    messages = [
        _assistant(_text("Looking it up"), SimpleNamespace(type="toolCallRequest")),
        SimpleNamespace(role="tool", content=[SimpleNamespace(type="toolCallResult", content="raw")]),
        _assistant(_text("The endpoint returns JSON."), _text("The function call finished.")),
    ]
    assert lms.parse_all_texts(messages) == "The endpoint returns JSON.\n\nThe function call finished."


@pytest.mark.parametrize("messages", [
    [],
    [_assistant(_text("Thinking"), SimpleNamespace(type="toolCallRequest"))],
    [_assistant(_text("Thinking")), SimpleNamespace(role="tool", content=[])],
    [_assistant(_text("    "))],
])
def test_no_final_answer_is_a_model_failure(messages):
    with pytest.raises(RuntimeError, match="final assistant"):
        lms.parse_all_texts(messages)


@pytest.mark.parametrize("enqueue", [
    processing.queue_derf_message_processing,
    processing.queue_nic_message_processing,
])
@pytest.mark.parametrize("owner, allowed", [("12", True), ("34", False), ("", False)])
def test_discord_routes_share_owner_policy(monkeypatch, enqueue, owner, allowed):
    monkeypatch.setattr(config, "OWNER_DISCORD_ID", owner)
    redis = Mock()
    monkeypatch.setattr(processing, "redis_client", redis)
    ctx = SimpleNamespace(author=SimpleNamespace(id=12))
    asyncio.run(enqueue(ctx, "show logs"))
    queued = json.loads(redis.eval.call_args.args[-1])
    assert queued["discord_author_id"] == 12
    assert queued["allow_diagnostics"] is allowed
    assert asyncio.run(services.ServicesCog.services.checks[0](ctx)) is allowed


@pytest.mark.parametrize("fields, allowed", [
    ({}, False),
    ({"allow_diagnostics": "true"}, False),
    ({"allow_diagnostics": False}, False),
    ({"allow_diagnostics": True}, False),
    ({"allow_diagnostics": True, "discord_author_id": 12}, True),
    ({"allow_diagnostics": True, "discord_author_id": 34}, False),
    ({"source": "godot"}, False),
    ({"source": "godot", "allow_diagnostics": True}, True),
    ({"source": "android"}, False),
    ({"source": "android", "allow_diagnostics": True}, True),
])
def test_worker_gates_actual_model_tools(monkeypatch, fields, allowed):
    monkeypatch.setattr(config, "OWNER_DISCORD_ID", "12")
    act = AsyncMock(return_value="done")
    monkeypatch.setattr(lms, "get_model", AsyncMock())
    monkeypatch.setattr(lms, "wrap_model_act", act)
    monkeypatch.setattr(worker, "_publish_result", AsyncMock())
    redis = SimpleNamespace(exists=AsyncMock(return_value=False), set=AsyncMock())
    queue = SimpleNamespace(name="response_queue", redis=redis)
    raw = json.dumps({"unique_id": "x", "message": "container logs", **fields})
    asyncio.run(worker._answer_request(queue, raw, "response", None))
    tools = set(act.await_args.args[2])
    assert registry.get_current_datetime in tools
    assert registry.get_current_weather in tools
    assert registry.get_weather_forecast in tools
    assert registry.create_reminder in tools
    assert registry.list_reminders in tools
    assert registry.cancel_reminder in tools
    assert registry.add_note in tools
    assert registry.list_notes in tools
    assert registry.search_notes in tools
    assert registry.delete_note in tools
    assert registry.create_checklist in tools
    assert registry.add_checklist_item in tools
    assert registry.list_checklist in tools
    assert registry.complete_checklist_item in tools
    assert registry.delete_checklist in tools
    assert registry.web_search in tools
    assert registry.knowledge_search in tools
    assert registry.translate_text in tools
    assert registry.generate_image in tools
    if allowed:
        assert registry.get_container_logs in tools
        assert registry.get_service_health in tools
    else:
        assert tools == {
            registry.get_current_datetime,
            registry.get_current_weather,
            registry.get_weather_forecast,
            registry.create_reminder,
            registry.list_reminders,
            registry.cancel_reminder,
            registry.add_note,
            registry.list_notes,
            registry.search_notes,
            registry.delete_note,
            registry.create_checklist,
            registry.add_checklist_item,
            registry.list_checklist,
            registry.complete_checklist_item,
            registry.delete_checklist,
            registry.web_search,
            registry.knowledge_search,
            registry.translate_text,
            registry.generate_image,
        }


def test_unlabelled_mobile_job_cannot_run_card_check(monkeypatch):
    check = AsyncMock()
    monkeypatch.setitem(worker.CHECKS, "gpu load", ("checking_gpu", check))
    monkeypatch.setattr(worker, "query_with_tools", AsyncMock(return_value="done"))
    monkeypatch.setattr(worker, "_publish_result", AsyncMock())
    redis = SimpleNamespace(exists=AsyncMock(return_value=False), set=AsyncMock())
    queue = SimpleNamespace(name="response_queue", redis=redis)
    raw = json.dumps({"unique_id": "x", "message": "GPU load", "source": "android"})
    asyncio.run(worker._answer_request(queue, raw, "response", None))
    check.assert_not_awaited()
