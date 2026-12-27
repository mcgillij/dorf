"""Tests for D6 scheduled task management and news topic management."""

import asyncio
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from discord.ext import commands

from bot import config, insulter, news, preferences, scheduled_base
from bot.migrations import (
    ALL_MIGRATION_SETS,
    INSULT_DB_MIGRATIONS,
    NEWS_DB_MIGRATIONS,
    migrate_database,
)


def _columns(path, table):
    with closing(sqlite3.connect(path)) as conn:
        return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]


@pytest.mark.parametrize(
    "db_name, migrations",
    [
        ("news_agent.db", NEWS_DB_MIGRATIONS),
        ("insult.db", INSULT_DB_MIGRATIONS),
    ],
)
def test_legacy_scheduled_tasks_migration_adds_target_channel(
    tmp_path, db_name, migrations
):
    path = tmp_path / db_name
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            """CREATE TABLE scheduled_tasks (
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   task_name TEXT NOT NULL,
                   interval INTEGER NOT NULL,
                   last_run TIMESTAMP,
                   status TEXT NOT NULL,
                   user_id INTEGER NOT NULL
               )"""
        )
        db.execute(
            "INSERT INTO scheduled_tasks(task_name, interval, status, user_id) "
            "VALUES ('legacy', 5, 'pending', 4)"
        )

    result = migrate_database(path, migrations, db_name)
    assert [record.version for record in result.applied] == list(
        range(1, len(migrations) + 1)
    )
    assert "target_channel_id" in _columns(path, "scheduled_tasks")
    with closing(sqlite3.connect(path)) as db:
        assert db.execute(
            "SELECT task_name, interval, status, user_id, target_channel_id "
            "FROM scheduled_tasks"
        ).fetchall() == [("legacy", 5, "pending", 4, None)]

    rerun = migrate_database(path, migrations, db_name)
    assert rerun.applied == ()


@pytest.mark.parametrize(
    "db_name, migrations",
    [
        ("news_agent.db", NEWS_DB_MIGRATIONS),
        ("insult.db", INSULT_DB_MIGRATIONS),
    ],
)
def test_ledger_v4_database_applies_only_target_channel_migration(
    tmp_path, db_name, migrations
):
    path = tmp_path / db_name
    migrate_database(path, migrations[:4], db_name)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            """INSERT INTO scheduled_tasks
               (task_name, interval, status, user_id, guild_id, channel_id)
               VALUES ('existing', 5, 'pending', 4, 1, 11)"""
        )
    assert "target_channel_id" not in _columns(path, "scheduled_tasks")

    result = migrate_database(path, migrations, db_name)
    assert [record.version for record in result.applied] == [5]
    assert "target_channel_id" in _columns(path, "scheduled_tasks")
    with closing(sqlite3.connect(path)) as db:
        assert db.execute(
            "SELECT task_name, target_channel_id FROM scheduled_tasks"
        ).fetchall() == [("existing", None)]


def test_all_migration_sets_include_target_channel_for_both_scheduled_dbs():
    for db_name in ("news_agent.db", "insult.db"):
        migrations = ALL_MIGRATION_SETS[db_name]
        assert any(
            migration.version == 5
            and migration.name == "add_scheduled_task_target_channel"
            for migration in migrations
        )


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "GUILD_ID", "1")
    monkeypatch.setattr(config, "CHAT_CHANNEL_ID", 11)
    monkeypatch.setattr(news, "NEWS_DB", tmp_path / "news.db")
    monkeypatch.setattr(preferences, "PREFERENCES_DB", tmp_path / "preferences.db")
    monkeypatch.setattr(insulter, "INSULT_DB", tmp_path / "insult.db")
    monkeypatch.setattr(scheduled_base.tasks.Loop, "start", Mock())
    monkeypatch.setattr(news, "search_source", AsyncMock(return_value=[]))
    monkeypatch.setattr(news, "summarize", AsyncMock(return_value="summary"))
    monkeypatch.setattr(insulter, "qa_insult", AsyncMock(return_value="QA"))

    channels = {}

    def add_channel(channel_id, guild_id=1):
        channel = SimpleNamespace(
            id=channel_id,
            guild=SimpleNamespace(id=guild_id),
            send=AsyncMock(),
            name=f"channel-{channel_id}",
        )
        channels[channel_id] = channel
        return channel

    configured = add_channel(11, 1)
    target = add_channel(22, 1)
    foreign = add_channel(33, 2)

    def get_channel(channel_id):
        return channels.get(channel_id)

    bot = SimpleNamespace(
        get_channel=Mock(side_effect=get_channel),
        wait_until_ready=AsyncMock(),
    )
    author = SimpleNamespace(
        id=4,
        name="Recorder",
        guild_permissions=SimpleNamespace(manage_guild=False),
    )
    ctx = SimpleNamespace(
        guild=SimpleNamespace(id=1),
        author=author,
        send=AsyncMock(),
        channel=configured,
        prefix="#",
    )
    agent = news.NewsAgent(bot)
    qa = insulter.Insulter(bot)
    yield SimpleNamespace(
        agent=agent,
        qa=qa,
        ctx=ctx,
        bot=bot,
        channels=channels,
        configured=configured,
        target=target,
        foreign=foreign,
    )
    agent.db.close()
    qa.db.close()


