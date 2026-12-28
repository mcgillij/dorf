"""Small shared helpers for public media/knowledge model tools."""

from __future__ import annotations

import asyncio
import threading
from typing import Any


def clean_text(value: Any, max_len: int) -> str:
    """Collapse whitespace/control characters and bound text length."""
    if value is None:
        return ""
    text = str(value)
    text = "".join(ch if ch in "\n\t" or ord(ch) >= 32 else " " for ch in text)
    text = " ".join(text.split())
    if max_len <= 0:
        return ""
    if len(text) <= max_len:
        return text
    if max_len == 1:
        return "…"
    return text[: max_len - 1].rstrip() + "…"


def clamp_int(value: Any, *, default: int, minimum: int, maximum: int) -> int:
    """Parse an integer argument and clamp it into a safe range."""
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(minimum, min(maximum, parsed))


def resolve_timeout_s(
    value: Any, *, default: float, minimum: float = 0.05, maximum: float = 300.0
) -> float:
    """Parse finite positive timeout metadata and clamp it."""
    import math

    try:
        parsed = float(default if value is None else value)
    except (TypeError, ValueError, OverflowError):
        parsed = float(default)
    if not math.isfinite(parsed):
        parsed = float(default)
    return max(minimum, min(maximum, parsed))


def run_coroutine_sync(coro, *, timeout_s: float) -> Any:
    """Run an async helper from a synchronous model tool with a hard timeout.

    Synchronous tools execute on LM Studio's tool executor thread, which has no
    running loop, so the common path is ``asyncio.run``. Direct callers/tests
    that invoke a tool from inside an event loop are bridged through a short
    lived worker thread instead of failing with "asyncio.run() cannot be called
    from a running event loop".
    """
    async def _runner():
        return await asyncio.wait_for(coro, timeout=timeout_s)

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_runner())

    result: dict[str, Any] = {}

    def _thread_main() -> None:
        try:
            result["value"] = asyncio.run(_runner())
        except BaseException as exc:  # pragma: no cover - re-raised below
            result["error"] = exc

    thread = threading.Thread(
        target=_thread_main, name="tool-sync-bridge", daemon=True
    )
    thread.start()
    thread.join(timeout_s + 1.0)
    if thread.is_alive():
        raise TimeoutError("async tool bridge timed out")
    if "error" in result:
        raise result["error"]
    return result.get("value")
