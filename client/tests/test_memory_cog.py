"""Tests for Discord memory commands and permission handling."""

import asyncio
import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot import config, history, memory, memory_cog


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@pytest.fixture(autouse=True)
def isolated_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CHAT_HISTORY_DB", str(tmp_path / "chat.db"))
    monkeypatch.setattr(config, "CHAT_HISTORY_MAX_MESSAGES", 40)
    monkeypatch.setattr(config, "CHAT_HISTORY_MAX_AGE_DAYS", 14.0)
    monkeypatch.setattr(config, "CHAT_HISTORY_MAX_CHARS", 8000)
    monkeypatch.setattr(config, "CHAT_HISTORY_SESSION_TTL_HOURS", 24.0)
    monkeypatch.setattr(config, "GUILD_ID", "100")
    monkeypatch.setattr(config, "VOICE_CHANNEL_ID", "200")


def make_context(
    *,
    guild_id=10,
    channel_id=20,
    author_id=30,
    prefix="!",
    can_manage=False,
    use_channel_permissions=True,
    fallback_manage=None,
    guild_present=True,
):
    if use_channel_permissions:
        perms = SimpleNamespace(manage_messages=can_manage)
        channel = SimpleNamespace(
            id=channel_id, permissions_for=lambda _member, _p=perms: _p
        )
    else:
        channel = SimpleNamespace(id=channel_id)
    if fallback_manage is None:
        fallback_manage = can_manage
    author = SimpleNamespace(
        id=author_id,
        guild_permissions=SimpleNamespace(manage_messages=fallback_manage),
    )
    ctx = SimpleNamespace(
        guild=SimpleNamespace(id=guild_id) if guild_present else None,
        channel=channel,
        author=author,
        prefix=prefix,
        send=AsyncMock(),
    )
    return ctx


def make_bot(*, persona="derf", room_guild=100, room_channel=200, room=True):
    if room:
        voice_session = SimpleNamespace(
            room=SimpleNamespace(guild_id=room_guild, channel_id=room_channel)
        )
    else:
        voice_session = None
    return SimpleNamespace(persona=persona, voice_session=voice_session)


def sent_text(ctx):
    return "\n".join(call.args[0] for call in ctx.send.await_args_list)


def run_memory(cog, ctx, arg=""):
    asyncio.run(cog.memory.callback(cog, ctx, arg=arg))
    return sent_text(ctx)


def test_status_defaults_and_limits_and_prefix():
    cog = memory_cog.MemoryCog(make_bot(persona="nic"))
    ctx = make_context(prefix="#")
    text = run_memory(cog, ctx, "")
    assert "Text mode: none" in text
    assert "Voice mode: none" in text
    assert "Pet mode: none" in text
    assert "40 messages" in text
    assert "14.0d max age" in text
    assert "24.0h idle session TTL" in text
    assert "8000 chars" in text
    assert "#memory on" in text
    assert "#reset" in text and "#newchat" in text

    ctx = make_context(prefix="!")
    text = run_memory(cog, ctx, "status")
    assert "Text mode: none" in text
    assert "Prefix" not in text
    assert "prefix `!`" in text


