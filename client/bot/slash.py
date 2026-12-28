"""Shared helpers for hybrid/slash commands, choices and autocomplete.

The helpers here are deliberately small and network-free so they can be used
both by live bots and by unit tests. Command modules keep their prefix
behaviour; hybrid commands only add an application-command entry point.
"""

from __future__ import annotations

import logging
import os
import shlex
from zoneinfo import available_timezones

import discord

logger = logging.getLogger(__name__)

#: Optional guild ID used for guild-scoped command sync during development.
#: When empty/0 sync is global; tests never call tree.sync unless mocked.
SLASH_SYNC_GUILD_ENV_VAR = "SLASH_SYNC_GUILD_ID"

MAX_CHOICE_NAME = 100
MAX_CHOICE_VALUE = 100
MAX_AUTOCOMPLETE_CHOICES = 25

DICE_NOTATIONS = (
    "d4",
    "d6",
    "d8",
    "d10",
    "d12",
    "d20",
    "d100",
    "2d6",
    "2d6+3",
    "3d6",
    "4d6",
    "1d20+5",
    "1d20-2",
)

TIME_RANGE_CHOICES = (
    "days=1",
    "days=7",
    "days=14",
    "days=30",
    "days=90",
    "from=YYYY-MM-DD",
    "to=YYYY-MM-DD",
)

VOICE_SUBCOMMANDS = (
    "status",
    "join",
    "leave",
    "skip",
    "pause",
    "resume",
    "mute on",
    "mute off",
    "mute toggle",
    "relay on",
    "relay off",
    "relay toggle",
    "config",
    "config show",
    "config get ",
    "config set ",
    "config reset ",
    "metrics",
    "optout",
    "optout on",
    "optout off",
    "optout status",
    "transcripts",
    "transcripts 1",
    "transcripts 2",
)

NOTES_SUBCOMMANDS = (
    "add ",
    "list",
    "list 1",
    "show ",
    "search ",
    "delete ",
)

LISTS_SUBCOMMANDS = (
    "create ",
    "list",
    "show ",
    "add ",
    "done ",
    "undo ",
    "remove ",
    "delete ",
)

REMINDER_SCHEDULE_HINTS = (
    "10m ",
    "30m ",
    "1h ",
    "2h ",
    "1d ",
    "daily 09:00 ",
    "daily 18:30 ",
)

MODERATION_DURATIONS = (
    "10m",
    "30m",
    "1h",
    "6h",
    "1d",
    "3d",
    "7d",
    "14d",
    "28d",
)

WAR_DURATIONS = (
    "1d",
    "2d",
    "12h",
    "24h",
    "1h30m",
    "7d",
)

POLL_DURATIONS = (
    "30s",
    "1m",
    "5m",
    "15m",
    "30m",
    "1h",
    "6h",
    "12h",
    "24h",
)

EMOJI_DAY_CHOICES = (1, 7, 14, 30, 90, 180, 365)
EMOJI_TOP_CHOICES = (5, 10, 15, 25)


def sync_guild_id() -> int | None:
    """Return the optional guild ID for development command sync."""
    raw = (os.getenv(SLASH_SYNC_GUILD_ENV_VAR) or "").strip()
    if not raw:
        return None
    try:
        guild_id = int(raw)
    except ValueError:
        logger.warning("slash.sync_invalid_guild_id value=%r ignored", raw[:32])
        return None
    return guild_id if guild_id > 0 else None


def _clip_choice_text(value, limit: int) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    if limit <= 1:
        return text[:limit]
    return text[: limit - 1] + "…"


def filter_choices(choices, current: str = "", *, limit: int = MAX_AUTOCOMPLETE_CHOICES):
    """Filter/bound (name, value) or plain string choices for autocomplete.

    Discord accepts at most 25 choices; names/values are clipped to 100 chars.
    """
    query = str(current or "").strip().casefold()
    normalized = []
    for item in choices or ():
        if isinstance(item, tuple):
            name, value = item
        else:
            name = value = item
        name_text = _clip_choice_text(name, MAX_CHOICE_NAME)
        value_text = _clip_choice_text(value, MAX_CHOICE_VALUE)
        if not name_text or not value_text:
            continue
        normalized.append((name_text, value_text))
    if query:
        prefix = [item for item in normalized if item[0].casefold().startswith(query)]
        contains = [
            item
            for item in normalized
            if query in item[0].casefold() and item not in prefix
        ]
        normalized = prefix + contains
    return [
        discord.app_commands.Choice(name=name, value=value)
        for name, value in normalized[: max(1, int(limit))]
    ]


