"""Pure conversation-memory scopes and opt-in mode settings.

This module contains no Discord imports so workers, the API, and tests can
resolve conversation ids and modes consistently.
"""

import hashlib
import re
from dataclasses import dataclass

from bot import constants, history

TEXT_MODES = ("none", "user", "channel")
VOICE_MODES = ("none", "user", "room")
PET_MODES = ("none", "pet")
SESSION_ID_PATTERN = r"^[A-Za-z0-9_-]{1,128}$"
_SESSION_ID_RE = re.compile(SESSION_ID_PATTERN)
_PET_PERSONA = "pet"
_PET_SOURCES = ("godot", "android")


@dataclass(frozen=True)
class MemoryScope:
    conversation_id: str
    mode: str
    persona: str
    source: str
    guild_id: int | None = None
    channel_id: int | None = None
    user_id: int | None = None


def is_valid_session_id(value) -> bool:
    return isinstance(value, str) and bool(_SESSION_ID_RE.fullmatch(value))


def _persona(persona) -> str:
    return str(persona or "").strip().lower()


def _queue_name(persona: str) -> str:
    if persona == "derf":
        return getattr(constants, "DERF_RESPONSE_KEY_PREFIX", "response_queue")
    if persona == "nic":
        return getattr(constants, "NIC_RESPONSE_KEY_PREFIX", "response_nic_queue")
    return f"{persona}_response_queue"


