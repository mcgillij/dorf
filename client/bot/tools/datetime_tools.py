"""Simple time/date tools. Doubles as the smallest example of the tool pattern:
a typed function with a docstring, registered in bot/tools/registry.py."""

from datetime import datetime


def get_current_datetime() -> str:
    """Get the current date, day of the week, time, and timezone on the server dorf runs on. Use this whenever the user asks what day, month, or time it is."""
    now = datetime.now().astimezone()
    return (
        f"Today is {now:%A, %B %d, %Y}. "
        f"The time is {now:%H:%M} ({now:%Z}, UTC{now:%z}). "
        f"The current month is {now:%B}."
    )
