"""Simple time/date tools. Doubles as the smallest example of the tool pattern:
a typed function with a docstring, registered in bot/tools/registry.py."""

from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from bot.tools.context import get_tool_context


def get_current_datetime() -> str:
    """Get the current date, day of the week, time, and timezone. Uses the user's configured timezone when known, otherwise the server's local time. Use this whenever the user asks what day, month, or time it is."""
    context = get_tool_context()
    label = None
    now = None
    if context.timezone:
        try:
            now = datetime.now(ZoneInfo(context.timezone))
            label = context.timezone
        except (ZoneInfoNotFoundError, ValueError, OSError):
            now = None
    if now is None:
        now = datetime.now().astimezone()
        label = now.tzname() or "server local time"
    zone_abbr = now.tzname() or label
    return (
        f"Today is {now:%A, %B %d, %Y}. "
        f"The time is {now:%H:%M} ({zone_abbr}, UTC{now:%z}); "
        f"timezone: {label}. "
        f"The current month is {now:%B}."
    )
