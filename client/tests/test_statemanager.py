"""Tests for bot.statemanager (module-level update_state/get_current_state)."""

import sqlite3

import pytest

import bot.statemanager as statemanager


@pytest.fixture
def state_db(tmp_path, monkeypatch):
    """Point statemanager at a throwaway sqlite db and create the table."""
    db_path = str(tmp_path / "avatar_state.db")
    monkeypatch.setattr(statemanager, "AVATAR_STATE_DB_PATH", db_path)
    statemanager._initialize_database(db_path)
    return db_path


def _row_count(db_path):
    with sqlite3.connect(db_path) as conn:
        return conn.execute("SELECT COUNT(*) FROM avatar_state").fetchone()[0]


def test_update_then_get_state(state_db):
    statemanager.update_state("talking")
    assert statemanager.get_current_state() == "talking"


def test_plain_string_states_accepted(state_db):
    statemanager.update_state("thinking")
    statemanager.update_state("drawing")
    assert statemanager.get_current_state() == "drawing"


def test_table_pruned_to_100_rows(state_db):
    for i in range(150):
        statemanager.update_state("talking" if i % 2 else "idle")
    assert _row_count(state_db) <= 100


def test_prune_keeps_most_recent_state(state_db):
    statemanager.update_state("idle")
    for _ in range(120):
        statemanager.update_state("thinking")
    statemanager.update_state("talking")
    assert statemanager.get_current_state() == "talking"


def test_overlapping_avatar_activity_survives_cancellation_and_errors(state_db):
    import asyncio
    from types import SimpleNamespace
    from bot.config import AvatarState

    bot = SimpleNamespace()
    manager = bot.statemanager = statemanager.StateManager(bot)

    async def scenario():
        ready = asyncio.Event()

        async def think():
            async with statemanager.avatar_activity(bot, AvatarState.THINKING):
                ready.set()
                await asyncio.Event().wait()

        thinking = asyncio.create_task(think())
        await asyncio.wait_for(ready.wait(), timeout=2)
        assert statemanager.get_current_state() == "thinking"
        manager.update_state_drawing()
        with pytest.raises(ValueError, match="failed"):
            async with statemanager.avatar_activity(bot, AvatarState.TALKING):
                thinking.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await thinking
                assert statemanager.get_current_state() == "talking"
                raise ValueError("failed")
        assert statemanager.get_current_state() == "drawing"
        manager.update_state_idle()
        assert statemanager.get_current_state() == "idle"

    asyncio.run(scenario())


def test_derf_filter_and_failed_queue_leave_avatar_idle(state_db, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from bot import bots

    bot = SimpleNamespace()
    bot.statemanager = statemanager.StateManager(bot)
    ctx = SimpleNamespace(bot=bot, send=AsyncMock())
    count = _row_count(state_db)
    asyncio.run(bots.derf.callback(ctx, message="pytest"))
    assert _row_count(state_db) == count
    monkeypatch.setattr(bots, "queue_derf_message_processing", AsyncMock(side_effect=ConnectionError))
    with pytest.raises(ConnectionError):
        asyncio.run(bots.derf.callback(ctx, message="hello"))
    assert statemanager.get_current_state() == "idle"
