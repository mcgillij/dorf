import asyncio
import json
import logging

from log_config import (
    _JsonFormatter,
    _RequestIdFilter,
    _TextFormatter,
    get_request_id,
    request_id_context,
    reset_request_id,
    set_request_id,
)


def test_request_id_context_is_task_local():
    with request_id_context("req-1"):
        assert get_request_id() == "req-1"
        token = set_request_id("req-2")
        assert get_request_id() == "req-2"
        reset_request_id(token)
        assert get_request_id() == "req-1"
    assert get_request_id() is None

    async def child():
        assert get_request_id() == "req-async"

    with request_id_context("req-async"):
        asyncio.run(child())


def test_formatters_include_request_id_when_present():
    record = logging.LogRecord(
        "dorf.api", logging.INFO, __file__, 1, "query.accepted", (), None
    )
    record.request_id = "req-9"
    payload = json.loads(_JsonFormatter().format(record))
    assert payload["request_id"] == "req-9"
    assert payload["message"] == "query.accepted"
    assert _TextFormatter().format(record).endswith("query.accepted request_id=req-9")


def test_filter_fills_context_without_clobbering_explicit_value():
    filter_ = _RequestIdFilter()
    token = set_request_id("ctx")
    try:
        record = logging.LogRecord("dorf.api", logging.INFO, __file__, 1, "m", (), None)
        filter_.filter(record)
        assert record.request_id == "ctx"
        explicit = logging.LogRecord("dorf.api", logging.INFO, __file__, 1, "m", (), None)
        explicit.request_id = "explicit"
        filter_.filter(explicit)
        assert explicit.request_id == "explicit"
    finally:
        reset_request_id(token)