def _hash_scope(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _id_or_none(value) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _id_or_zero(value) -> int:
    result = _id_or_none(value)
    return 0 if result is None else result


def _normalize_mode(mode, *, aliases, allowed, kind) -> str:
    if not isinstance(mode, str):
        raise ValueError(f"unknown {kind} memory mode: {mode!r}")
    normalized = mode.strip().lower()
    normalized = aliases.get(normalized, normalized)
    if normalized not in allowed:
        raise ValueError(f"unknown {kind} memory mode: {mode!r}")
    return normalized


def get_text_mode(persona, guild_id, channel_id, *, db_path=None) -> str:
    stored = history.get_memory_mode(
        _id_or_zero(guild_id),
        _id_or_zero(channel_id),
        _persona(persona),
        scope="text",
        db_path=db_path,
    )
    return stored if stored in TEXT_MODES else "none"


def set_text_mode(
    persona,
    guild_id,
    channel_id,
    mode,
    *,
    updated_by=None,
    db_path=None,
) -> str:
    normalized = _normalize_mode(
        mode,
        aliases={"off": "none"},
        allowed=TEXT_MODES,
        kind="text",
    )
    channel = _id_or_none(channel_id)
    if channel is None or channel <= 0:
        raise ValueError("text memory requires a positive channel id")
    history.set_memory_mode(
        _id_or_zero(guild_id),
        channel,
        _persona(persona),
        normalized,
        scope="text",
        updated_by=updated_by,
        db_path=db_path,
    )
    return normalized


def get_voice_mode(persona, guild_id, room_channel_id, *, db_path=None) -> str:
    stored = history.get_memory_mode(
        _id_or_zero(guild_id),
        _id_or_zero(room_channel_id),
        _persona(persona),
        scope="voice",
        db_path=db_path,
    )
    return stored if stored in VOICE_MODES else "none"


def set_voice_mode(
    persona,
    guild_id,
    room_channel_id,
    mode,
    *,
    updated_by=None,
    db_path=None,
) -> str:
    normalized = _normalize_mode(
        mode,
        aliases={"off": "none"},
        allowed=VOICE_MODES,
        kind="voice",
    )
    guild = _id_or_none(guild_id)
    channel = _id_or_none(room_channel_id)
    if guild is None or guild <= 0 or channel is None or channel <= 0:
        raise ValueError("voice memory requires positive guild and channel ids")
    history.set_memory_mode(
        guild,
        channel,
        _persona(persona),
        normalized,
        scope="voice",
        updated_by=updated_by,
        db_path=db_path,
    )
    return normalized


def get_pet_mode(persona=None, *, db_path=None) -> str:
    """Pet memory is shared by the single pet API connection."""
    stored = history.get_memory_mode(
        0,
        0,
        _PET_PERSONA,
        scope="pet",
        db_path=db_path,
    )
    return stored if stored in PET_MODES else "none"


def set_pet_mode(
    persona,
    mode,
    *,
    updated_by=None,
    db_path=None,
) -> str:
    normalized = _normalize_mode(
        mode,
        aliases={"off": "none", "on": "pet"},
        allowed=PET_MODES,
        kind="pet",
    )
    history.set_memory_mode(
        0,
        0,
        _PET_PERSONA,
        normalized,
        scope="pet",
        updated_by=updated_by,
        db_path=db_path,
    )
    return normalized


def text_conversation_id(
    persona, mode, guild_id, channel_id, user_id=None
) -> str | None:
    if mode not in ("user", "channel"):
        return None
    channel = _id_or_none(channel_id)
    if channel is None or channel <= 0:
        return None
    guild = _id_or_zero(guild_id)
    queue_name = _queue_name(_persona(persona))
    if mode == "channel":
        return _hash_scope(f"{queue_name}:{guild}:{channel}")
    user = _id_or_none(user_id)
    if user is None:
        return None
    return _hash_scope(f"{queue_name}:{guild}:{channel}:{user}")


def voice_conversation_id(
    persona, mode, guild_id, room_channel_id, user_id=None
) -> str | None:
    if mode not in ("user", "room"):
        return None
    guild = _id_or_none(guild_id)
    channel = _id_or_none(room_channel_id)
    if guild is None or guild <= 0 or channel is None or channel <= 0:
        return None
    p = _persona(persona)
    if mode == "room":
        return _hash_scope(f"voice:{p}:room:{guild}:{channel}")
    user = _id_or_none(user_id)
    if user is None:
        return None
    return _hash_scope(f"voice:{p}:user:{guild}:{channel}:{user}")


def pet_conversation_id(persona, source, session_id) -> str | None:
    p = _persona(persona)
    source_name = source.strip().lower() if isinstance(source, str) else ""
    if source_name not in _PET_SOURCES:
        return None
    if not is_valid_session_id(session_id):
        return None
    return _hash_scope(f"pet:{p}:{source_name}:{session_id}")


def resolve_text_scope(
    persona,
    guild_id,
    channel_id,
    user_id,
    *,
    mode=None,
    db_path=None,
) -> MemoryScope | None:
    channel = _id_or_none(channel_id)
    if channel is None or channel <= 0:
        return None
    guild = _id_or_zero(guild_id)
    p = _persona(persona)
    if mode is None:
        mode = get_text_mode(p, guild, channel, db_path=db_path)
    elif mode == "off":
        mode = "none"
    if mode not in TEXT_MODES or mode == "none":
        return None
    user = _id_or_none(user_id)
    conversation_id = text_conversation_id(p, mode, guild, channel, user)
    if conversation_id is None:
        return None
    return MemoryScope(
        conversation_id=conversation_id,
        mode=mode,
        persona=p,
        source="text",
        guild_id=guild,
        channel_id=channel,
        user_id=user if mode == "user" else None,
    )


def resolve_voice_scope(
    persona,
    guild_id,
    room_channel_id,
    user_id,
    *,
    mode=None,
    db_path=None,
) -> MemoryScope | None:
    guild = _id_or_none(guild_id)
    channel = _id_or_none(room_channel_id)
    if guild is None or guild <= 0 or channel is None or channel <= 0:
        return None
    p = _persona(persona)
    if mode is None:
        mode = get_voice_mode(p, guild, channel, db_path=db_path)
    elif mode == "off":
        mode = "none"
    if mode not in VOICE_MODES or mode == "none":
        return None
    user = _id_or_none(user_id)
    conversation_id = voice_conversation_id(p, mode, guild, channel, user)
    if conversation_id is None:
        return None
    return MemoryScope(
        conversation_id=conversation_id,
        mode=mode,
        persona=p,
        source="voice",
        guild_id=guild,
        channel_id=channel,
        user_id=user if mode == "user" else None,
    )


def resolve_pet_scope(
    persona,
    source,
    session_id,
    *,
    db_path=None,
) -> MemoryScope | None:
    p = _persona(persona)
    source_name = source.strip().lower() if isinstance(source, str) else ""
    if source_name not in _PET_SOURCES:
        return None
    conversation_id = pet_conversation_id(p, source_name, session_id)
    if conversation_id is None:
        return None
    if get_pet_mode(p, db_path=db_path) != "pet":
        return None
    return MemoryScope(
        conversation_id=conversation_id,
        mode="pet",
        persona=p,
        source=source_name,
        guild_id=None,
        channel_id=None,
        user_id=None,
    )


def clear_text_scope(
    persona,
    guild_id,
    channel_id,
    user_id,
    *,
    mode=None,
    db_path=None,
) -> int:
    scope = resolve_text_scope(
        persona,
        guild_id,
        channel_id,
        user_id,
        mode=mode,
        db_path=db_path,
    )
    if scope is None:
        return 0
    return history.clear_conversation(scope.conversation_id, db_path=db_path)


def clear_voice_scope(
    persona,
    guild_id,
    room_channel_id,
    user_id,
    *,
    mode=None,
    db_path=None,
) -> int:
    scope = resolve_voice_scope(
        persona,
        guild_id,
        room_channel_id,
        user_id,
        mode=mode,
        db_path=db_path,
    )
    if scope is None:
        return 0
    return history.clear_conversation(scope.conversation_id, db_path=db_path)


def clear_pet_scope(*, db_path=None) -> int:
    return history.clear_pet_history(db_path=db_path)
