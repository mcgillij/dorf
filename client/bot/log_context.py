"""Correlation context shared by logs and async work."""

import json
from contextlib import contextmanager
from contextvars import ContextVar

_REQUEST_ID = ContextVar("dorf_request_id", default=None)


def get_request_id() -> str | None:
    """Return the current request/trace correlation ID, if one is set."""
    return _REQUEST_ID.get()


def set_request_id(request_id: str | None):
    """Bind a correlation ID to the current task and return a reset token."""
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


def raw_request_id(raw: str | None) -> str | None:
    """Best-effort correlation ID from a serialized Redis job."""
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    value = data.get("trace_id") or data.get("unique_id")
    if isinstance(value, (str, int)) and str(value).strip():
        return str(value)[:128]
    return None