def test_text_modes_require_manager_and_validate():
    cog = memory_cog.MemoryCog(make_bot())
    nonmanager = make_context(can_manage=False)
    text = run_memory(cog, nonmanager, "on")
    assert "Manage Messages" in text
    assert memory.get_text_mode("derf", 10, 20) == "none"

    manager = make_context(can_manage=True)
    assert "user" in run_memory(cog, manager, "on")
    assert memory.get_text_mode("derf", 10, 20) == "user"

    manager = make_context(can_manage=True)
    assert "none" in run_memory(cog, manager, "off")
    assert memory.get_text_mode("derf", 10, 20) == "none"

    nonmanager = make_context(can_manage=False)
    assert "Manage Messages" in run_memory(cog, nonmanager, "on channel")
    assert memory.get_text_mode("derf", 10, 20) == "none"

    manager = make_context(can_manage=True)
    assert "channel" in run_memory(cog, manager, "on channel")
    assert memory.get_text_mode("derf", 10, 20) == "channel"

    manager = make_context(can_manage=True)
    assert "none" in run_memory(cog, manager, "channel off")
    assert memory.get_text_mode("derf", 10, 20) == "none"

    manager = make_context(can_manage=True)
    assert "channel" in run_memory(cog, manager, "channel on")
    assert memory.get_text_mode("derf", 10, 20) == "channel"

    manager = make_context(can_manage=True)
    assert "user" in run_memory(cog, manager, "mode user")
    assert memory.get_text_mode("derf", 10, 20) == "user"

    manager = make_context(can_manage=True)
    assert "none" in run_memory(cog, manager, "mode off")
    assert memory.get_text_mode("derf", 10, 20) == "none"

    manager = make_context(can_manage=True)
    assert "channel" in run_memory(cog, manager, "mode channel")
    assert memory.get_text_mode("derf", 10, 20) == "channel"

    manager = make_context(can_manage=True)
    assert "Unknown text mode" in run_memory(cog, manager, "mode bogus")
    assert memory.get_text_mode("derf", 10, 20) == "channel"

    manager = make_context(can_manage=True)
    assert "Unknown memory option" in run_memory(cog, manager, "bogus")

    # DMs have no guild permissions and allow the caller to manage text memory.
    dm = make_context(guild_present=False, can_manage=False)
    assert "user" in run_memory(cog, dm, "on")
    assert memory.get_text_mode("derf", 0, 20) == "user"
    dm = make_context(guild_present=False, can_manage=False)
    assert "server channel" in run_memory(cog, dm, "on channel")
    assert memory.get_text_mode("derf", 0, 20) == "user"


def test_dm_and_cross_guild_cannot_change_room_or_pet():
    cog = memory_cog.MemoryCog(make_bot())
    dm_manager = make_context(guild_present=False, can_manage=True)
    for arg in ("room on", "room off", "room clear", "pet on", "pet off", "pet clear"):
        text = run_memory(cog, dm_manager, arg)
        assert "Manage Messages" in text
    assert memory.get_voice_mode("derf", 100, 200) == "none"
    assert memory.get_pet_mode("derf") == "none"

    other_guild_manager = make_context(guild_id=999, can_manage=True)
    for arg in ("room on", "room clear", "pet on", "pet clear"):
        text = run_memory(cog, other_guild_manager, arg)
        assert "Manage Messages" in text
    assert memory.get_voice_mode("derf", 100, 200) == "none"
    assert memory.get_pet_mode("derf") == "none"

    # Status remains readable from a DM.
    assert "Pet memory mode: none" in run_memory(cog, dm_manager, "pet status")


