"""Shared, guild-scoped scheduling and delivery for NewsAgent and Insulter."""

import asyncio
import logging
import sqlite3
from collections.abc import AsyncIterator

from discord.ext import tasks

from bot import config
from bot.db import open_db
from bot.guild_scope import GuildCog, configured_channel, configured_guild_id
from bot.utilities import split_message

logger = logging.getLogger(__name__)


class ScheduledTaskCog(GuildCog):
    CHECK_INTERVAL_MINUTES = 1
    MIN_INTERVAL_MINUTES = 5
    MAX_TASKS_PER_USER = 5

    def __init__(self, bot, db_path):
        self.bot = bot
        self.db = open_db(db_path)
        self._initialize_tables()
        self.running_tasks = {}
        self.check_tasks = tasks.loop(minutes=self.CHECK_INTERVAL_MINUTES)(
            self._check_tasks_tick
        )
        self.check_tasks.before_loop(self._before_check_tasks_tick)
        self.check_tasks.start()

    def _initialize_extra_tables(self) -> None:
        """Create cog-specific tables."""

    def task_messages(self, user_id: int, task_name: str) -> AsyncIterator[dict]:
        """Yield keyword arguments for each scheduled Discord send."""
        raise NotImplementedError

    @staticmethod
    def _scope():
        return configured_guild_id(), config.CHAT_CHANNEL_ID

    def _initialize_tables(self):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS scheduled_tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_name TEXT NOT NULL,
                    interval INTEGER NOT NULL,
                    last_run TIMESTAMP,
                    status TEXT NOT NULL,
                    user_id INTEGER NOT NULL,
                    FOREIGN KEY (user_id) REFERENCES users (user_id)
                )
            """)
            # Unscoped legacy schedules stay dormant until their audience is known.
            columns = {row[1] for row in self.db.execute("PRAGMA table_info(scheduled_tasks)")}
            for column, kind in (
                ("guild_id", "INTEGER"), ("channel_id", "INTEGER"),
                ("last_attempt", "TIMESTAMP"), ("delivery_status", "TEXT"),
            ):
                if column not in columns:
                    self.db.execute(f"ALTER TABLE scheduled_tasks ADD COLUMN {column} {kind}")
            self.db.execute("""
                CREATE INDEX IF NOT EXISTS scheduled_audience
                ON scheduled_tasks(guild_id, channel_id, user_id)
            """)
            self._initialize_extra_tables()

    async def cog_unload(self):
        self.check_tasks.cancel()
        for runner in self.running_tasks.values():
            runner.cancel()
        await asyncio.gather(*self.running_tasks.values(), return_exceptions=True)
        self.running_tasks.clear()
        self.db.close()

    def _owner(self, task_id):
        row = self.db.execute(
            "SELECT user_id FROM scheduled_tasks WHERE id = ? AND guild_id = ? AND channel_id = ?",
            (task_id, *self._scope()),
        ).fetchone()
        return row[0] if row else None

    async def execute_task_logic(self, task_id: int, task_name: str):
        user_id = self._owner(task_id)
        if user_id is None:
            return
        with self.db:
            self.db.execute(
                """UPDATE scheduled_tasks SET last_attempt = CURRENT_TIMESTAMP,
                   delivery_status = 'sending' WHERE id = ?""", (task_id,),
            )
        sent = 0
        try:
            channel = configured_channel(self.bot)
            if channel is None:
                raise RuntimeError("No configured delivery channel")
            async for message in self.task_messages(user_id, task_name):
                # The owner or a moderator can remove a task during generation.
                if self._owner(task_id) != user_id:
                    return
                await channel.send(**message)
                sent += 1
            if not sent:
                raise RuntimeError("No update to deliver")
        except asyncio.CancelledError:
            self._record_delivery(task_id, "partial" if sent else "interrupted")
            raise
        except Exception as exc:
            self._record_delivery(task_id, "partial" if sent else "failed")
            logger.error("task.delivery_failed id=%s sent=%s error=%s", task_id, sent, type(exc).__name__)
        else:
            self._record_delivery(task_id, "delivered")

    def _record_delivery(self, task_id, status):
        with self.db:
            self.db.execute(
                """UPDATE scheduled_tasks SET delivery_status = ?,
                   last_run = CASE WHEN ? = 'delivered' THEN CURRENT_TIMESTAMP ELSE last_run END
                   WHERE id = ? AND guild_id = ? AND channel_id = ?""",
                (status, status, task_id, *self._scope()),
            )

    async def _runner(self, task_id, name, interval):
        # Start a full interval after (re)start. A partial send is never replayed.
        while True:
            await asyncio.sleep(max(self.MIN_INTERVAL_MINUTES, interval) * 60)
            try:
                await self.execute_task_logic(task_id, name)
            except sqlite3.Error:
                logger.exception("Unable to update scheduled task %s", task_id)

    async def _before_check_tasks_tick(self):
        await self.bot.wait_until_ready()
        with self.db:
            self.db.execute(
                """UPDATE scheduled_tasks SET status = 'pending',
                   delivery_status = CASE WHEN delivery_status = 'sending'
                       THEN 'interrupted' ELSE delivery_status END
                   WHERE guild_id = ? AND channel_id = ? AND status = 'running'""",
                self._scope(),
            )

    async def _check_tasks_tick(self):
        try:
            self._reconcile_tasks()
        except sqlite3.Error:
            logger.exception("Scheduled task reconciliation failed, retrying next tick")

    def _reconcile_tasks(self):
        # Enforce the cap here too, including operator-restored legacy rows.
        rows = self.db.execute(
            """SELECT id, task_name, interval FROM (
                   SELECT id, task_name, interval,
                          ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY id) AS position
                   FROM scheduled_tasks WHERE guild_id = ? AND channel_id = ?
                   AND status IN ('pending', 'running')
               ) WHERE position <= ?""",
            (*self._scope(), self.MAX_TASKS_PER_USER),
        ).fetchall()
        current = {row[0] for row in rows}
        for task_id in set(self.running_tasks) - current:
            self.running_tasks.pop(task_id).cancel()
        for task_id, name, interval in rows:
            runner = self.running_tasks.get(task_id)
            if runner and not runner.done():
                continue
            if runner and not runner.cancelled() and runner.exception():
                logger.error("Scheduled task %s failed", task_id, exc_info=runner.exception())
            with self.db:
                self.db.execute("UPDATE scheduled_tasks SET status = 'running' WHERE id = ?", (task_id,))
            self.running_tasks[task_id] = asyncio.create_task(self._runner(task_id, name, interval))

    async def schedule(self, ctx, task_name, interval):
        guild_id, channel_id = self._scope()
        if configured_channel(self.bot) is None:
            await ctx.send("The scheduled delivery channel is unavailable.")
            return
        interval = max(self.MIN_INTERVAL_MINUTES, interval)
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO users (user_id, username) VALUES (?, ?)",
                (ctx.author.id, ctx.author.name),
            )
            inserted = self.db.execute(
                """INSERT INTO scheduled_tasks
                   (user_id, task_name, interval, status, guild_id, channel_id)
                   SELECT ?, ?, ?, 'pending', ?, ?
                   WHERE (SELECT COUNT(*) FROM scheduled_tasks
                          WHERE user_id = ? AND guild_id = ? AND channel_id = ?) < ?""",
                (ctx.author.id, task_name, interval, guild_id, channel_id,
                 ctx.author.id, guild_id, channel_id, self.MAX_TASKS_PER_USER),
            )
        if not inserted.rowcount:
            await ctx.send(f"You already have {self.MAX_TASKS_PER_USER} tasks — remove one first.")
            return
        confirmation = f"Task '{task_name}' will post in <#{channel_id}> every {interval} minutes."
        for chunk in split_message(confirmation):
            await ctx.send(chunk)

    async def remove_schedule(self, ctx, task_id):
        owner = self._owner(task_id)
        if owner is None:
            await ctx.send(f"No task with ID {task_id}.")
            return
        if owner != ctx.author.id and not ctx.author.guild_permissions.manage_guild:
            await ctx.send("You can only remove your own tasks.")
            return
        with self.db:
            self.db.execute(
                "DELETE FROM scheduled_tasks WHERE id = ? AND guild_id = ? AND channel_id = ?",
                (task_id, *self._scope()),
            )
        runner = self.running_tasks.pop(task_id, None)
        if runner:
            runner.cancel()
            await asyncio.gather(runner, return_exceptions=True)
        await ctx.send(f"Task with ID {task_id} has been removed.")

    async def show_schedules(self, ctx):
        rows = self.db.execute(
            """SELECT id, task_name, interval, last_run, delivery_status, user_id
               FROM scheduled_tasks WHERE guild_id = ? AND channel_id = ?
               AND (user_id = ? OR ?) ORDER BY id""",
            (*self._scope(), ctx.author.id, ctx.author.guild_permissions.manage_guild),
        ).fetchall()
        lines = [
            f"ID: {tid}, Name: {name}, Interval: {minutes} mins, Last Run: {last or 'Never'}, "
            f"Delivery: {status or 'pending'}, User ID: {uid}"
            for tid, name, minutes, last, status, uid in rows
        ]
        for chunk in split_message("\n".join(lines) or "No scheduled tasks found."):
            await ctx.send(chunk)
