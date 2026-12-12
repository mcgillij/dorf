import asyncio
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot import config, faction


@pytest.fixture
def war(tmp_path, monkeypatch):
    monkeypatch.setattr(faction, "FACTION_DB", tmp_path / "war.db")
    monkeypatch.setattr(config, "GUILD_ID", "42")
    monkeypatch.setattr(config, "CHAT_CHANNEL_ID", 73)
    monkeypatch.setattr(faction.tasks.Loop, "start", Mock())
    channel = SimpleNamespace(guild=SimpleNamespace(id=42), send=AsyncMock())
    bot = SimpleNamespace(get_channel=Mock(return_value=channel))
    cog = faction.FactionCog(bot)
    expired = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
    with closing(sqlite3.connect(faction.FACTION_DB)) as db:
        with db:
            db.execute("UPDATE war_state SET started_at = ?, warning_1h_sent = 1", (expired,))
            db.execute("INSERT INTO user_factions(user_id, faction_id) VALUES (77, 1)")
            db.execute("INSERT INTO faction_scores(faction_id, emoji, usage_count) VALUES (1, '🐺', 9)")
        yield cog, channel, db


def assert_archived_once(db):
    assert db.execute(
        "SELECT faction_id, usage_count FROM war_history ORDER BY faction_id"
    ).fetchall() == [(1, 9), (2, 0), (3, 0)]
    assert db.execute("SELECT COUNT(*) FROM user_factions").fetchone() == (0,)


def test_manual_start_archives_expired_scores_before_timer(war):
    cog, channel, db = war
    ctx = SimpleNamespace(send=AsyncMock())
    asyncio.run(cog.startwar.callback(cog, ctx))
    current = db.execute("SELECT started_at FROM war_state").fetchone()[0]
    asyncio.run(cog.check_war_end())
    asyncio.run(cog.startwar.callback(cog, ctx))
    assert "already ongoing" in ctx.send.await_args.args[0]
    assert db.execute("SELECT started_at, warning_1h_sent FROM war_state").fetchone() == (current, 0)
    assert current
    assert_archived_once(db)
    cog.bot.get_channel.assert_called_with(73)
    channel.send.assert_awaited_once()
    assert "9" in channel.send.await_args.args[0]


def test_scoring_uses_event_time_and_excludes_the_deadline(war):
    cog, _, db = war
    started = datetime.fromisoformat(db.execute("SELECT started_at FROM war_state").fetchone()[0])
    deadline = started + timedelta(weeks=1)
    cog._score(77, ["🐺"], deadline - timedelta(seconds=1))
    cog._score(77, ["🐺"], deadline)
    cog._score(77, ["🐺"], started - timedelta(seconds=1))
    assert db.execute("SELECT usage_count FROM faction_scores").fetchone() == (10,)
    cog._advance_war(start=True)
    cog._score(77, ["🐺"], deadline - timedelta(seconds=1))
    assert db.execute("SELECT COUNT(*) FROM faction_scores").fetchone() == (0,)


def test_slow_discord_send_cannot_erase_new_war(war):
    cog, channel, db = war

    async def scenario():
        started, release = asyncio.Event(), asyncio.Event()

        async def delayed_send(text):
            started.set()
            await release.wait()

        channel.send.side_effect = delayed_send
        task = asyncio.create_task(cog.check_war_end())
        await asyncio.wait_for(started.wait(), timeout=1)
        assert_archived_once(db)
        await asyncio.wait_for(cog.startwar.callback(cog, SimpleNamespace(send=AsyncMock())), 1)
        with db:
            db.execute("INSERT INTO faction_scores(faction_id, emoji) VALUES (2, '🐕')")
        release.set()
        await task
        await cog.check_war_end()

    asyncio.run(scenario())
    assert_archived_once(db)
    assert db.execute("SELECT started_at FROM war_state").fetchone()[0]
    assert db.execute("SELECT faction_id FROM faction_scores").fetchall() == [(2,)]
    channel.send.assert_awaited_once()


def test_missing_and_failed_delivery_retry_after_restart(war):
    cog, channel, db = war
    cog.bot.get_channel.return_value = None
    asyncio.run(cog.check_war_end())
    assert_archived_once(db)
    assert db.execute("SELECT COUNT(*) FROM war_announcements").fetchone() == (1,)
    cog.bot.get_channel.return_value = channel
    channel.send.side_effect = [RuntimeError("Unavailable"), None]
    asyncio.run(cog.check_war_end())
    assert db.execute("SELECT COUNT(*) FROM war_announcements").fetchone() == (1,)
    restarted = faction.FactionCog(cog.bot)
    asyncio.run(restarted.check_war_end())
    asyncio.run(restarted.check_war_end())
    assert db.execute("SELECT COUNT(*) FROM war_announcements").fetchone() == (0,)
    assert channel.send.await_count == 2
    assert_archived_once(db)


def test_rollback_on_archive_failure_retries_next_tick(war):
    cog, channel, db = war
    db.execute("""
        CREATE TRIGGER fail_archive BEFORE INSERT ON war_announcements
        BEGIN SELECT RAISE(ABORT, 'archive unavailable'); END
    """)
    asyncio.run(cog.check_war_end())
    assert db.execute("SELECT COUNT(*) FROM war_history").fetchone() == (0,)
    assert db.execute("SELECT usage_count FROM faction_scores").fetchone() == (9,)
    channel.send.assert_not_awaited()
    db.execute("DROP TRIGGER fail_archive")
    asyncio.run(cog.check_war_end())
    assert_archived_once(db)
    channel.send.assert_awaited_once()


def test_faction_leaderboard_pages_before_member_lookup(war):
    cog, _, db = war
    with db:
        db.executemany(
            "INSERT INTO user_factions(user_id, faction_id) VALUES (?, 1)",
            [(uid,) for uid in range(100, 140)],
        )
    cog.bot.get_user = Mock(return_value=SimpleNamespace(display_name="A" * 80))
    ctx = SimpleNamespace(send=AsyncMock())
    asyncio.run(cog.factionleaderboard.callback(cog, ctx, 2))
    assert cog.bot.get_user.call_count == 20
    fields = ctx.send.await_args.kwargs["embed"].fields
    assert "page 2/3" in fields[0].value
    assert all(len(field.value) <= 1024 for field in fields)