def test_text_clear_reset_and_newchat_behavior(caplog):
    cog = memory_cog.MemoryCog(make_bot())
    assert "newchat" in cog.reset.aliases

    # Off mode has nothing to clear and needs no permission.
    ctx = make_context(can_manage=False)
    text = run_memory(cog, ctx, "clear")
    assert text == "Memory is off for this channel; nothing to clear."

    memory.set_text_mode("derf", 10, 20, "user")
    user_30 = memory.resolve_text_scope("derf", 10, 20, 30).conversation_id
    user_31 = memory.resolve_text_scope("derf", 10, 20, 31).conversation_id
    secret = "private-secret-memory-content"
    history.record_exchange(user_30, "derf", secret, "answer", now=100)
    history.record_exchange(user_31, "derf", "other user", "answer2", now=100)

    caplog.set_level("DEBUG")
    ctx = make_context(can_manage=False, author_id=30)
    text = run_memory(cog, ctx, "clear")
    assert "Cleared 2 stored messages" in text
    assert secret not in text
    assert secret not in caplog.text
    assert len(history.load_history(user_31, now=200, max_age_days=0)) == 2
    assert history.load_history(user_30, now=200, max_age_days=0) == []

    ctx = make_context(can_manage=False, author_id=30)
    text = run_memory(cog, ctx, "clear")
    assert text == "No stored memory for this conversation."

    # reset and its newchat alias clear the caller's text conversation.
    history.record_exchange(user_30, "derf", "again", "answer3", now=100)
    ctx = make_context(can_manage=False, author_id=30)
    asyncio.run(cog.reset.callback(cog, ctx))
    assert "Cleared 2 stored messages" in sent_text(ctx)
    history.record_exchange(user_30, "derf", "again2", "answer4", now=100)
    ctx = make_context(can_manage=False, author_id=30)
    asyncio.run(cog.reset.callback(cog, ctx))
    assert "Cleared 2 stored messages" in sent_text(ctx)

    # Channel scope clear requires Manage Messages.
    memory.set_text_mode("derf", 10, 20, "channel")
    channel_conv = memory.resolve_text_scope("derf", 10, 20, 30).conversation_id
    history.record_exchange(channel_conv, "derf", "chan q", "chan a", now=100)
    history.record_exchange(channel_conv, "derf", "chan q2", "chan a2", now=100)
    ctx = make_context(can_manage=False, author_id=30)
    text = run_memory(cog, ctx, "clear")
    assert "Manage Messages" in text
    assert len(history.load_history(channel_conv, now=200, max_age_days=0)) == 4

    ctx = make_context(can_manage=True, author_id=30)
    text = run_memory(cog, ctx, "clear")
    assert "Cleared 4 stored messages" in text
    assert history.load_history(channel_conv, now=200, max_age_days=0) == []

    # Clear still removes stored rows after memory has been switched off;
    # managers can clear both shared and own scopes, non-managers only own.
    memory.set_text_mode("derf", 10, 20, "none")
    history.record_exchange(channel_conv, "derf", "old shared", "old answer", now=100)
    history.record_exchange(user_30, "derf", "old own", "old answer", now=100)
    ctx = make_context(can_manage=False, author_id=30)
    text = run_memory(cog, ctx, "clear")
    assert "Cleared 2 stored messages" in text
    assert len(history.load_history(channel_conv, now=200, max_age_days=0)) == 2
    assert history.load_history(user_30, now=200, max_age_days=0) == []

    ctx = make_context(can_manage=True, author_id=30)
    text = run_memory(cog, ctx, "clear")
    assert "Cleared 2 stored messages" in text
    assert history.load_history(channel_conv, now=200, max_age_days=0) == []


def test_room_settings_permissions_and_status():
    cog = memory_cog.MemoryCog(make_bot())
    nonmanager = make_context(guild_id=100, can_manage=False)
    assert "Manage Messages" in run_memory(cog, nonmanager, "room on")
    assert memory.get_voice_mode("derf", 100, 200) == "none"

    manager = make_context(guild_id=100, can_manage=True)
    assert "room" in run_memory(cog, manager, "room on")
    assert memory.get_voice_mode("derf", 100, 200) == "room"

    manager = make_context(guild_id=100, can_manage=True)
    assert "user" in run_memory(cog, manager, "room user")
    assert memory.get_voice_mode("derf", 100, 200) == "user"

    manager = make_context(guild_id=100, can_manage=True)
    assert "none" in run_memory(cog, manager, "room off")
    assert memory.get_voice_mode("derf", 100, 200) == "none"

    manager = make_context(guild_id=100, can_manage=True)
    assert "room" in run_memory(cog, manager, "room room")
    assert memory.get_voice_mode("derf", 100, 200) == "room"

    nonmanager = make_context(guild_id=100, can_manage=False)
    text = run_memory(cog, nonmanager, "room status")
    assert "Voice room memory mode: room" in text

    nonmanager = make_context(guild_id=100, can_manage=False)
    text = run_memory(cog, nonmanager, "room")
    assert "Voice room memory mode: room" in text

    # Text and voice settings share a guild/channel id space but not a row.
    memory.set_text_mode("derf", 100, 200, "channel")
    assert memory.get_text_mode("derf", 100, 200) == "channel"
    assert memory.get_voice_mode("derf", 100, 200) == "room"

    manager = make_context(guild_id=100, can_manage=True)
    assert "Unknown room option" in run_memory(cog, manager, "room bogus")