async def _stop_runners(*cogs):
    for cog in cogs:
        for runner in list(cog.running_tasks.values()):
            runner.cancel()
        if cog.running_tasks:
            await asyncio.gather(*cog.running_tasks.values(), return_exceptions=True)
        cog.running_tasks.clear()
        cog._next_runs.clear()


def test_schedule_management_commands_exposed_on_both_cogs(env):
    for cog_cls in (news.NewsAgent, insulter.Insulter):
        by_name = {command.name: command for command in cog_cls.__cog_commands__}
        for name in ("edit_task", "pause_task", "resume_task", "run_task"):
            command = by_name[name]
            assert isinstance(command, commands.Command)
            assert command.help
            assert name in command.help
    news_commands = {command.name for command in news.NewsAgent.__cog_commands__}
    assert {"add_task", "remove_task", "list_tasks", "add_topic", "list_topics",
            "remove_topic", "clear_topics"} <= news_commands
    qa_commands = {command.name for command in insulter.Insulter.__cog_commands__}
    assert {"insult", "qa_add_task", "qa_remove_task", "qa_list_tasks"} <= qa_commands
    by_name = {command.name: command for command in news.NewsAgent.__cog_commands__}
    for name in ("edit_task", "pause_task", "remove_topic", "clear_topics", "add_topic"):
        assert "#" in (by_name[name].help or "")


def test_edit_interval_clamps_and_restarts_runner(env):
    qa, ctx = env.qa, env.ctx

    async def scenario():
        await qa.schedule(ctx, "details", 5)
        qa._reconcile_tasks()
        first_runner = qa.running_tasks[1]
        first_next = qa._next_runs[1]
        assert first_next > datetime.now(timezone.utc)

        await qa.edit_task.callback(qa, ctx, 1, "interval", "1")
        assert "5 minutes" in ctx.send.await_args.args[0]
        assert qa.db.execute(
            "SELECT interval FROM scheduled_tasks WHERE id = 1"
        ).fetchone() == (5,)
        second_runner = qa.running_tasks[1]
        assert second_runner is not first_runner
        assert first_runner.cancelled()
        assert qa._next_runs[1] > datetime.now(timezone.utc)

        await qa.edit_task.callback(qa, ctx, 1, "interval", "30")
        assert qa.db.execute(
            "SELECT interval FROM scheduled_tasks WHERE id = 1"
        ).fetchone() == (30,)
        third_runner = qa.running_tasks[1]
        assert third_runner is not second_runner
        assert second_runner.cancelled()
        next_run = qa._next_runs[1]
        delta = next_run - datetime.now(timezone.utc)
        assert delta.total_seconds() > 29 * 60
        await _stop_runners(qa)

    asyncio.run(scenario())


