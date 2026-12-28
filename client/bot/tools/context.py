"""Request-scoped context available to tools: identity, timezone, units, place.

Tools are synchronous callables invoked through LM Studio's act() loop. The
caller sets an immutable :class:`ToolContext` with :func:`use_tool_context`;
tools read it with :func:`get_tool_context`, which returns a safe default when
no request context is active (for example in direct unit tests).
"""

from __future__ import annotations

import contextvars
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from bot import constants
from bot.preferences import (
    UNITS_METRIC,
    validate_country,
    validate_location,
    validate_timezone,
    validate_units,
)


@dataclass(frozen=True)
class ToolContext:
    """Immutable per-request identity and preference snapshot."""

    user_id: int | None = None
    guild_id: int | None = None
    channel_id: int | None = None
    persona: str | None = None
    source: str | None = None
    timezone: str | None = None
    units: str = UNITS_METRIC
    location: str | None = None
    country: str | None = None
    author_name: str | None = None
    request_id: str | None = None
    attachments: tuple[dict[str, Any], ...] = ()

    def weather_location(self) -> str:
        """Human-readable location string for weather lookups, or empty."""
        parts = [part for part in (self.location, self.country) if part]
        return ", ".join(parts)


_DEFAULT_CONTEXT = ToolContext()
_TOOL_CONTEXT: contextvars.ContextVar[ToolContext | None] = contextvars.ContextVar(
    "dorf_tool_context", default=None
)


class ToolContextToken:
    """Reset handle from :func:`set_tool_context`.

    It can be passed to :func:`reset_tool_context` or used directly as a
    context manager (``with set_tool_context(ctx): ...``).
    """

    __slots__ = ("_token", "_reset")

    def __init__(self, token):
        self._token = token
        self._reset = False

    def reset(self) -> None:
        if not self._reset:
            _TOOL_CONTEXT.reset(self._token)
            self._reset = True

    def __enter__(self) -> ToolContext:
        return get_tool_context()

    def __exit__(self, _exc_type, _exc, _tb) -> bool:
        self.reset()
        return False


def get_tool_context() -> ToolContext:
    """Return the active request context, or a safe default."""
    context = _TOOL_CONTEXT.get()
    return context if context is not None else _DEFAULT_CONTEXT


def set_tool_context(context: ToolContext | None):
    """Set the active context and return a reset token / context manager."""
    if context is not None and not isinstance(context, ToolContext):
        raise TypeError("context must be a ToolContext or None")
    return ToolContextToken(_TOOL_CONTEXT.set(context))


def reset_tool_context(token) -> None:
    """Restore the context that was active before :func:`set_tool_context`."""
    if isinstance(token, ToolContextToken):
        token.reset()
    else:
        _TOOL_CONTEXT.reset(token)


@contextmanager
def use_tool_context(context: ToolContext | None):
    """Temporarily activate a ToolContext for the current async/thread context."""
    token = set_tool_context(context)
    try:
        yield context
    finally:
        reset_tool_context(token)


def _safe_int(value, *, max_digits: int = 32) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text.isdigit() or len(text) > max_digits:
        return None
    parsed = int(text)
    return parsed if parsed > 0 else None


def _safe_str(value, *, max_len: int) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    if not isinstance(value, str):
        if isinstance(value, (dict, list, tuple, set, bytes)):
            return None
        value = str(value)
    text = value.strip()
    if not text:
        return None
    return text[:max_len]


def _preference_value(preferences, name: str, default: Any = None):
    if preferences is None:
        return default
    if isinstance(preferences, Mapping):
        return preferences.get(name, default)
    return getattr(preferences, name, default)


def _context_from_preferences(preferences) -> dict[str, Any]:
    timezone_name = _preference_value(preferences, "timezone")
    try:
        timezone_name = validate_timezone(timezone_name)
    except ValueError:
        timezone_name = None
    units = _preference_value(preferences, "units", UNITS_METRIC)
    try:
        units = validate_units(units)
    except ValueError:
        units = UNITS_METRIC
    location = _preference_value(preferences, "location")
    try:
        location = validate_location(location)
    except ValueError:
        location = None
    country = _preference_value(preferences, "country")
    try:
        country = validate_country(country)
    except ValueError:
        country = None
    return {
        "timezone": timezone_name,
        "units": units,
        "location": location,
        "country": country,
    }