def filter_int_choices(choices, current: str = "", *, limit: int = MAX_AUTOCOMPLETE_CHOICES):
    """Like :func:`filter_choices` but keeps integer values for int options."""
    query = str(current or "").strip().casefold()
    normalized = []
    for item in choices or ():
        if isinstance(item, tuple):
            name, value = item
        else:
            name = value = item
        try:
            int_value = int(value)
        except (TypeError, ValueError):
            continue
        name_text = _clip_choice_text(name, MAX_CHOICE_NAME)
        if not name_text:
            continue
        normalized.append((name_text, int_value))
    if query:
        prefix = [item for item in normalized if item[0].casefold().startswith(query)]
        contains = [
            item
            for item in normalized
            if query in item[0].casefold() and item not in prefix
        ]
        normalized = prefix + contains
    return [
        discord.app_commands.Choice(name=name, value=value)
        for name, value in normalized[: max(1, int(limit))]
    ]


async def respond_autocomplete(interaction, choices) -> None:
    """Send an autocomplete response while tolerating stale interactions."""
    try:
        await interaction.response.autocomplete(choices=choices)
    except Exception:
        # Autocomplete failures are not user-visible and must not crash a cog.
        logger.debug("slash.autocomplete_response_failed", exc_info=True)


def language_entries() -> list[tuple[str, str]]:
    from bot import language

    entries = [("auto (detect input)", "auto")]
    for entry in getattr(language, "LANGUAGE_CATALOG", ()):
        code = entry.get("code")
        if not code:
            continue
        label = entry.get("label") or entry.get("name") or code
        entries.append((f"{code} — {label}", code))
    return entries


def timezone_entries() -> list[tuple[str, str]]:
    try:
        zones = sorted(available_timezones())
    except Exception:
        zones = []
    priority = ("UTC", "Europe/London", "America/New_York", "Asia/Kolkata")
    ordered = [zone for zone in priority if zone in zones] + [
        zone for zone in zones if zone not in priority
    ]
    return [(zone, zone) for zone in ordered]


def prefix_rest(ctx) -> str | None:
    """Return raw trailing command text for prefix invocations, if recoverable."""
    if getattr(ctx, "interaction", None) is not None:
        return None
    message = getattr(ctx, "message", None)
    content = getattr(message, "content", None)
    prefix = getattr(ctx, "prefix", None)
    if not isinstance(content, str) or not prefix:
        return None
    if not content.startswith(prefix):
        return None
    after = content[len(prefix) :].strip()
    parts = after.split(None, 1)
    if len(parts) < 2:
        return ""
    return parts[1].strip()


def prefix_tokens(ctx, fallback=()) -> list[str]:
    """Recover prefix arguments as tokens; fall back to parsed values in tests."""
    rest = prefix_rest(ctx)
    if rest is not None:
        if not rest:
            return []
        try:
            return shlex.split(rest)
        except ValueError:
            return rest.split()
    return [str(token) for token in fallback if token is not None and str(token).strip()]


async def maybe_defer(ctx, *, ephemeral: bool = False) -> bool:
    """Acknowledge a slash interaction before slow work; no-op for prefix/tests."""
    interaction = getattr(ctx, "interaction", None)
    if interaction is None:
        return False
    response = getattr(interaction, "response", None)
    if response is None:
        return False
    is_done = getattr(response, "is_done", None)
    if callable(is_done):
        try:
            if is_done():
                return False
        except Exception:
            pass
    defer = getattr(response, "defer", None)
    if not callable(defer):
        defer = getattr(ctx, "defer", None)
    if not callable(defer):
        return False
    try:
        await defer(ephemeral=ephemeral)
        return True
    except Exception:
        logger.debug("slash.defer_failed", exc_info=True)
        return False


def interaction_guild_id(interaction) -> int | None:
    raw = getattr(interaction, "guild_id", None)
    if raw is None:
        guild = getattr(interaction, "guild", None)
        raw = getattr(guild, "id", None)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def interaction_channel_id(interaction) -> int | None:
    raw = getattr(interaction, "channel_id", None)
    if raw is None:
        channel = getattr(interaction, "channel", None)
        raw = getattr(channel, "id", None)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def interaction_user_id(interaction) -> int | None:
    user = getattr(interaction, "user", None)
    raw = getattr(user, "id", None)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None