def test_edit_target_validates_guild_and_permissions(env):
    qa, ctx = env.qa, env.ctx

    async def scenario():
        await qa.schedule(ctx, "details", 5)
        other_ctx = SimpleNamespace(
            guild=ctx.guild,
            channel=env.configured,
            author=SimpleNamespace(
                id=9,
                guild_permissions=SimpleNamespace(manage_guild=False),
            ),
            send=AsyncMock(),
        )
        await qa.edit_task.callback(qa, other_ctx, 1, "target", "22")
        assert "only manage" in other_ctx.send.await_args.args[0]
        assert qa.db.execute(
            "SELECT target_channel_id FROM scheduled_tasks WHERE id = 1"
        ).fetchone() == (None,)

        ctx.author.guild_permissions.manage_guild = True
        await qa.edit_task.callback(qa, ctx, 1, "target", "<#22>")
        assert qa.db.execute(
            "SELECT target_channel_id FROM scheduled_tasks WHERE id = 1"
        ).fetchone() == (22,)
        assert "<#22>" in ctx.send.await_args.args[0]

        await qa.edit_task.callback(qa, ctx, 1, "target", "33")
        assert "not in this server" in ctx.send.await_args.args[0]
        assert qa.db.execute(
            "SELECT target_channel_id FROM scheduled_tasks WHERE id = 1"
        ).fetchone() == (22,)

        await qa.edit_task.callback(qa, ctx, 1, "target", "999")
        assert "couldn't find" in ctx.send.await_args.args[0]
        assert qa.db.execute(
            "SELECT target_channel_id FROM scheduled_tasks WHERE id = 1"
        ).fetchone() == (22,)

        ctx.channel = env.target
        await qa.edit_task.callback(qa, ctx, 1, "target", "here")
        assert qa.db.execute(
            "SELECT target_channel_id FROM scheduled_tasks WHERE id = 1"
        ).fetchone() == (22,)

        ctx.channel = env.foreign
        await qa.edit_task.callback(qa, ctx, 1, "target", "here")
        assert "not in this server" in ctx.send.await_args.args[0]
        assert qa.db.execute(
            "SELECT target_channel_id FROM scheduled_tasks WHERE id = 1"
        ).fetchone() == (22,)

        await qa.edit_task.callback(qa, ctx, 1, "target", "none")
        assert qa.db.execute(
            "SELECT target_channel_id FROM scheduled_tasks WHERE id = 1"
        ).fetchone() == (None,)
        assert "<#11>" in ctx.send.await_args.args[0]

    asyncio.run(scenario())


def test_pause_resume_run_now_and_runner_state(env):
    qa, ctx = env.qa, env.ctx

    async def scenario():
        await qa.schedule(ctx, "details", 5)
        qa._reconcile_tasks()
        assert 1 in qa.running_tasks
        assert 1 in qa._next_runs
        first_runner = qa.running_tasks[1]

        await qa.pause_task.callback(qa, ctx, 1)
        assert "paused" in ctx.send.await_args.args[0]
        assert qa.db.execute(
            "SELECT status FROM scheduled_tasks WHERE id = 1"
        ).fetchone() == ("paused",)
        assert 1 not in qa.running_tasks
        assert 1 not in qa._next_runs
        assert first_runner.cancelled()
        qa._reconcile_tasks()
        assert 1 not in qa.running_tasks
        assert 1 not in qa._next_runs

        env.configured.send.reset_mock()
        await qa.run_task.callback(qa, ctx, 1)
        insulter.qa_insult.assert_awaited_once()
        env.configured.send.assert_awaited_once()
        assert "delivered" in ctx.send.await_args.args[0]
        assert qa.db.execute(
            "SELECT status, delivery_status FROM scheduled_tasks WHERE id = 1"
        ).fetchone() == ("paused", "delivered")
        assert 1 not in qa._next_runs
        assert 1 not in qa.running_tasks

        await qa.resume_task.callback(qa, ctx, 1)
        assert "resumed" in ctx.send.await_args.args[0]
        assert qa.db.execute(
            "SELECT status FROM scheduled_tasks WHERE id = 1"
        ).fetchone()[0] in ("pending", "running")
        assert 1 in qa.running_tasks
        assert 1 in qa._next_runs
        runner_before = qa.running_tasks[1]
        next_before = qa._next_runs[1]

        await qa.run_task.callback(qa, ctx, 1)
        assert qa.running_tasks[1] is runner_before
        assert qa._next_runs[1] == next_before
        assert qa.db.execute(
            "SELECT status FROM scheduled_tasks WHERE id = 1"
        ).fetchone() == ("running",)
        await _stop_runners(qa)

    asyncio.run(scenario())


