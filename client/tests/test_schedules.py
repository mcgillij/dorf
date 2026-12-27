import asyncio
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
from discord.ext import commands

from bot import config, insulter, news, preferences, scheduled_base


@pytest.fixture
def schedules(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "GUILD_ID", "1")
    monkeypatch.setattr(config, "CHAT_CHANNEL_ID", 11)
    monkeypatch.setattr(news, "NEWS_DB", tmp_path / "news.db")
    monkeypatch.setattr(preferences, "PREFERENCES_DB", tmp_path / "preferences.db")
    monkeypatch.setattr(insulter, "INSULT_DB", tmp_path / "insult.db")
    monkeypatch.setattr(scheduled_base.tasks.Loop, "start", Mock())
    monkeypatch.setattr(news, "search_source", AsyncMock(return_value=[]))
    monkeypatch.setattr(news, "summarize", AsyncMock(return_value="summary"))
    monkeypatch.setattr(insulter, "qa_insult", AsyncMock(return_value="QA"))
    channel = SimpleNamespace(guild=SimpleNamespace(id=1), send=AsyncMock())
    bot = SimpleNamespace(get_channel=Mock(return_value=channel), wait_until_ready=AsyncMock())
    author = SimpleNamespace(id=4, name="Recorder", guild_permissions=SimpleNamespace(manage_guild=False))
    ctx = SimpleNamespace(guild=channel.guild, author=author, send=AsyncMock())
    with closing(sqlite3.connect(news.NEWS_DB)) as db, db:
        db.execute("""
            CREATE TABLE scheduled_tasks(id INTEGER PRIMARY KEY AUTOINCREMENT, task_name TEXT,
                interval INTEGER, status TEXT, last_run TIMESTAMP, user_id INTEGER)
        """)
        db.execute("""
            INSERT INTO scheduled_tasks(task_name, interval, status, user_id)
            VALUES ('legacy', 5, 'running', 4)
        """)
    agent = news.NewsAgent(bot)
    agent.fetch_weather_embed = AsyncMock(return_value="weather")
    qa = insulter.Insulter(bot)
    yield agent, qa, ctx, channel
    agent.db.close()
    qa.db.close()


def test_manual_and_scheduled_use_same_source_and_topic(schedules):
    agent, _, ctx, channel = schedules
    asyncio.run(agent.add_topic.callback(agent, ctx, "cycling", "example.org"))
    asyncio.run(agent.news.callback(agent, ctx))
    asyncio.run(agent.add_task_command.callback(agent, ctx, "sports", 5))
    asyncio.run(agent.execute_task_logic(2, "sports"))
    assert news.search_source.await_args_list == [call("example.org", "cycling")] * 2
    assert channel.send.await_count == 2
    assert agent.db.execute(
        "SELECT delivery_status, last_run IS NOT NULL FROM scheduled_tasks WHERE id = 2"
    ).fetchone() == ("delivered", 1)


def test_add_topic_allows_omitting_the_source(schedules):
    agent, _, ctx, _ = schedules
    asyncio.run(agent.add_topic.callback(agent, ctx, "cycling"))
    asyncio.run(agent.news.callback(agent, ctx))
    news.search_source.assert_awaited_once_with("", "cycling")


def test_location_only_schedule_skips_search_and_model(schedules):
    agent, _, ctx, channel = schedules
    asyncio.run(agent.update_location.callback(agent, ctx, "Halifax", "Canada"))
    asyncio.run(agent.add_task_command.callback(agent, ctx, "weather", 5))
    asyncio.run(agent.execute_task_logic(2, "weather"))
    channel.send.assert_awaited_once_with(embed="weather")
    news.search_source.assert_not_awaited()
    news.summarize.assert_not_awaited()


@pytest.mark.parametrize("sent, expected", [(0, "failed"), (1, "partial")])
def test_delivery_failure_preserves_last_success(schedules, sent, expected):
    agent, _, ctx, channel = schedules
    asyncio.run(agent.add_topic.callback(agent, ctx, "cycling", "example.org"))
    asyncio.run(agent.add_task_command.callback(agent, ctx, "sports", 5))
    with agent.db:
        agent.db.execute("UPDATE scheduled_tasks SET last_run = 'previous' WHERE id = 2")
    channel.send.side_effect = [None] * sent + [RuntimeError("unavailable")]
    asyncio.run(agent.execute_task_logic(2, "sports"))
    assert agent.db.execute(
        "SELECT delivery_status, last_run, last_attempt IS NOT NULL FROM scheduled_tasks WHERE id = 2"
    ).fetchone() == (expected, "previous", 1)


