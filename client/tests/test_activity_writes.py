import asyncio
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

from bot import config, emoji, faction, leveling, metrics


def test_message_burst_keeps_event_loop_responsive_while_sqlite_is_locked(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "GUILD_ID", "1")
    monkeypatch.setattr(metrics.tasks.Loop, "start", Mock())
    monkeypatch.setattr(metrics, "METRICS_DB", tmp_path / "metrics")
    monkeypatch.setattr(emoji, "EMOJI_DB", tmp_path / "emoji")
    monkeypatch.setattr(faction, "FACTION_DB", tmp_path / "faction")
    monkeypatch.setattr(leveling, "XP_DB", tmp_path / "levels")
    monkeypatch.setattr(leveling, "get_current_timestamp", lambda: 1000)
    activity = metrics.Metrics(None)
    reactions = emoji.EmojiUsageCog(None)
    war = faction.FactionCog(None)
    war._advance_war(start=True)
    levels = leveling.Leveling(None)
    messages = [
        SimpleNamespace(author=SimpleNamespace(id=7, bot=False), guild=SimpleNamespace(id=1),
                        channel=SimpleNamespace(id=index), content="🐺🐺", created_at=datetime.now(timezone.utc))
        for index in range(48)
    ]

    async def scenario(db):
        db.execute("BEGIN IMMEDIATE")
        writes = [asyncio.create_task(activity.on_message(message)) for message in messages]
        start = time.monotonic()
        await asyncio.sleep(0.025)
        elapsed = time.monotonic() - start
        assert not any(write.done() for write in writes)
        other = asyncio.gather(*(cog.on_message(message)
                                 for message in messages for cog in (levels, reactions, war)))
        await asyncio.wait_for(other, timeout=3)
        assert not any(write.done() for write in writes)
        print(f"48-message burst: 25ms timer fired at {elapsed:.3f}s, lock held {time.monotonic()-start:.3f}s")
        db.commit()
        await asyncio.gather(*writes)
        assert elapsed < 0.5

    with closing(sqlite3.connect(metrics.METRICS_DB)) as db:
        asyncio.run(scenario(db))
        assert db.execute("SELECT channel_id FROM bot_usage ORDER BY id").fetchall() == [(i,) for i in range(48)]
    with closing(sqlite3.connect(leveling.XP_DB)) as db:
        assert db.execute("SELECT user_id, xp FROM user_xp").fetchall() == [(7, 10)]
    with closing(sqlite3.connect(emoji.EMOJI_DB)) as db:
        assert db.execute("SELECT usage_count FROM emoji_usage").fetchall() == [(96,)]
        assert db.execute("SELECT usage_count FROM emoji_daily").fetchall() == [(96,)]
    with closing(sqlite3.connect(faction.FACTION_DB)) as db:
        assert db.execute("SELECT usage_count FROM faction_scores").fetchall() == [(96,)]
        assert db.execute("SELECT COUNT(*) FROM user_factions").fetchone() == (1,)
