import asyncio
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from discord.ext import commands

from bot import config, emoji, faction, leveling, macro, metrics
from bot.guild_scope import configured_channel


@pytest.fixture
def guilds(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "GUILD_ID", "1")
    monkeypatch.setattr(emoji, "EMOJI_DB", tmp_path / "emoji.db")
    monkeypatch.setattr(leveling, "XP_DB", tmp_path / "xp.db")
    monkeypatch.setattr(faction, "FACTION_DB", tmp_path / "faction.db")
    monkeypatch.setattr(metrics, "METRICS_DB", tmp_path / "metrics.db")
    monkeypatch.setattr(faction.tasks.Loop, "start", Mock())
    return SimpleNamespace(id=1), SimpleNamespace(id=2)


def test_only_configured_guild_gets_commands_and_listener_writes(guilds, monkeypatch):
    home, other = guilds
    player = SimpleNamespace(id=11, bot=False)
    redis = Mock()
    monkeypatch.setattr(faction, "redis_client", redis)
    cogs = (
        leveling.Leveling(None), emoji.EmojiUsageCog(None),
        faction.FactionCog(None), metrics.Metrics(None),
    )
    cogs[2]._advance_war(start=True)
    for guild in (None, other, home):
        event = SimpleNamespace(
            author=player, guild=guild, content="👍", channel=SimpleNamespace(id=16),
            command=SimpleNamespace(name="derf"), created_at=datetime.now(timezone.utc),
        )
        reaction = SimpleNamespace(message=event, emoji="👍")
        for cog in cogs:
            if guild is None:
                with pytest.raises(commands.NoPrivateMessage):
                    cog.cog_check(event)
            else:
                assert cog.cog_check(event) == (guild is home)
            asyncio.run(cog.on_message(event))
            if guild is not home:
                asyncio.run(cog.on_reaction_add(reaction, player))
        asyncio.run(cogs[-1].on_command(event))
    redis.set.assert_not_called()
    for path, query, expected in (
        (leveling.XP_DB, "SELECT xp FROM user_xp", 10),
        (emoji.EMOJI_DB, "SELECT usage_count FROM emoji_usage", 1),
        (faction.FACTION_DB, "SELECT usage_count FROM faction_scores", 1),
        (metrics.METRICS_DB, "SELECT COUNT(*) FROM bot_usage", 2),
    ):
        with closing(sqlite3.connect(path)) as db:
            assert db.execute(query).fetchall() == [(expected,)]
    monkeypatch.setattr(config, "GUILD_ID", "")
    assert not cogs[0].cog_check(event)


def test_reports_exclude_other_guilds_and_unscoped_history(guilds):
    home, other = guilds
    cog = metrics.Metrics(None)
    cog.create_plot_and_send = AsyncMock()
    ctx = SimpleNamespace(guild=home, send=AsyncMock())
    with closing(sqlite3.connect(metrics.METRICS_DB)) as db, db:
        db.executemany(
            "INSERT INTO bot_usage (type, guild_id) VALUES ('message', ?)",
            [(home.id,), (other.id,), (None,)],
        )
    asyncio.run(cog.activity_over_time.callback(cog, ctx))
    assert cog.create_plot_and_send.await_args.args[1]["message"].sum() == 1
    metrics._archive_usage("9999-01-01")
    asyncio.run(cog.weekly_summary.callback(cog, ctx))
    assert cog.create_plot_and_send.await_args.args[1]["message"].sum() == 1


def test_channel_breakdown_filters_before_ranking_and_sends_privately(guilds):
    home, _ = guilds
    author = SimpleNamespace(send=AsyncMock())
    visible = SimpleNamespace(id=12, name="shared", permissions_for=Mock(return_value=SimpleNamespace(view_channel=True)))
    hidden = SimpleNamespace(id=19, name="restricted", permissions_for=Mock(return_value=SimpleNamespace(view_channel=False)))
    home.channels = [hidden, visible]
    cog = metrics.Metrics(None)
    cog.create_plot_and_send = AsyncMock()
    ctx = SimpleNamespace(guild=home, author=author, send=AsyncMock())
    with closing(sqlite3.connect(metrics.METRICS_DB)) as db, db:
        db.executemany(
            "INSERT INTO bot_usage (type, guild_id, channel_id) VALUES ('message', ?, ?)",
            [(home.id, hidden.id)] * 12 + [(home.id, visible.id), (home.id, 123)],
        )
    asyncio.run(cog.channel_breakdown.callback(cog, ctx))
    assert cog.create_plot_and_send.await_args.args[1]["message"].to_dict() == {"shared": 1}
    visible.permissions_for.assert_called_once_with(author)
    author.send.assert_awaited_once()
    ctx.send.assert_not_awaited()


