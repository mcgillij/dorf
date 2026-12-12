import asyncio
from contextlib import closing
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot import config, emoji, faction, metrics


@pytest.fixture
def usage(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "GUILD_ID", "1")
    monkeypatch.setattr(emoji, "EMOJI_DB", tmp_path / "emojis.db")
    monkeypatch.setattr(metrics, "EMOJI_DB", emoji.EMOJI_DB)
    monkeypatch.setattr(faction, "FACTION_DB", tmp_path / "war.db")
    monkeypatch.setattr(faction.tasks.Loop, "start", Mock())
    return emoji.EmojiUsageCog(None)


@pytest.mark.parametrize("limit", [-1, 0, 1, 50])
def test_leaderboard_limits_users_after_totals(usage, limit):
    emoji.record_usage(1, ["👍"] * 6 + ["💖"] * 6)
    emoji.record_usage(2, ["🐕"] * 10)
    for user_id in range(3, 30):
        emoji.record_usage(user_id, ["🐕"])
    guild = Mock()
    guild.get_member.side_effect = lambda uid: SimpleNamespace(display_name=f"user{uid}")
    ctx = SimpleNamespace(guild=guild, send=AsyncMock())
    asyncio.run(usage.emoji_leaderboard.callback(usage, ctx, limit))
    pages = [c.kwargs["embed"].description for c in ctx.send.await_args_list]
    assert "**user1** - 12 uses" in pages[0].splitlines()[0]
    assert guild.get_member.call_count == max(1, min(limit, 25))
    assert all(len(page) <= 4096 for page in pages)


def test_emoji_sequences_are_counted_once_by_both_cogs(usage):
    tokens = ["🇨🇦", "👨‍👨‍👦", "👍🏿", "<:tea:22>", "<a:coffee:23>"]
    war = faction.FactionCog(None)
    war._advance_war(start=True)
    message = SimpleNamespace(
        guild=SimpleNamespace(id=1), author=SimpleNamespace(bot=False, id=2),
        content=" ".join(tokens), created_at=datetime.now(timezone.utc)
    )
    for cog in (usage, war):
        asyncio.run(cog.on_message(message))
    for path, table in ((emoji.EMOJI_DB, "emoji_usage"), (faction.FACTION_DB, "faction_scores")):
        with closing(emoji.open_db(path)) as db:
            assert dict(db.execute(f"SELECT emoji, usage_count FROM {table}")) == dict.fromkeys(tokens, 1)


def test_daily_usage_does_not_reassign_legacy_totals(usage, monkeypatch):
    with closing(emoji.open_db(emoji.EMOJI_DB)) as db, db:
        db.execute("INSERT INTO emoji_usage(user_id, emoji, usage_count) VALUES (1, '🐕', 77)")
    clock = Mock()
    monkeypatch.setattr(emoji, "datetime", clock)
    for day in (1, 2):
        clock.now.return_value = datetime(2026, 1, day, tzinfo=timezone.utc)
        emoji.record_usage(1, ["🐕"] * day)
    cog = metrics.Metrics(None)
    cog.create_plot_and_send = AsyncMock()
    ctx = SimpleNamespace(send=AsyncMock())
    asyncio.run(cog.emoji_trends.callback(cog, ctx, "🐕"))
    assert cog.create_plot_and_send.await_args.args[1]["count"].to_dict() == {
        "2026-01-01": 1, "2026-01-02": 2
    }
