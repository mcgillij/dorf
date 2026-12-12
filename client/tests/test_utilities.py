"""Tests for utility functions and level thresholds."""

import asyncio

from bot import utilities
from bot.constants import LEVEL_THRESHOLDS, level_threshold
from bot.utilities import split_message


def test_response_poll_preserves_or_consumes_the_value():
    key = "response:test"
    utilities.redis_client.set(key, b"")

    async def read():
        assert (
            await utilities.poll_redis_for_key_with_timeout(key, max_wait_s=0, delete=False) == ""
        )
        assert await utilities.poll_redis_for_key_with_timeout(key, max_wait_s=0) == ""
        assert await utilities.poll_redis_for_key_with_timeout(key, max_wait_s=0) is None

    asyncio.run(read())


def test_short_message_is_single_chunk():
    assert split_message("hello") == ["hello"]


def test_empty_message_returns_no_chunks():
    assert split_message("") == []


def test_long_message_chunks_bounded_and_lossless():
    text = "abcdefghij" * 25  # 250 chars
    chunks = split_message(text, max_length=50)
    assert len(chunks) == 5
    assert all(len(chunk) <= 50 for chunk in chunks)
    # split_message slices, it never drops characters — rejoining == original.
    assert "".join(chunks) == text


def test_uneven_tail_chunk():
    chunks = split_message("x" * 123, max_length=50)
    assert [len(c) for c in chunks] == [50, 50, 23]
    assert "".join(chunks) == "x" * 123


def test_level_threshold_formula():
    for lvl in range(0, 101):
        assert level_threshold(lvl) == 5 * lvl**2 + 50 * lvl + 100
    assert level_threshold(0) == 100
    assert level_threshold(10) == 1100


def test_level_thresholds_increase():
    thresholds = [level_threshold(lvl) for lvl in range(0, 51)]
    assert all(b > a for a, b in zip(thresholds, thresholds[1:]))


def test_level_thresholds_alias():
    assert LEVEL_THRESHOLDS is level_threshold


def test_poll_timeout_covers_slow_read(monkeypatch):
    import time

    monkeypatch.setattr(utilities.redis_client, "getdel", lambda _: time.sleep(0.3))

    async def check():
        started = time.monotonic()
        assert await utilities.poll_redis_for_key_with_timeout("missing", max_wait_s=0.05) is None
        assert time.monotonic() - started < 0.2

    asyncio.run(check())