def test_channel_must_belong_to_configured_guild(guilds):
    home, other = guilds
    bot = Mock()
    bot.get_channel.return_value = SimpleNamespace(guild=other)
    assert configured_channel(bot) is None
    bot.get_channel.return_value.guild = home
    assert configured_channel(bot) == bot.get_channel.return_value


class Author:
    def __init__(self, user_id, name, mod=False):
        self.id = user_id
        self.name = name
        self.guild_permissions = SimpleNamespace(manage_messages=mod)

    def __str__(self):
        return self.name


def test_macro_ownership_survives_rename_and_preserves_legacy_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(macro, "MACRO_DB", tmp_path / "macros.db")
    with closing(sqlite3.connect(macro.MACRO_DB)) as db, db:
        db.execute("""
            CREATE TABLE macros(id INTEGER PRIMARY KEY, guild_id INTEGER, name TEXT,
                response TEXT, created_by TEXT, UNIQUE(guild_id, name))
        """)
        db.execute("INSERT INTO macros(guild_id, name, created_by) VALUES (1, 'old', 'Alex')")
    cog = macro.MacroCog(None)
    ctx = SimpleNamespace(guild=SimpleNamespace(id=1), author=Author(42, "Alex"), send=AsyncMock())
    for guild_id in (2, 1):
        ctx.guild.id = guild_id
        asyncio.run(cog.addmacro.callback(cog, ctx, "hi", response="hello"))
    ctx.author = Author(43, "Alex")
    for name in ("old", "hi"):
        asyncio.run(cog.delmacro.callback(cog, ctx, name))
        assert "only delete" in ctx.send.await_args.args[0]
    for author, name in (
        (Author(42, "Sam"), "hi"),
        (Author(44, "Mod", mod=True), "old"),
    ):
        ctx.author = author
        ctx.send.reset_mock()
        asyncio.run(cog.delmacro.callback(cog, ctx, name))
        prompt = ctx.send.await_args
        view = prompt.kwargs["view"]
        assert name in prompt.args[0]
        assert "cannot be undone" in prompt.args[0]
        assert (
            cog.db.execute(
                "SELECT COUNT(*) FROM macros WHERE guild_id = 1 AND name = ?",
                (name,),
            ).fetchone()[0]
            == 1
        )
        interaction = SimpleNamespace(
            user=author,
            response=SimpleNamespace(
                edit_message=AsyncMock(), send_message=AsyncMock()
            ),
        )
        confirm = next(child for child in view.children if child.label == "Confirm")
        asyncio.run(confirm.callback(interaction))
    assert cog.db.execute("SELECT guild_id, name FROM macros").fetchall() == [(2, "hi")]
    cog.cog_unload()


def test_unscoped_weekly_history_stays_private_and_empty_report_is_readable(guilds):
    home, _ = guilds
    with closing(sqlite3.connect(metrics.METRICS_DB)) as db, db:
        db.execute("CREATE TABLE weekly_metrics(id INTEGER PRIMARY KEY, week TEXT, type TEXT, name TEXT, count INTEGER)")
        db.execute("INSERT INTO weekly_metrics(week, type, count) VALUES ('2025-41', 'message', 999)")
    cog = metrics.Metrics(None)
    ctx = SimpleNamespace(guild=home, send=AsyncMock())
    asyncio.run(cog.weekly_summary.callback(cog, ctx))
    assert "No activity" in ctx.send.await_args.args[0]
    with closing(sqlite3.connect(metrics.METRICS_DB)) as db:
        assert db.execute("SELECT count, guild_id FROM weekly_metrics").fetchone() == (999, None)
