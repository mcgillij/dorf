"""Structured logging and request correlation tests."""

import asyncio
import json
import logging
from logging.handlers import RotatingFileHandler

from bot import log_config
from bot.log_context import (
    get_request_id,
    raw_request_id,
    request_id_context,
    reset_request_id,
    set_request_id,
)


def test_raw_request_id_extracts_trace_or_unique_id():
    assert raw_request_id('{"trace_id": "t-1", "unique_id": "u-1"}') == "t-1"
    assert raw_request_id('{"unique_id": 123}') == "123"
    assert raw_request_id("not json") is None
    assert raw_request_id('{"unique_id": ""}') is None
    assert raw_request_id(None) is None


def test_request_id_context_is_isolated_and_reset():
    assert get_request_id() is None
    with request_id_context("req-1"):
        assert get_request_id() == "req-1"
        with request_id_context("req-2"):
            assert get_request_id() == "req-2"
        assert get_request_id() == "req-1"
    assert get_request_id() is None

    token = set_request_id("req-3")
    asyncio.run(_check_child_task("req-3"))
    reset_request_id(token)
    assert get_request_id() is None


async def _check_child_task(expected):
    await asyncio.sleep(0)
    assert get_request_id() == expected


def test_json_formatter_includes_request_id_and_message(caplog):
    formatter = log_config._JsonFormatter()
    record = logging.LogRecord(
        "bot.test", logging.INFO, __file__, 1, "worker.finished unique_id=abc", (), None
    )
    record.request_id = "req-42"
    payload = json.loads(formatter.format(record))
    assert payload["level"] == "INFO"
    assert payload["logger"] == "bot.test"
    assert payload["message"] == "worker.finished unique_id=abc"
    assert payload["request_id"] == "req-42"
    assert "ts" in payload


def test_text_formatter_appends_request_id_only_when_present():
    formatter = log_config._TextFormatter()
    record = logging.LogRecord(
        "bot.test", logging.INFO, __file__, 1, "plain message", (), None
    )
    record.request_id = None
    assert formatter.format(record).endswith("plain message")
    record.request_id = "req-7"
    assert formatter.format(record).endswith("plain message request_id=req-7")


def test_request_id_filter_uses_contextvar_without_overwriting_explicit():
    filter_ = log_config._RequestIdFilter()
    token = set_request_id("ctx-1")
    try:
        implicit = logging.LogRecord("bot.test", logging.INFO, __file__, 1, "m", (), None)
        assert filter_.filter(implicit) is True
        assert implicit.request_id == "ctx-1"

        explicit = logging.LogRecord("bot.test", logging.INFO, __file__, 1, "m", (), None)
        explicit.request_id = "arg-2"
        filter_.filter(explicit)
        assert explicit.request_id == "arg-2"
    finally:
        reset_request_id(token)


def test_setup_logging_honors_json_format_and_file_handler(tmp_path, monkeypatch):
    import bot.log_config as module

    monkeypatch.setattr(module, "_BASE_DIR", tmp_path)
    monkeypatch.setenv("LOG_FORMAT", "json")
    monkeypatch.setenv("DORF_BACKGROUND_BOT", "1")
    captured = {}
    original_basic_config = logging.basicConfig

    def capture_basic_config(**kwargs):
        captured.update(kwargs)
        return original_basic_config(**kwargs)

    monkeypatch.setattr(module.logging, "basicConfig", capture_basic_config)
    root = logging.getLogger()
    previous = list(root.handlers)
    try:
        module.setup_logging()
    finally:
        for handler in list(root.handlers):
            root.removeHandler(handler)
            handler.close()
        for handler in previous:
            root.addHandler(handler)

    handler, = captured["handlers"]
    assert isinstance(handler, RotatingFileHandler)
    assert isinstance(handler.formatter, module._JsonFormatter)
    assert any(isinstance(f, module._RequestIdFilter) for f in handler.filters)
