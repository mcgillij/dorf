"""Discord commands and scheduler for per-user reminders.

Both bots load this cog so ``!remind`` (Derf) and ``#remind`` (Nic) work
everywhere. The scheduler loop runs on both bots as well; duplicate delivery
is prevented by :func:`bot.reminders.claim_due`, which atomically claims due
rows with ``BEGIN IMMEDIATE`` in the shared reminders database.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime

from discord import app_commands
from discord.ext import commands, tasks

from bot import reminders
from bot.slash import (
    REMINDER_SCHEDULE_HINTS,
    filter_choices,
    interaction_guild_id,
    interaction_user_id,
    respond_autocomplete,
)
from bot.utilities import split_message

logger = logging.getLogger(__name__)

CHECK_INTERVAL_SECONDS = 10
MAX_REMINDERS_PER_TICK = 25


def _prefix(ctx) -> str:
    return getattr(ctx, "prefix", None) or "!"


def _can_manage(ctx) -> bool:
    """Manage Messages or Manage Server may view/cancel other users' reminders."""
    author = getattr(ctx, "author", None)
    perms = getattr(author, "guild_permissions", None)
    return bool(
        getattr(perms, "manage_messages", False)
        or getattr(perms, "manage_guild", False)
    )


def _scope_ids(ctx) -> tuple[int | None, int | None, int | None]:
    guild = getattr(ctx, "guild", None)
    channel = getattr(ctx, "channel", None)
    author = getattr(ctx, "author", None)
    guild_id = getattr(guild, "id", None) if guild is not None else None
    channel_id = getattr(channel, "id", None) if channel is not None else None
    author_id = getattr(author, "id", None) if author is not None else None
    return (
        int(guild_id) if guild_id is not None else None,
        int(author_id) if author_id is not None else None,
        int(channel_id) if channel_id is not None else None,
    )


def _delivery_text(reminder: reminders.Reminder) -> str:
    return f"⏰ <@{reminder.user_id}> Reminder: {reminder.message}"