def test_legacy_and_foreign_tasks_are_inert_even_for_mods(schedules):
    agent, _, ctx, channel = schedules
    ctx.author.guild_permissions.manage_guild = True
    with agent.db:
        agent.db.execute("""
            INSERT INTO scheduled_tasks(task_name, interval, status, user_id, guild_id, channel_id)
            VALUES ('other', 5, 'pending', 4, 2, 11), ('channel', 5, 'pending', 4, 1, 99)
        """)
    for task_id in (1, 2, 3):
        asyncio.run(agent.execute_task_logic(task_id, "unscoped"))
        asyncio.run(agent.remove_schedule(ctx, task_id))
    asyncio.run(agent.show_schedules(ctx))
    assert ctx.send.await_args.args[0] == "No scheduled tasks found."
    agent._reconcile_tasks()
    assert not agent.running_tasks
    assert agent.db.execute("SELECT COUNT(*) FROM scheduled_tasks").fetchone() == (3,)
    channel.send.assert_not_awaited()
    ctx.guild = SimpleNamespace(id=2)
    assert not agent.cog_check(ctx)
    ctx.guild = None
    with pytest.raises(commands.NoPrivateMessage):
        agent.cog_check(ctx)


def test_per_user_limit_applies_to_both_cogs(schedules):
    agent, qa, ctx, _ = schedules
    asyncio.run(agent.update_location.callback(agent, ctx, "Halifax", "Canada"))
    for cog in (agent, qa):
        for _ in range(6):
            asyncio.run(cog.add_task_command.callback(cog, ctx, "updates", 0))
        assert "5 tasks" in ctx.send.await_args.args[0]
        assert cog.db.execute(
            "SELECT COUNT(*), MIN(interval) FROM scheduled_tasks WHERE guild_id = 1"
        ).fetchone() == (5, 5)


def test_restart_and_deletion_do_not_post_again(schedules):
    _, qa, ctx, channel = schedules

    async def scenario():
        await qa.schedule(ctx, "details", 5)
        with qa.db:
            qa.db.execute("UPDATE scheduled_tasks SET status = 'running', delivery_status = 'sending'")
        await qa._before_check_tasks_tick()
        await qa._check_tasks_tick()
        await asyncio.sleep(0)
        assert qa.db.execute("SELECT delivery_status FROM scheduled_tasks").fetchone() == ("interrupted",)
        insulter.qa_insult.assert_not_awaited()
        ctx.author.id = 9
        await qa.show_schedules(ctx)
        assert ctx.send.await_args.args[0] == "No scheduled tasks found."
        await qa.remove_schedule(ctx, 1)
        assert 1 in qa.running_tasks
        ctx.author.guild_permissions.manage_guild = True
        await qa.remove_schedule(ctx, 1)
        assert not qa.running_tasks
        await qa.execute_task_logic(1, "details")

    asyncio.run(scenario())
    channel.send.assert_not_awaited()


def test_missing_channel_does_not_count_as_delivery(schedules):
    _, qa, ctx, channel = schedules
    asyncio.run(qa.schedule(ctx, "details", 5))
    qa.bot.get_channel.return_value = None
    asyncio.run(qa.execute_task_logic(1, "details"))
    assert qa.db.execute("SELECT last_run, delivery_status FROM scheduled_tasks").fetchone() == (None, "failed")
    insulter.qa_insult.assert_not_awaited()
    channel.send.assert_not_awaited()


def test_weather_failure_preserves_news_and_records_partial_delivery(schedules):
    agent, _, ctx, channel = schedules
    asyncio.run(agent.update_location.callback(agent, ctx, "Halifax", "Canada"))
    asyncio.run(agent.add_topic.callback(agent, ctx, "cycling", "example.org"))
    asyncio.run(agent.add_task_command.callback(agent, ctx, "sports", 5))
    agent.fetch_weather_embed.side_effect = RuntimeError("unavailable")
    asyncio.run(agent.execute_task_logic(2, "sports"))
    assert channel.send.await_count == 2
    assert agent.db.execute(
        "SELECT delivery_status, last_run FROM scheduled_tasks WHERE id = 2"
    ).fetchone() == ("partial", None)


def test_removal_during_generation_prevents_send(schedules):
    _, qa, ctx, channel = schedules

    async def remove_during_generation():
        await qa.remove_schedule(ctx, 1)
        return "finished after deletion"

    insulter.qa_insult.side_effect = remove_during_generation
    asyncio.run(qa.schedule(ctx, "details", 5))
    asyncio.run(qa.execute_task_logic(1, "details"))
    channel.send.assert_not_awaited()


def test_task_listing_fits_discord_messages(schedules):
    _, qa, ctx, _ = schedules
    for _ in range(5):
        asyncio.run(qa.schedule(ctx, "n" * 700, 5))
    ctx.send.reset_mock()
    asyncio.run(qa.show_schedules(ctx))
    assert ctx.send.await_count > 1
    assert all(len(entry.args[0]) <= 2000 for entry in ctx.send.await_args_list)