def test_room_fallback_config_and_unconfigured_message():
    cog = memory_cog.MemoryCog(make_bot(room=False))
    manager = make_context(guild_id=100, can_manage=True)
    assert "room" in run_memory(cog, manager, "room on")
    assert memory.get_voice_mode("derf", 100, 200) == "room"
    assert "Voice room memory mode: room" in run_memory(
        cog, make_context(guild_id=100), "room status"
    )

    unconfigured = memory_cog.MemoryCog(
        make_bot(room_guild=0, room_channel=0)
    )
    manager = make_context(guild_id=100, can_manage=True)
    text = run_memory(unconfigured, manager, "room on")
    assert "Voice room is not configured" in text
    manager = make_context(guild_id=100, can_manage=True)
    text = run_memory(unconfigured, manager, "room clear")
    assert "Voice room is not configured" in text
    text = run_memory(unconfigured, make_context(guild_id=100), "room status")
    assert "Voice room is not configured" in text


def test_room_clear_permissions_and_modes(caplog):
    cog = memory_cog.MemoryCog(make_bot())

    memory.set_voice_mode("derf", 100, 200, "user")
    voice_30 = memory.resolve_voice_scope("derf", 100, 200, 30).conversation_id
    voice_31 = memory.resolve_voice_scope("derf", 100, 200, 31).conversation_id
    history.record_exchange(voice_30, "derf", "voice secret", "a", source="voice")
    history.record_exchange(voice_31, "derf", "voice other", "a", source="voice")

    caplog.set_level("DEBUG")
    ctx = make_context(guild_id=100, can_manage=False, author_id=30)
    text = run_memory(cog, ctx, "room clear")
    assert "Cleared 2 stored voice messages" in text
    assert "voice secret" not in text
    assert "voice secret" not in caplog.text
    assert len(history.load_history(voice_31, now=200, max_age_days=0)) == 2

    ctx = make_context(guild_id=100, can_manage=False, author_id=30)
    assert "No stored voice memory" in run_memory(cog, ctx, "room clear")

    memory.set_voice_mode("derf", 100, 200, "room")
    room_conv = memory.resolve_voice_scope("derf", 100, 200, 30).conversation_id
    history.record_exchange(room_conv, "derf", "room q", "room a", source="voice")
    history.record_exchange(room_conv, "derf", "room q2", "room a2", source="voice")
    ctx = make_context(guild_id=100, can_manage=False, author_id=30)
    assert "Manage Messages" in run_memory(cog, ctx, "room clear")
    assert len(history.load_history(room_conv, now=200, max_age_days=0)) == 4

    ctx = make_context(guild_id=100, can_manage=True, author_id=30)
    assert "Cleared 4 stored voice messages" in run_memory(cog, ctx, "room clear")
    assert history.load_history(room_conv, now=200, max_age_days=0) == []

    memory.set_voice_mode("derf", 100, 200, "none")
    ctx = make_context(guild_id=100, can_manage=False, author_id=30)
    text = run_memory(cog, ctx, "room clear")
    assert text == "Voice memory is off for this room; nothing to clear."

    # Clear still removes old rows after mode is switched off; managers clear
    # both shared and user scopes, non-managers only their own user scope.
    old_room = memory.voice_conversation_id("derf", "room", 100, 200)
    old_user = memory.voice_conversation_id("derf", "user", 100, 200, 30)
    history.record_exchange(old_room, "derf", "old room", "a", source="voice")
    history.record_exchange(old_user, "derf", "old user", "a", source="voice")
    ctx = make_context(guild_id=100, can_manage=False, author_id=30)
    text = run_memory(cog, ctx, "room clear")
    assert "Cleared 2 stored voice messages" in text
    assert len(history.load_history(old_room, now=200, max_age_days=0)) == 2
    assert history.load_history(old_user, now=200, max_age_days=0) == []
    ctx = make_context(guild_id=100, can_manage=True, author_id=30)
    text = run_memory(cog, ctx, "room clear")
    assert "Cleared 2 stored voice messages" in text
    assert history.load_history(old_room, now=200, max_age_days=0) == []