def test_management_permissions_for_pause_resume_run(env):
    qa, ctx = env.qa, env.ctx

    async def scenario():
        await qa.schedule(ctx, "details", 5)
        other_ctx = SimpleNamespace(
            guild=ctx.guild,
            channel=env.configured,
            author=SimpleNamespace(
                id=9,
                guild_permissions=SimpleNamespace(manage_guild=False),
            ),
            send=AsyncMock(),
        )
        for command, args in (
            (qa.pause_task, (1,)),
            (qa.resume_task, (1,)),
            (qa.run_task, (1,)),
        ):
            other_ctx.send.reset_mock()
            await command.callback(qa, other_ctx, *args)
            assert "only manage" in other_ctx.send.await_args.args[0]
        assert qa.db.execute(
            "SELECT status, delivery_status FROM scheduled_tasks WHERE id = 1"
        ).fetchone() == ("pending", None)
        insulter.qa_insult.assert_not_awaited()
        env.configured.send.assert_not_awaited()

        ctx.author.guild_permissions.manage_guild = True
        await qa.pause_task.callback(qa, ctx, 1)
        await qa.resume_task.callback(qa, ctx, 1)
        await qa.run_task.callback(qa, ctx, 1)
        assert insulter.qa_insult.await_count == 1
        await _stop_runners(qa)

    asyncio.run(scenario())


def test_resume_respects_active_cap_and_paused_is_not_running(env):
    qa, ctx = env.qa, env.ctx

    async def scenario():
        await qa.schedule(ctx, "first", 5)
        with qa.db:
            for index in range(4):
                qa.db.execute(
                    """INSERT INTO scheduled_tasks
                       (user_id, task_name, interval, status, guild_id, channel_id)
                       VALUES (4, ?, 5, 'pending', 1, 11)""",
                    (f"active-{index}",),
                )
            cursor = qa.db.execute(
                """INSERT INTO scheduled_tasks
                   (user_id, task_name, interval, status, guild_id, channel_id)
                   VALUES (4, 'paused-one', 5, 'paused', 1, 11)"""
            )
            paused_id = cursor.lastrowid
        assert qa.db.execute(
            """SELECT COUNT(*) FROM scheduled_tasks
               WHERE user_id = 4 AND guild_id = 1 AND channel_id = 11
               AND status IN ('pending', 'running')"""
        ).fetchone() == (5,)

        await qa.resume_task.callback(qa, ctx, paused_id)
        assert "active tasks" in ctx.send.await_args.args[0]
        assert qa.db.execute(
            "SELECT status FROM scheduled_tasks WHERE id = ?", (paused_id,)
        ).fetchone() == ("paused",)
        assert paused_id not in qa.running_tasks

        qa._reconcile_tasks()
        assert paused_id not in qa.running_tasks
        assert paused_id not in qa._next_runs
        assert len(qa.running_tasks) == 5
        await _stop_runners(qa)

        # Free an active slot (remove one), then resuming succeeds.
        await qa.remove_schedule(ctx, 1)
        await qa.resume_task.callback(qa, ctx, paused_id)
        assert qa.db.execute(
            "SELECT status FROM scheduled_tasks WHERE id = ?", (paused_id,)
        ).fetchone()[0] in ("pending", "running")
        assert paused_id in qa.running_tasks
        await _stop_runners(qa)

    asyncio.run(scenario())


def test_paused_task_stays_paused_across_tick(env):
    qa, ctx = env.qa, env.ctx

    async def scenario():
        await qa.schedule(ctx, "active", 5)
        await qa.schedule(ctx, "paused", 5)
        with qa.db:
            qa.db.execute(
                """UPDATE scheduled_tasks
                   SET status = 'running', delivery_status = 'sending' WHERE id = 1"""
            )
            qa.db.execute(
                "UPDATE scheduled_tasks SET status = 'paused' WHERE id = 2"
            )
        await qa._before_check_tasks_tick()
        assert qa.db.execute(
            "SELECT status, delivery_status FROM scheduled_tasks WHERE id = 1"
        ).fetchone() == ("pending", "interrupted")
        assert qa.db.execute(
            "SELECT status FROM scheduled_tasks WHERE id = 2"
        ).fetchone() == ("paused",)
        await qa._check_tasks_tick()
        assert 1 in qa.running_tasks
        assert 2 not in qa.running_tasks
        assert 2 not in qa._next_runs
        assert qa.db.execute(
            "SELECT status FROM scheduled_tasks WHERE id = 2"
        ).fetchone() == ("paused",)
        await _stop_runners(qa)

    asyncio.run(scenario())


