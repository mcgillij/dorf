"""Shared, guild-scoped scheduling and delivery for NewsAgent and Insulter."""

import asyncio
import logging
import sqlite3
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone

from discord import app_commands
from discord.ext import commands, tasks

from bot import config, server_config
from bot.db import open_db
from bot.migrations import SCHEDULED_TASK_MIGRATIONS, apply_migrations
from bot.slash import (
    filter_choices,
    filter_int_choices,
    respond_autocomplete,
)
from bot.guild_scope import (
    GuildCog,
    configured_channel,
    configured_guild_id,
    in_configured_guild,
)
from bot.utilities import split_message

logger = logging.getLogger(__name__)


class ScheduledTaskCog(GuildCog):
    CHECK_INTERVAL_MINUTES = 1
    MIN_INTERVAL_MINUTES = 5
    MAX_TASKS_PER_USER = 5
    DB_NAME = "scheduled_tasks.db"
    MIGRATIONS = SCHEDULED_TASK_MIGRATIONS

    def __init__(self, bot, db_path):
        self.bot = bot
        self.db_path = db_path
        self.db = open_db(db_path)
        self._initialize_tables()
        self.running_tasks = {}
        self._next_runs = {}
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
        guild_id = configured_guild_id()
        channel_id = server_config.get_chat_channel_id(guild_id)
        if channel_id is None:
            channel_id = config.CHAT_CHANNEL_ID
        return guild_id, channel_id

    def _initialize_tables(self):
        apply_migrations(
            self.db,
            self.MIGRATIONS,
            self.DB_NAME,
            path=self.db_path,
        )
        self._initialize_extra_tables()

    async def cog_unload(self):
        self.check_tasks.cancel()
        for runner in self.running_tasks.values():
            runner.cancel()
        await asyncio.gather(*self.running_tasks.values(), return_exceptions=True)
        self.running_tasks.clear()
        self._next_runs.clear()
        self.db.close()

    def _owner(self, task_id):
        row = self.db.execute(
            "SELECT user_id FROM scheduled_tasks WHERE id = ? AND guild_id = ? AND channel_id = ?",
            (task_id, *self._scope()),
        ).fetchone()
        return row[0] if row else None

    def _task(self, task_id):
        """Return scoped task details, or None for legacy/foreign rows."""
        return self.db.execute(
            """SELECT user_id, task_name, interval, status, target_channel_id
               FROM scheduled_tasks
               WHERE id = ? AND guild_id = ? AND channel_id = ?""",
            (task_id, *self._scope()),
        ).fetchone()

    @staticmethod
    def _can_manage(ctx, owner):
        permissions = getattr(getattr(ctx, "author", None), "guild_permissions", None)
        return owner == ctx.author.id or bool(
            getattr(permissions, "manage_guild", False)
        )

    def _effective_interval(self, interval):
        try:
            minutes = int(interval)
        except (TypeError, ValueError):
            minutes = self.MIN_INTERVAL_MINUTES
        return max(self.MIN_INTERVAL_MINUTES, minutes)

    def _set_next_run(self, task_id, interval):
        next_run = datetime.now(timezone.utc) + timedelta(
            minutes=self._effective_interval(interval)
        )
        self._next_runs[task_id] = next_run
        return next_run

    @staticmethod
    def _format_timestamp(value):
        if value is None:
            return "Never"
        if isinstance(value, datetime):
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        return str(value)

    def _delivery_channel(self, task_id):
        row = self.db.execute(
            """SELECT target_channel_id FROM scheduled_tasks
               WHERE id = ? AND guild_id = ? AND channel_id = ?""",
            (task_id, *self._scope()),
        ).fetchone()
        if row is None:
            return None
        target_channel_id = row[0]
        if target_channel_id is None:
            return configured_channel(self.bot)
        channel = self.bot.get_channel(target_channel_id)
        if channel is None:
            return None
        if not in_configured_guild(getattr(channel, "guild", None)):
            return None
        return channel

    async def execute_task_logic(self, task_id: int, task_name: str):
        guild_id, _channel_id = self._scope()
        if guild_id is not None and not server_config.is_feature_enabled(
            guild_id, "schedules"
        ):
            return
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
            channel = self._delivery_channel(task_id)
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
            self._set_next_run(task_id, interval)
            await asyncio.sleep(self._effective_interval(interval) * 60)
            try:
                await self.execute_task_logic(task_id, name)
            except sqlite3.Error:
                logger.exception("Unable to update scheduled task %s", task_id)

    async def _cancel_runner(self, task_id):
        self._next_runs.pop(task_id, None)
        runner = self.running_tasks.pop(task_id, None)
        if runner:
            runner.cancel()
            await asyncio.gather(runner, return_exceptions=True)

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
            self._next_runs.pop(task_id, None)
        for task_id in set(self._next_runs) - current:
            self._next_runs.pop(task_id, None)
        for task_id, name, interval in rows:
            runner = self.running_tasks.get(task_id)
            if runner and not runner.done():
                continue
            if runner and not runner.cancelled() and runner.exception():
                logger.error("Scheduled task %s failed", task_id, exc_info=runner.exception())
            with self.db:
                self.db.execute("UPDATE scheduled_tasks SET status = 'running' WHERE id = ?", (task_id,))
            self._set_next_run(task_id, interval)
            self.running_tasks[task_id] = asyncio.create_task(self._runner(task_id, name, interval))

    async def schedule(self, ctx, task_name, interval):
        guild_id, channel_id = self._scope()
        if guild_id is not None and not server_config.is_feature_enabled(
            guild_id, "schedules"
        ):
            await ctx.send(
                "Schedules are disabled in this server. Ask an admin to enable "
                "`features.schedules`."
            )
            return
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
        if not self._can_manage(ctx, owner):
            await ctx.send("You can only remove your own tasks.")
            return
        with self.db:
            self.db.execute(
                "DELETE FROM scheduled_tasks WHERE id = ? AND guild_id = ? AND channel_id = ?",
                (task_id, *self._scope()),
            )
        await self._cancel_runner(task_id)
        await ctx.send(f"Task with ID {task_id} has been removed.")

    def _resolve_target_channel(self, ctx, raw_value):
        """Return (ok, channel_id, channel_or_message)."""
        raw = (raw_value or "").strip()
        lowered = raw.casefold()
        if not raw:
            return False, None, "Specify a channel, `here`, or `none`."
        if lowered in {"none", "reset", "off", "configured", "default"}:
            return True, None, None
        if lowered == "here":
            channel = getattr(ctx, "channel", None)
            if channel is None or getattr(channel, "id", None) is None:
                return False, None, "I can't determine the current channel."
            guild = getattr(channel, "guild", None) or getattr(ctx, "guild", None)
            if not in_configured_guild(guild):
                return False, None, "That channel is not in this server."
            return True, int(channel.id), channel

        text = raw
        if text.startswith("<#") and text.endswith(">"):
            text = text[2:-1]
        elif text.startswith("#"):
            text = text[1:]
        channel = None
        target_id = None
        try:
            target_id = int(text)
        except (TypeError, ValueError):
            guild = getattr(ctx, "guild", None)
            wanted = text.casefold()
            for candidate in getattr(guild, "channels", None) or []:
                if getattr(candidate, "name", "").casefold() == wanted:
                    channel = candidate
                    break
            if channel is None or getattr(channel, "id", None) is None:
                return False, None, "I couldn't find an accessible channel with that name or ID."
            target_id = int(channel.id)
        if target_id <= 0:
            return False, None, "I couldn't find an accessible channel with that ID."
        if channel is None:
            channel = self.bot.get_channel(target_id)
        if channel is None:
            return False, None, "I couldn't find an accessible channel with that ID."
        if not in_configured_guild(getattr(channel, "guild", None)):
            return False, None, "That channel is not in this server."
        return True, target_id, channel

    def _task_id_choices(self, interaction, limit=100):
        try:
            guild_id, channel_id = self._scope()
        except Exception:
            return []
        user = getattr(interaction, "user", None)
        user_id = getattr(user, "id", None)
        perms = getattr(user, "guild_permissions", None)
        is_mod = bool(getattr(perms, "manage_guild", False))
        try:
            rows = self.db.execute(
                """SELECT id, task_name FROM scheduled_tasks
                   WHERE guild_id = ? AND channel_id = ?
                   AND (user_id = ? OR ?) ORDER BY id LIMIT ?""",
                (guild_id, channel_id, user_id, int(is_mod), max(1, min(int(limit), 100))),
            ).fetchall()
        except Exception:
            return []
        return [(f"#{task_id} — {name}", task_id) for task_id, name in rows]

    @commands.hybrid_command(
        name="edit_task",
        description="Edit a scheduled task's interval or delivery target.",
    )
    @app_commands.describe(
        task_id="scheduled task ID",
        field="interval or target",
        value="minutes, channel mention/ID, here, or none",
    )
    async def edit_task(self, ctx, task_id: int, field: str, value: str = ""):
        """Edit a scheduled task's interval or delivery target.

        Examples:
            `#edit_task 3 interval 30` — change the interval (minimum 5 minutes).
            `#edit_task 3 target <#123456789012345678>` — deliver to a channel in this server.
            `#edit_task 3 target 123456789012345678` — deliver by channel ID.
            `#edit_task 3 target here` — deliver to the current channel.
            `#edit_task 3 target none` — reset to the configured delivery channel.
        """
        row = self._task(task_id)
        if row is None:
            await ctx.send(f"No task with ID {task_id}.")
            return
        owner, _name, _interval, status, _target = row
        if not self._can_manage(ctx, owner):
            await ctx.send("You can only manage your own tasks.")
            return
        field_name = (field or "").strip().casefold()
        if field_name == "interval":
            try:
                minutes = int(str(value).strip())
            except (TypeError, ValueError):
                await ctx.send("Interval must be a whole number of minutes.")
                return
            interval = max(self.MIN_INTERVAL_MINUTES, minutes)
            with self.db:
                self.db.execute(
                    """UPDATE scheduled_tasks SET interval = ?
                       WHERE id = ? AND guild_id = ? AND channel_id = ?""",
                    (interval, task_id, *self._scope()),
                )
            if status != "paused":
                await self._cancel_runner(task_id)
                self._reconcile_tasks()
            suffix = (
                f" (minimum is {self.MIN_INTERVAL_MINUTES})"
                if interval != minutes
                else ""
            )
            await ctx.send(
                f"Task with ID {task_id} now runs every {interval} minutes{suffix}."
            )
            return
        if field_name == "target":
            ok, target_id, detail = self._resolve_target_channel(ctx, value)
            if not ok:
                await ctx.send(detail)
                return
            with self.db:
                self.db.execute(
                    """UPDATE scheduled_tasks SET target_channel_id = ?
                       WHERE id = ? AND guild_id = ? AND channel_id = ?""",
                    (target_id, task_id, *self._scope()),
                )
            if target_id is None:
                await ctx.send(
                    f"Task with ID {task_id} will use the configured delivery channel "
                    f"<#{self._scope()[1]}>."
                )
            else:
                await ctx.send(
                    f"Task with ID {task_id} will now deliver to <#{target_id}>."
                )
            return
        await ctx.send("Usage: `edit_task <task_id> interval <minutes>` or "
                       "`edit_task <task_id> target <#channel|channel-id|here|none>`.")

    @commands.hybrid_command(
        name="pause_task",
        description="Pause a scheduled task until resumed.",
    )
    async def pause_task(self, ctx, task_id: int):
        """Pause a scheduled task so it stops running until resumed.

        Example: `#pause_task 3`
        """
        row = self._task(task_id)
        if row is None:
            await ctx.send(f"No task with ID {task_id}.")
            return
        owner, _name, _interval, status, _target = row
        if not self._can_manage(ctx, owner):
            await ctx.send("You can only manage your own tasks.")
            return
        if status == "paused":
            await ctx.send(f"Task with ID {task_id} is already paused.")
            return
        with self.db:
            self.db.execute(
                """UPDATE scheduled_tasks SET status = 'paused'
                   WHERE id = ? AND guild_id = ? AND channel_id = ?""",
                (task_id, *self._scope()),
            )
        await self._cancel_runner(task_id)
        await ctx.send(f"Task with ID {task_id} has been paused.")

    @commands.hybrid_command(
        name="resume_task",
        description="Resume a paused scheduled task.",
    )
    async def resume_task(self, ctx, task_id: int):
        """Resume a paused scheduled task.

        Example: `#resume_task 3`
        """
        row = self._task(task_id)
        if row is None:
            await ctx.send(f"No task with ID {task_id}.")
            return
        owner, _name, _interval, status, _target = row
        if not self._can_manage(ctx, owner):
            await ctx.send("You can only manage your own tasks.")
            return
        if status != "paused":
            await ctx.send(f"Task with ID {task_id} is not paused.")
            return
        active = self.db.execute(
            """SELECT COUNT(*) FROM scheduled_tasks
               WHERE user_id = ? AND guild_id = ? AND channel_id = ?
               AND status IN ('pending', 'running')""",
            (owner, *self._scope()),
        ).fetchone()[0]
        if active >= self.MAX_TASKS_PER_USER:
            await ctx.send(
                f"This user already has {self.MAX_TASKS_PER_USER} active tasks — "
                "pause or remove one first."
            )
            return
        with self.db:
            self.db.execute(
                """UPDATE scheduled_tasks SET status = 'pending'
                   WHERE id = ? AND guild_id = ? AND channel_id = ?""",
                (task_id, *self._scope()),
            )
        self._reconcile_tasks()
        await ctx.send(f"Task with ID {task_id} has been resumed.")

    @commands.hybrid_command(
        name="run_task",
        description="Run a scheduled task immediately without changing its next run.",
    )
    async def run_task(self, ctx, task_id: int):
        """Run a scheduled task immediately without changing its next run.

        Example: `#run_task 3`
        """
        row = self._task(task_id)
        if row is None:
            await ctx.send(f"No task with ID {task_id}.")
            return
        owner, name, _interval, _status, _target = row
        if not self._can_manage(ctx, owner):
            await ctx.send("You can only manage your own tasks.")
            return
        await self.execute_task_logic(task_id, name)
        delivery = self.db.execute(
            """SELECT delivery_status FROM scheduled_tasks
               WHERE id = ? AND guild_id = ? AND channel_id = ?""",
            (task_id, *self._scope()),
        ).fetchone()
        status_text = delivery[0] if delivery else "unknown"
        await ctx.send(
            f"Task with ID {task_id} ran now (delivery: {status_text or 'unknown'})."
        )

    @edit_task.autocomplete("task_id")
    @pause_task.autocomplete("task_id")
    @resume_task.autocomplete("task_id")
    @run_task.autocomplete("task_id")
    async def task_id_autocomplete(self, interaction, current):
        await respond_autocomplete(
            interaction,
            filter_int_choices(self._task_id_choices(interaction), current),
        )

    @edit_task.autocomplete("field")
    async def edit_task_field_autocomplete(self, interaction, current):
        await respond_autocomplete(
            interaction,
            filter_choices([("interval", "interval"), ("target", "target")], current),
        )

    async def show_schedules(self, ctx):
        permissions = getattr(getattr(ctx, "author", None), "guild_permissions", None)
        is_mod = bool(getattr(permissions, "manage_guild", False))
        base_params = (*self._scope(), ctx.author.id, is_mod)
        try:
            rows = self.db.execute(
                """SELECT t.id, t.task_name, t.interval, t.last_run, t.delivery_status,
                          t.user_id, t.status, t.target_channel_id, u.username
                   FROM scheduled_tasks t
                   LEFT JOIN users u ON u.user_id = t.user_id
                   WHERE t.guild_id = ? AND t.channel_id = ?
                   AND (t.user_id = ? OR ?) ORDER BY t.id""",
                base_params,
            ).fetchall()
        except sqlite3.OperationalError:
            rows = self.db.execute(
                """SELECT id, task_name, interval, last_run, delivery_status,
                          user_id, status, target_channel_id, NULL
                   FROM scheduled_tasks
                   WHERE guild_id = ? AND channel_id = ?
                   AND (user_id = ? OR ?) ORDER BY id""",
                base_params,
            ).fetchall()
        configured_channel_id = self._scope()[1]
        lines = []
        for (
            tid,
            name,
            minutes,
            last,
            delivery,
            uid,
            status,
            target_channel_id,
            username,
        ) in rows:
            status_label = "paused" if status == "paused" else "active"
            user_label = (
                f"{username} (<@{uid}>)" if username else f"User {uid} (<@{uid}>)"
            )
            target_label = f"<#{target_channel_id or configured_channel_id}>"
            if status == "paused":
                next_label = "Paused"
            else:
                next_run = self._next_runs.get(tid)
                next_label = (
                    self._format_timestamp(next_run) if next_run else "Not scheduled"
                )
            last_label = self._format_timestamp(last) if last else "Never"
            lines.append(
                f"ID: {tid} | Name: {name} | Interval: {minutes} mins | "
                f"Status: {status_label} | Target: {target_label} | "
                f"Next Run: {next_label} | Last Run: {last_label} | "
                f"Delivery: {delivery or 'pending'} | User: {user_label}"
            )
        for chunk in split_message("\n".join(lines) or "No scheduled tasks found."):
            await ctx.send(chunk)