def test_pet_modes_clear_and_permissions():
    cog = memory_cog.MemoryCog(make_bot())
    ctx = make_context(guild_id=100)
    assert "Pet memory mode: none" in run_memory(cog, ctx, "pet")
    assert "Pet memory mode: none" in run_memory(cog, make_context(guild_id=100), "pet status")

    nonmanager = make_context(guild_id=100, can_manage=False)
    assert "Manage Messages" in run_memory(cog, nonmanager, "pet on")
    assert memory.get_pet_mode("derf") == "none"

    manager = make_context(guild_id=100, can_manage=True)
    assert "pet" in run_memory(cog, manager, "pet on")
    assert memory.get_pet_mode("derf") == "pet"
    assert "Pet memory mode: pet" in run_memory(cog, make_context(guild_id=100), "pet status")

    # Pet mode is shared by both bot command prefixes.
    assert memory.get_pet_mode("nic") == "pet"

    history.record_exchange("pet-g", "derf", "pet q", "pet a", source="godot")
    history.record_exchange("pet-a", "derf", "pet q2", "pet a2", source="android")
    history.record_exchange("pet-t", "derf", "text q", "text a", source="text")
    history.record_exchange("pet-n", "nic", "nic q", "nic a", source="godot")

    nonmanager = make_context(guild_id=100, can_manage=False)
    assert "Manage Messages" in run_memory(cog, nonmanager, "pet clear")
    assert len(history.load_history("pet-g", now=200, max_age_days=0)) == 2

    manager = make_context(guild_id=100, can_manage=True)
    text = run_memory(cog, manager, "pet clear")
    assert "Cleared 6 stored pet messages" in text
    assert history.load_history("pet-g", now=200, max_age_days=0) == []
    assert history.load_history("pet-a", now=200, max_age_days=0) == []
    assert history.load_history("pet-n", now=200, max_age_days=0) == []
    assert len(history.load_history("pet-t", now=200, max_age_days=0)) == 2

    manager = make_context(guild_id=100, can_manage=True)
    assert run_memory(cog, manager, "pet clear") == "No stored pet memory."

    manager = make_context(guild_id=100, can_manage=True)
    assert "none" in run_memory(cog, manager, "pet off")
    assert memory.get_pet_mode("derf") == "none"
    assert memory.get_pet_mode("nic") == "none"

    manager = make_context(guild_id=100, can_manage=True)
    assert "Unknown pet option" in run_memory(cog, manager, "pet bogus")


def test_permission_fallback_and_channel_precedence():
    cog = memory_cog.MemoryCog(make_bot())

    fallback_ctx = make_context(
        use_channel_permissions=False, fallback_manage=True
    )
    assert "user" in run_memory(cog, fallback_ctx, "on")

    channel_false = make_context(can_manage=False, fallback_manage=True)
    text = run_memory(cog, channel_false, "off")
    assert "Manage Messages" in text
    assert memory.get_text_mode("derf", 10, 20) == "user"

    missing = make_context(
        use_channel_permissions=False, fallback_manage=False
    )
    assert "Manage Messages" in run_memory(cog, missing, "off")