def test_show_schedules_resolves_username_and_next_run(env):
    qa, ctx = env.qa, env.ctx

    async def scenario():
        await qa.schedule(ctx, "details", 5)
        with qa.db:
            qa.db.execute(
                "UPDATE users SET username = 'alice' WHERE user_id = 4"
            )
            qa.db.execute(
                """INSERT INTO scheduled_tasks
                   (user_id, task_name, interval, status, guild_id, channel_id)
                   VALUES (99, 'orphan', 10, 'pending', 1, 11)"""
            )
            qa.db.execute(
                "UPDATE scheduled_tasks SET target_channel_id = 22 WHERE id = 1"
            )
        qa._next_runs[1] = datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc)
        await qa.show_schedules(ctx)
        text = "\n".join(call.args[0] for call in ctx.send.await_args_list)
        assert "ID: 1" in text
        assert "details" in text
        assert "Status: active" in text
        assert "Next Run: 2026-01-02 03:04 UTC" in text
        assert "Target: <#22>" in text
        assert "alice" in text
        assert "<@4>" in text
        assert "orphan" not in text

        ctx.author.guild_permissions.manage_guild = True
        ctx.send.reset_mock()
        await qa.show_schedules(ctx)
        text = "\n".join(call.args[0] for call in ctx.send.await_args_list)
        assert "orphan" in text
        assert "User 99" in text
        assert "<@99>" in text
        assert "Status: active" in text

        with qa.db:
            qa.db.execute("DROP TABLE users")
        ctx.send.reset_mock()
        await qa.show_schedules(ctx)
        text = "\n".join(call.args[0] for call in ctx.send.await_args_list)
        assert "details" in text
        assert "User 4" in text
        assert "<@4>" in text

    asyncio.run(scenario())


def test_legacy_and_foreign_rows_are_inert_for_new_management_commands(env):
    qa, ctx = env.qa, env.ctx

    async def scenario():
        ctx.author.guild_permissions.manage_guild = True
        with qa.db:
            cursor = qa.db.execute(
                """INSERT INTO scheduled_tasks
                   (task_name, interval, status, user_id)
                   VALUES ('unscoped', 5, 'pending', 4)"""
            )
            unscoped_id = cursor.lastrowid
            cursor = qa.db.execute(
                """INSERT INTO scheduled_tasks
                   (task_name, interval, status, user_id, guild_id, channel_id)
                   VALUES ('other-guild', 5, 'pending', 4, 2, 11)"""
            )
            other_guild_id = cursor.lastrowid
            cursor = qa.db.execute(
                """INSERT INTO scheduled_tasks
                   (task_name, interval, status, user_id, guild_id, channel_id)
                   VALUES ('other-channel', 5, 'pending', 4, 1, 99)"""
            )
            other_channel_id = cursor.lastrowid

        for task_id in (unscoped_id, other_guild_id, other_channel_id):
            for command in (
                qa.pause_task,
                qa.resume_task,
                qa.run_task,
            ):
                ctx.send.reset_mock()
                await command.callback(qa, ctx, task_id)
                assert ctx.send.await_args.args[0] == f"No task with ID {task_id}."
            ctx.send.reset_mock()
            await qa.remove_schedule(ctx, task_id)
            assert ctx.send.await_args.args[0] == f"No task with ID {task_id}."
            ctx.send.reset_mock()
            await qa.edit_task.callback(qa, ctx, task_id, "interval", "10")
            assert ctx.send.await_args.args[0] == f"No task with ID {task_id}."
            ctx.send.reset_mock()
            await qa.edit_task.callback(qa, ctx, task_id, "target", "22")
            assert ctx.send.await_args.args[0] == f"No task with ID {task_id}."

        with qa.db:
            rows = qa.db.execute(
                "SELECT interval, status, target_channel_id FROM scheduled_tasks ORDER BY id"
            ).fetchall()
        assert rows == [(5, "pending", None)] * 3
        insulter.qa_insult.assert_not_awaited()
        env.configured.send.assert_not_awaited()
        env.target.send.assert_not_awaited()
        assert not qa.running_tasks

    asyncio.run(scenario())


