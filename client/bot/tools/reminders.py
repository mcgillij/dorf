"""Public model tools for creating, listing, and cancelling reminders.

These callables run synchronously on the model tool executor thread and read
the active Discord identity from :func:`bot.tools.context.get_tool_context`.
They refuse requests without a Discord user/guild/channel identity, so pet or
phone sources can never create unowned reminders. Output is plain, bounded,
and stripped of control/markdown characters before it reaches the model.
"""

from __future__ import annotations

from bot import reminders as reminder_store
from bot.tools.context import get_tool_context

_IDENTITY_MESSAGE = (
    "Reminders need a Discord user, server, and channel identity. "
    "Ask me from a Discord server message to manage reminders."
)

_MAX_OUTPUT_CHARS = 1500
_LIST_PREVIEW_CHARS = 70


def _clean(text, max_len: int = _LIST_PREVIEW_CHARS) -> str:
    cleaned = reminder_store.bounded_text(text, max_len)
    # Keep model output from injecting mention/markdown control.
    cleaned = cleaned.replace("`", "'").replace("**", "*").replace("@everyone", "everyone")
    cleaned = cleaned.replace("@here", "here")
    return cleaned


def _identity():
    context = get_tool_context()
    user_id = context.user_id
    guild_id = context.guild_id
    channel_id = context.channel_id
    if not user_id or not guild_id or not channel_id:
        return None
    return context


def _bounded_output(text: str) -> str:
    if len(text) <= _MAX_OUTPUT_CHARS:
        return text
    return text[: _MAX_OUTPUT_CHARS - 1] + "…"


def create_reminder(when: str, message: str) -> str:
    """Create a reminder for the current Discord user.

    `when` is a relative duration such as '10m' or '1h30m', or a daily time
    such as 'daily 09:30' or '09:30 daily'. `message` is the reminder text.
    """
    context = _identity()
    if context is None:
        return _IDENTITY_MESSAGE
    try:
        reminder = reminder_store.create_reminder(
            context.user_id,
            context.guild_id,
            context.channel_id,
            when,
            message,
            timezone_name=context.timezone,
        )
    except ValueError as exc:
        return _clean(str(exc), 300)
    except Exception as exc:
        return f"Could not save the reminder right now ({type(exc).__name__})."
    local_next = reminder_store.format_local_time(
        reminder.run_at_datetime, reminder.timezone
    )
    preview = _clean(reminder.message, 120)
    if reminder.kind == "daily":
        return (
            f"Reminder #{reminder.id} set as daily "
            f"{reminder.hour:02d}:{reminder.minute:02d} "
            f"({reminder.timezone}), next {local_next}: {preview}"
        )
    return f"Reminder #{reminder.id} set for {local_next}: {preview}"


def list_reminders() -> str:
    """List the current Discord user's active reminders with IDs and next times."""
    context = _identity()
    if context is None:
        return _IDENTITY_MESSAGE
    try:
        rows = reminder_store.list_reminders(
            context.user_id, guild_id=context.guild_id, limit=20
        )
    except Exception as exc:
        return f"Could not load reminders right now ({type(exc).__name__})."
    if not rows:
        return "You have no active reminders."
    lines = []
    for reminder in rows:
        local_next = reminder_store.format_local_time(
            reminder.run_at_datetime, reminder.timezone
        )
        delivery = reminder.delivery_status or "pending"
        lines.append(
            f"#{reminder.id} | {reminder.schedule_label} | next {local_next} "
            f"| delivery: {delivery} | {_clean(reminder.message)}"
        )
    return _bounded_output("\n".join(lines))


def cancel_reminder(reminder_id: int) -> str:
    """Cancel one of the current Discord user's reminders by its numeric ID."""
    context = _identity()
    if context is None:
        return _IDENTITY_MESSAGE
    try:
        parsed_id = int(reminder_id)
        if parsed_id <= 0:
            raise ValueError
    except (TypeError, ValueError):
        return "Reminder ID must be a positive number."
    try:
        reminder = reminder_store.cancel_reminder(
            parsed_id,
            user_id=context.user_id,
            guild_id=context.guild_id,
            is_moderator=False,
        )
    except reminder_store.ReminderNotFound:
        return f"No reminder with ID {parsed_id} in this server."
    except reminder_store.ReminderPermissionError:
        return "You can only cancel your own reminders."
    except reminder_store.ReminderNotActive as exc:
        return _clean(str(exc), 200)
    except Exception as exc:
        return f"Could not cancel that reminder right now ({type(exc).__name__})."
    preview = _clean(reminder.message, 80)
    return f"Reminder #{parsed_id} cancelled: {preview}"