def _safe_attachments(value) -> tuple[dict[str, Any], ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    result: list[dict[str, Any]] = []
    max_count = int(constants.MEDIA_MAX_REQUEST_ATTACHMENTS)
    for item in value:
        if len(result) >= max_count:
            break
        if not isinstance(item, Mapping):
            continue
        media_id = _safe_str(
            item.get("media_id") or item.get("attachment_id"), max_len=128
        )
        kind = _safe_str(item.get("kind"), max_len=16)
        mime = _safe_str(item.get("mime"), max_len=64)
        if (
            media_id is None
            or kind != "image"
            or mime not in constants.MEDIA_MIME_TYPES
        ):
            continue
        byte_count = _safe_int(item.get("bytes"))
        width = _safe_int(item.get("width"))
        height = _safe_int(item.get("height"))
        if (
            byte_count is None
            or byte_count > constants.MEDIA_MAX_BYTES
            or width is None
            or height is None
            or width > constants.MEDIA_MAX_DIMENSION
            or height > constants.MEDIA_MAX_DIMENSION
        ):
            continue
        descriptor: dict[str, Any] = {
            "attachment_id": media_id,
            "media_id": media_id,
            "kind": "image",
            "mime": mime,
            "bytes": byte_count,
            "width": width,
            "height": height,
        }
        name = _safe_str(item.get("name"), max_len=128)
        if name:
            descriptor["name"] = name
        result.append(descriptor)
    return tuple(result)


def build_tool_context(task, persona, preferences) -> ToolContext:
    """Build a ToolContext from a queued worker task payload + preferences."""
    data = task if isinstance(task, Mapping) else {}
    pref_fields = _context_from_preferences(preferences)
    user_id = _safe_int(data.get("discord_author_id"))
    source = _safe_str(data.get("source"), max_len=32)
    if source is None and user_id is not None:
        source = "discord"
    return ToolContext(
        user_id=user_id,
        guild_id=_safe_int(data.get("discord_guild_id")),
        channel_id=_safe_int(data.get("discord_channel_id")),
        persona=_safe_str(persona, max_len=32)
        or _safe_str(data.get("persona"), max_len=32),
        source=source,
        timezone=pref_fields["timezone"],
        units=pref_fields["units"],
        location=pref_fields["location"],
        country=pref_fields["country"],
        author_name=_safe_str(data.get("discord_author_name"), max_len=100),
        request_id=_safe_str(data.get("unique_id"), max_len=128),
        attachments=_safe_attachments(data.get("attachments")),
    )


def from_discord_ctx(ctx, persona, preferences=None) -> ToolContext:
    """Build a ToolContext from a Discord command invocation context."""
    author = getattr(ctx, "author", None) if ctx is not None else None
    guild = getattr(ctx, "guild", None) if ctx is not None else None
    channel = getattr(ctx, "channel", None) if ctx is not None else None
    author_name = None
    if author is not None:
        author_name = _safe_str(
            getattr(author, "display_name", None), max_len=100
        ) or _safe_str(getattr(author, "name", None), max_len=100)
    pref_fields = _context_from_preferences(preferences)
    return ToolContext(
        user_id=_safe_int(getattr(author, "id", None)) if author is not None else None,
        guild_id=_safe_int(getattr(guild, "id", None)) if guild is not None else None,
        channel_id=(
            _safe_int(getattr(channel, "id", None)) if channel is not None else None
        ),
        persona=_safe_str(persona, max_len=32)
        or _safe_str(getattr(getattr(ctx, "bot", None), "persona", None), max_len=32),
        source="discord",
        timezone=pref_fields["timezone"],
        units=pref_fields["units"],
        location=pref_fields["location"],
        country=pref_fields["country"],
        author_name=author_name,
        request_id=None,
    )