def test_target_channel_delivery_fallback_and_missing(env):
    qa, ctx = env.qa, env.ctx

    async def scenario():
        await qa.schedule(ctx, "details", 5)
        with qa.db:
            qa.db.execute(
                "UPDATE scheduled_tasks SET target_channel_id = 22 WHERE id = 1"
            )
        await qa.execute_task_logic(1, "details")
        env.target.send.assert_awaited_once()
        env.configured.send.assert_not_awaited()
        assert qa.db.execute(
            "SELECT delivery_status, last_run IS NOT NULL FROM scheduled_tasks WHERE id = 1"
        ).fetchone() == ("delivered", 1)

        env.target.send.reset_mock()
        with qa.db:
            qa.db.execute(
                "UPDATE scheduled_tasks SET target_channel_id = 999, last_run = 'previous' WHERE id = 1"
            )
        await qa.execute_task_logic(1, "details")
        assert qa.db.execute(
            "SELECT delivery_status, last_run FROM scheduled_tasks WHERE id = 1"
        ).fetchone() == ("failed", "previous")
        env.target.send.assert_not_awaited()
        env.configured.send.assert_not_awaited()

        with qa.db:
            qa.db.execute(
                "UPDATE scheduled_tasks SET target_channel_id = 33 WHERE id = 1"
            )
        await qa.execute_task_logic(1, "details")
        assert qa.db.execute(
            "SELECT delivery_status FROM scheduled_tasks WHERE id = 1"
        ).fetchone() == ("failed",)
        env.foreign.send.assert_not_awaited()

        with qa.db:
            qa.db.execute(
                "UPDATE scheduled_tasks SET target_channel_id = NULL WHERE id = 1"
            )
        await qa.execute_task_logic(1, "details")
        env.configured.send.assert_awaited_once()
        assert qa.db.execute(
            "SELECT delivery_status, last_run FROM scheduled_tasks WHERE id = 1"
        ).fetchone()[0] == "delivered"

        # A valid target works even if the configured channel is unavailable.
        with qa.db:
            qa.db.execute(
                "UPDATE scheduled_tasks SET target_channel_id = 22 WHERE id = 1"
            )
        env.target.send.reset_mock()
        env.channels.pop(11)
        await qa.execute_task_logic(1, "details")
        env.target.send.assert_awaited_once()
        assert qa.db.execute(
            "SELECT delivery_status FROM scheduled_tasks WHERE id = 1"
        ).fetchone() == ("delivered",)

    asyncio.run(scenario())


def test_add_topic_deduplicates_and_enforces_cap(env):
    agent, ctx = env.agent, env.ctx

    async def scenario():
        await agent.add_topic.callback(agent, ctx, " Cycling ", " Example.org ")
        await agent.add_topic.callback(agent, ctx, "cycling", "example.org")
        assert "already" in ctx.send.await_args.args[0]
        assert agent.db.execute(
            "SELECT topic, source FROM preferences WHERE user_id = 4"
        ).fetchall() == [("Cycling", "Example.org")]

        await agent.add_topic.callback(agent, ctx, "cycling", "other.org")
        assert agent.db.execute(
            "SELECT COUNT(*) FROM preferences WHERE user_id = 4"
        ).fetchone() == (2,)

        for index in range(2, agent.MAX_TOPICS_PER_USER):
            await agent.add_topic.callback(
                agent, ctx, f"topic-{index}", "example.org"
            )
        assert agent.db.execute(
            "SELECT COUNT(*) FROM preferences WHERE user_id = 4"
        ).fetchone() == (agent.MAX_TOPICS_PER_USER,)

        await agent.add_topic.callback(agent, ctx, "overflow", "example.org")
        assert "at most" in ctx.send.await_args.args[0]
        assert agent.db.execute(
            "SELECT COUNT(*) FROM preferences WHERE user_id = 4"
        ).fetchone() == (agent.MAX_TOPICS_PER_USER,)

    asyncio.run(scenario())


