"""Structured logging and request correlation for the DORF API."""

import json
import logging
import os
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone

_REQUEST_ID = ContextVar("dorf_api_request_id", default=None)


def get_request_id() -> str | None:
    return _REQUEST_ID.get()


def set_request_id(request_id: str | None):
    return _REQUEST_ID.set(request_id or None)


def reset_request_id(token) -> None:
    _REQUEST_ID.reset(token)


@contextmanager
def request_id_context(request_id: str | None):
    token = set_request_id(request_id)
    try:
        yield request_id
    finally:
        reset_request_id(token)


_TEXT_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"


class _RequestIdFilter(logging.Filter):
    def filter(self, record):
        if not hasattr(record, "request_id"):
            record.request_id = get_request_id()
        return True


class _TextFormatter(logging.Formatter):
    def format(self, record):
        line = super().format(record)
        request_id = getattr(record, "request_id", None)
        if request_id:
            line = f"{line} request_id={request_id}"
        return line


class _JsonFormatter(logging.Formatter):
    def format(self, record):
        document = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        request_id = getattr(record, "request_id", None)
        if request_id:
            document["request_id"] = request_id
        if record.exc_info:
            document["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(document, ensure_ascii=False)


def setup_logging() -> None:
    level_name = os.getenv("LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    formatter = (
        _JsonFormatter()
        if os.getenv("LOG_FORMAT", "text").strip().lower() == "json"
        else _TextFormatter()
    )
    handler = logging.StreamHandler()
    handler.setFormatter(formatter)
    handler.addFilter(_RequestIdFilter())
    logging.basicConfig(level=level, format=_TEXT_FORMAT, handlers=[handler])