async def _send_reminder(bot, reminder: reminders.Reminder, text: str) -> str:
    """Deliver via the stored channel, falling back to a DM. Returns channel|dm."""
    errors: list[str] = []
    channel = None
    get_channel = getattr(bot, "get_channel", None)
    if reminder.channel_id is not None and callable(get_channel):
        try:
            channel = get_channel(reminder.channel_id)
        except Exception as exc:
            errors.append(type(exc).__name__)
            channel = None
    if channel is not None:
        guild = getattr(channel, "guild", None)
        channel_guild_id = getattr(guild, "id", None) if guild is not None else None
        wrong_guild = (
            guild is not None
            and reminder.guild_id is not None
            and channel_guild_id != reminder.guild_id
        )
        if not wrong_guild:
            try:
                await channel.send(text)
                return "channel"
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                errors.append(type(exc).__name__)

    user = None
    get_user = getattr(bot, "get_user", None)
    if callable(get_user):
        try:
            user = get_user(reminder.user_id)
        except Exception as exc:
            errors.append(type(exc).__name__)
            user = None
    if user is None:
        fetch_user = getattr(bot, "fetch_user", None)
        if callable(fetch_user):
            try:
                user = await fetch_user(reminder.user_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                errors.append(type(exc).__name__)
                user = None
    if user is None:
        detail = f" ({','.join(errors)})" if errors else ""
        raise RuntimeError(f"No reminder delivery channel or user available{detail}")
    send = getattr(user, "send", None)
    if not callable(send):
        raise RuntimeError("Reminder user cannot receive direct messages")
    try:
        await send(text)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        errors.append(type(exc).__name__)
        raise RuntimeError(
            f"Reminder delivery failed ({','.join(errors)})"
        ) from exc
    return "dm"


async def deliver_reminder(
    bot,
    reminder: reminders.Reminder,
    *,
    now: datetime | None = None,
    db_path=None,
) -> reminders.Reminder | None:
    """Attempt delivery for one already-claimed reminder and record the result."""
    text = _delivery_text(reminder)
    try:
        via = await _send_reminder(bot, reminder, text)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning(
            "reminder.delivery_failed id=%s error=%s", reminder.id, type(exc).__name__
        )
        return await asyncio.to_thread(
            reminders.record_delivery,
            reminder.id,
            delivered=False,
            error=f"{type(exc).__name__}: {exc}",
            now=now,
            db_path=db_path,
        )
    return await asyncio.to_thread(
        reminders.record_delivery,
        reminder.id,
        delivered=True,
        via=via,
        now=now,
        db_path=db_path,
    )


async def process_due(
    bot,
    *,
    now: datetime | None = None,
    db_path=None,
    max_batch: int = MAX_REMINDERS_PER_TICK,
) -> int:
    """Claim and deliver due reminders one at a time up to ``max_batch``."""
    processed = 0
    while processed < max_batch:
        claimed = await asyncio.to_thread(
            reminders.claim_due, now=now, limit=1, db_path=db_path
        )
        if not claimed:
            break
        for reminder in claimed:
            await deliver_reminder(bot, reminder, now=now, db_path=db_path)
            processed += 1
    return processed


class ReminderCog(commands.Cog):
    def __init__(self, bot, db_path=None):
        self.bot = bot
        self.db_path = db_path
        self.check_reminders = tasks.loop(seconds=CHECK_INTERVAL_SECONDS)(
            self._check_reminders_tick
        )
        self.check_reminders.before_loop(self._before_check_reminders_tick)
        self.check_reminders.start()

    async def _before_check_reminders_tick(self):
        wait = getattr(self.bot, "wait_until_ready", None)
        if callable(wait):
            await wait()
        try:
            recovered = await asyncio.to_thread(
                reminders.recover_stale_running, db_path=self.db_path
            )
        except Exception as exc:
            logger.warning(
                "reminder.stale_recovery_failed error=%s", type(exc).__name__
            )
            return
        if recovered:
            logger.info("reminder.stale_running_recovered count=%s", recovered)

    async def _check_reminders_tick(self):
        try:
            await process_due(self.bot, db_path=self.db_path)
        except Exception:
            logger.exception("reminder.scheduler_tick_failed")

    async def cog_unload(self):
        self.check_reminders.cancel()
        logger.info("ReminderCog unloaded.")

    @commands.hybrid_command(
        name="remind",
        description="Set a reminder: remind 10m Take meds or remind daily 09:30 Standup.",
    )
    @app_commands.describe(args="schedule and message (e.g. 10m Take meds, daily 09:30 Standup)")
    async def remind(self, ctx, *, args: str = ""):
        """Set a reminder: `remind 10m Take meds` or `remind daily 09:30 Standup`."""
        prefix = _prefix(ctx)
        raw = (args or "").strip()
        if not raw:
            await ctx.send(
                f"Usage: `{prefix}remind <when> <message>`\n"
                f"Examples: `{prefix}remind 10m Take meds`, "
                f"`{prefix}remind daily 09:30 Standup`, "
                f"`{prefix}remind 09:30 daily Standup`."
            )
            return
        try:
            schedule_text, message = await asyncio.to_thread(
                reminders.split_schedule_and_message, raw
            )
        except ValueError as exc:
            await ctx.send(str(exc))
            return
        guild_id, user_id, channel_id = _scope_ids(ctx)
        if user_id is None:
            await ctx.send("Could not identify your Discord user for a reminder.")
            return
        try:
            reminder = await asyncio.to_thread(
                reminders.create_reminder,
                user_id,
                guild_id,
                channel_id,
                schedule_text,
                message,
            )
        except reminders.ReminderLimitError as exc:
            await ctx.send(str(exc))
            return
        except ValueError as exc:
            await ctx.send(str(exc))
            return
        except Exception as exc:
            logger.warning(
                "reminder.create_command_failed error=%s", type(exc).__name__
            )
            await ctx.send("Could not save that reminder right now.")
            return

        local_next = reminders.format_local_time(
            reminder.run_at_datetime, reminder.timezone
        )
        preview = reminders.bounded_text(reminder.message, 120)
        if reminder.kind == "daily":
            reply = (
                f"Daily reminder #{reminder.id} set for "
                f"{reminder.hour:02d}:{reminder.minute:02d} "
                f"({reminder.timezone}). Next: {local_next} — {preview}"
            )
        else:
            reply = f"Reminder #{reminder.id} set for {local_next} — {preview}"
        for chunk in split_message(reply):
            await ctx.send(chunk)

    @commands.hybrid_command(
        name="reminders",
        aliases=["remindlist"],
        description="List active reminders (moderators see the server list).",
    )
    async def reminders(self, ctx):
        """List active reminders. Moderators with Manage Messages see the server list."""
        guild = getattr(ctx, "guild", None)
        guild_id = getattr(guild, "id", None) if guild is not None else None
        author = getattr(ctx, "author", None)
        user_id = getattr(author, "id", None) if author is not None else None
        if user_id is None:
            await ctx.send("Could not identify your Discord user.")
            return
        manage = _can_manage(ctx)
        try:
            rows = await asyncio.to_thread(
                reminders.list_reminders,
                None if manage else user_id,
                guild_id=guild_id,
            )
        except Exception as exc:
            logger.warning(
                "reminder.list_command_failed error=%s", type(exc).__name__
            )
            await ctx.send("Could not load reminders right now.")
            return
        if not rows:
            await ctx.send("No active reminders.")
            return
        lines = ["**Reminders**" if manage else "**Your reminders**"]
        for reminder in rows:
            local_next = reminders.format_local_time(
                reminder.run_at_datetime, reminder.timezone
            )
            delivery = reminder.delivery_status or "pending"
            preview = reminders.bounded_text(reminder.message, 60)
            owner = f" | owner: <@{reminder.user_id}>" if manage else ""
            lines.append(
                f"#{reminder.id} | {reminder.schedule_label} | next {local_next} "
                f"| delivery: {delivery}{owner} | {preview}"
            )
        for chunk in split_message("\n".join(lines)):
            await ctx.send(chunk)

    @commands.hybrid_command(
        name="unremind",
        aliases=["remindcancel"],
        description="Cancel one of your reminders (or any server reminder as a moderator).",
    )
    @app_commands.describe(reminder_id="reminder ID from reminders")
    async def unremind(self, ctx, reminder_id: str = ""):
        """Cancel one of your reminders (or any server reminder as a moderator)."""
        raw = str(reminder_id or "").strip().lstrip("#")
        try:
            parsed_id = int(raw)
            if parsed_id <= 0:
                raise ValueError
        except (TypeError, ValueError):
            prefix = _prefix(ctx)
            await ctx.send(f"Usage: `{prefix}unremind <id>`")
            return
        guild = getattr(ctx, "guild", None)
        guild_id = getattr(guild, "id", None) if guild is not None else None
        author = getattr(ctx, "author", None)
        user_id = getattr(author, "id", None) if author is not None else None
        if user_id is None:
            await ctx.send("Could not identify your Discord user.")
            return
        try:
            reminder = await asyncio.to_thread(
                reminders.cancel_reminder,
                parsed_id,
                user_id=user_id,
                guild_id=guild_id,
                is_moderator=_can_manage(ctx),
            )
        except reminders.ReminderNotFound:
            await ctx.send(f"No reminder with ID {parsed_id} in this server.")
            return
        except reminders.ReminderPermissionError:
            await ctx.send("You can only cancel your own reminders.")
            return
        except reminders.ReminderNotActive as exc:
            await ctx.send(str(exc))
            return
        except Exception as exc:
            logger.warning(
                "reminder.cancel_command_failed error=%s", type(exc).__name__
            )
            await ctx.send("Could not cancel that reminder right now.")
            return
        preview = reminders.bounded_text(reminder.message, 80)
        await ctx.send(f"Reminder #{parsed_id} cancelled — {preview}")

    @remind.autocomplete("args")
    async def remind_args_autocomplete(self, interaction, current):
        await respond_autocomplete(
            interaction,
            filter_choices(
                [(hint, hint) for hint in REMINDER_SCHEDULE_HINTS], current
            ),
        )

    @unremind.autocomplete("reminder_id")
    async def unremind_id_autocomplete(self, interaction, current):
        user_id = interaction_user_id(interaction)
        guild_id = interaction_guild_id(interaction)
        if not user_id:
            await respond_autocomplete(interaction, [])
            return
        try:
            rows = await asyncio.to_thread(
                reminders.list_reminders,
                user_id,
                guild_id=guild_id,
                db_path=self.db_path,
            )
        except Exception:
            rows = []
        choices = [
            (
                f"#{row.id} — {reminders.bounded_text(row.message, 50)}",
                str(row.id),
            )
            for row in rows[:100]
        ]
        await respond_autocomplete(interaction, filter_choices(choices, current))


async def setup(bot):
    await bot.add_cog(ReminderCog(bot))
    logger.info("ReminderCog loaded.")