def test_list_and_remove_topic_by_index_source_and_ambiguity(env):
    agent, ctx = env.agent, env.ctx

    async def scenario():
        await agent.add_topic.callback(agent, ctx, "cycling", "example.org")
        await agent.add_topic.callback(agent, ctx, "cycling", "other.org")
        await agent.add_topic.callback(agent, ctx, "weather")
        ctx.send.reset_mock()
        await agent.list_topics.callback(agent, ctx)
        listing = "\n".join(call.args[0] for call in ctx.send.await_args_list)
        assert "1. Topic: cycling, Source: example.org" in listing
        assert "2. Topic: cycling, Source: other.org" in listing
        assert "3. Topic: weather, Source: any" in listing

        await agent.remove_topic.callback(agent, ctx, "cycling")
        assert "multiple sources" in ctx.send.await_args.args[0]
        assert agent.db.execute(
            "SELECT COUNT(*) FROM preferences WHERE user_id = 4"
        ).fetchone() == (3,)

        await agent.remove_topic.callback(agent, ctx, "cycling", "example.org")
        assert "Removed topic 'cycling'" in ctx.send.await_args.args[0]
        assert agent.db.execute(
            "SELECT topic, source FROM preferences WHERE user_id = 4 ORDER BY rowid"
        ).fetchall() == [("cycling", "other.org"), ("weather", "")]

        await agent.remove_topic.callback(agent, ctx, "1")
        assert agent.db.execute(
            "SELECT topic, source FROM preferences WHERE user_id = 4"
        ).fetchall() == [("weather", "")]

        await agent.remove_topic.callback(agent, ctx, "99")
        assert "no topic number" in ctx.send.await_args.args[0].lower()
        await agent.remove_topic.callback(agent, ctx, "missing")
        assert "No topic matching" in ctx.send.await_args.args[0]

    asyncio.run(scenario())


def test_clear_topics_and_user_isolation(env):
    agent, ctx = env.agent, env.ctx

    def make_ctx(user_id, name="Other"):
        return SimpleNamespace(
            guild=ctx.guild,
            channel=ctx.channel,
            author=SimpleNamespace(
                id=user_id,
                name=name,
                guild_permissions=SimpleNamespace(manage_guild=False),
            ),
            send=AsyncMock(),
        )

    other = make_ctx(5)

    async def scenario():
        await agent.add_topic.callback(agent, ctx, "cycling", "example.org")
        await agent.add_topic.callback(agent, ctx, "weather")
        await agent.add_topic.callback(agent, other, "private", "secret.org")

        await agent.remove_topic.callback(agent, other, "cycling")
        assert agent.db.execute(
            "SELECT COUNT(*) FROM preferences WHERE user_id = 4"
        ).fetchone() == (2,)

        await agent.clear_topics.callback(agent, ctx, "nonsense")
        assert "Usage:" in ctx.send.await_args.args[0]
        assert agent.db.execute(
            "SELECT COUNT(*) FROM preferences WHERE user_id = 4"
        ).fetchone() == (2,)

        await agent.clear_topics.callback(agent, ctx)
        assert "Removed 2 topics" in ctx.send.await_args.args[0]
        assert agent.db.execute(
            "SELECT COUNT(*) FROM preferences WHERE user_id = 4"
        ).fetchone() == (0,)
        assert agent.db.execute(
            "SELECT topic, source FROM preferences WHERE user_id = 5"
        ).fetchall() == [("private", "secret.org")]

        await agent.list_topics.callback(agent, ctx)
        assert ctx.send.await_args.args[0] == (
            "You have no topics in your preferences."
        )
        await agent.clear_topics.callback(agent, ctx)
        assert ctx.send.await_args.args[0] == (
            "You have no topics in your preferences."
        )
        await agent.clear_topics.callback(agent, other, "confirm")
        assert agent.db.execute(
            "SELECT COUNT(*) FROM preferences WHERE user_id = 5"
        ).fetchone() == (0,)

    asyncio.run(scenario())
