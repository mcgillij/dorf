"""Tests for pure conversation-memory scope and mode logic."""

import hashlib

import pytest

from bot import config, history, memory


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    db_path = str(tmp_path / "chat.db")
    monkeypatch.setattr(config, "CHAT_HISTORY_DB", db_path)
    return db_path


def test_session_id_validation_limits():
    assert memory.is_valid_session_id("abc-123_XYZ")
    assert memory.is_valid_session_id("a" * 128)
    assert not memory.is_valid_session_id("a" * 129)
    assert not memory.is_valid_session_id("")
    assert not memory.is_valid_session_id(None)
    assert not memory.is_valid_session_id("has space")
    assert not memory.is_valid_session_id("slash/name")
    assert not memory.is_valid_session_id("dot.name")


def test_default_modes_are_off_everywhere(isolated_db):
    assert memory.get_text_mode("derf", 10, 20) == "none"
    assert memory.get_voice_mode("derf", 10, 20) == "none"
    assert memory.get_pet_mode("derf") == "none"
    assert memory.resolve_text_scope("derf", 10, 20, 30) is None
    assert memory.resolve_voice_scope("derf", 10, 20, 30) is None
    assert memory.resolve_pet_scope("derf", "godot", "session-1") is None


def test_text_mode_aliases_normalization_and_invalid(isolated_db):
    assert memory.set_text_mode("derf", 10, 20, "user") == "user"
    assert memory.set_text_mode("derf", 10, 20, "off") == "none"
    assert memory.get_text_mode("derf", 10, 20) == "none"
    assert memory.set_text_mode("derf", 10, 20, "channel") == "channel"
    assert memory.get_text_mode("derf", 10, 20) == "channel"
    assert memory.set_text_mode("derf", None, 20, "user") == "user"
    assert memory.get_text_mode("derf", 0, 20) == "user"
    assert memory.get_text_mode("derf", None, 20) == "user"
    with pytest.raises(ValueError):
        memory.set_text_mode("derf", 10, 0, "user")
    with pytest.raises(ValueError):
        memory.set_text_mode("derf", 10, None, "user")
    with pytest.raises(ValueError):
        memory.set_text_mode("derf", 10, 20, "pet")
    with pytest.raises(ValueError):
        memory.set_text_mode("derf", 10, 20, "room")

    # A stored voice-only mode is not valid for text.
    history.set_memory_mode(11, 21, "derf", "room", db_path=isolated_db)
    assert memory.get_text_mode("derf", 11, 21) == "none"


def test_voice_and_pet_mode_aliases_and_validation(isolated_db):
    assert memory.set_voice_mode("nic", 10, 20, "room") == "room"
    assert memory.get_voice_mode("nic", 10, 20) == "room"
    assert memory.set_voice_mode("nic", 10, 20, "user") == "user"
    assert memory.set_voice_mode("nic", 10, 20, "off") == "none"
    assert memory.set_voice_mode("nic", 10, 20, "none") == "none"
    with pytest.raises(ValueError):
        memory.set_voice_mode("nic", 10, 20, "channel")

    history.set_memory_mode(12, 22, "nic", "channel", db_path=isolated_db)
    assert memory.get_voice_mode("nic", 12, 22) == "none"

    assert memory.set_pet_mode("derf", "on") == "pet"
    assert memory.get_pet_mode("derf") == "pet"
    assert memory.get_pet_mode("nic") == "pet"
    assert memory.set_pet_mode("nic", "off") == "none"
    assert memory.get_pet_mode("derf") == "none"
    assert memory.set_pet_mode("derf", "pet") == "pet"
    assert memory.set_pet_mode("derf", "off") == "none"
    assert memory.set_pet_mode("derf", "none") == "none"
    with pytest.raises(ValueError):
        memory.set_pet_mode("derf", "user")
    history.set_memory_mode(0, 0, "nic", "user", db_path=isolated_db)
    assert memory.get_pet_mode("nic") == "none"

    # Text and voice/room settings coexist for the same guild/channel/persona.
    memory.set_text_mode("derf", 10, 20, "channel")
    memory.set_voice_mode("derf", 10, 20, "room")
    assert memory.get_text_mode("derf", 10, 20) == "channel"
    assert memory.get_voice_mode("derf", 10, 20) == "room"


def test_resolve_text_scope_user_and_channel(isolated_db):
    memory.set_text_mode("derf", 10, 20, "user")
    scope = memory.resolve_text_scope("derf", 10, 20, 30)
    assert scope is not None
    assert scope.conversation_id == _sha("response_queue:10:20:30")
    assert (scope.mode, scope.persona, scope.source) == ("user", "derf", "text")
    assert (scope.guild_id, scope.channel_id, scope.user_id) == (10, 20, 30)
    assert memory.resolve_text_scope("derf", 10, 20, None) is None
    assert memory.resolve_text_scope("derf", 10, None, 30) is None
    assert memory.resolve_text_scope("nic", 10, 20, 30) is None

    memory.set_text_mode("derf", None, 20, "user")
    dm_scope = memory.resolve_text_scope("derf", None, 20, 30)
    assert dm_scope is not None
    assert dm_scope.conversation_id == _sha("response_queue:0:20:30")
    assert dm_scope.guild_id == 0

    memory.set_text_mode("derf", 10, 20, "channel")
    channel_scope = memory.resolve_text_scope("derf", 10, 20, 30)
    assert channel_scope is not None
    assert channel_scope.conversation_id == _sha("response_queue:10:20")
    assert (channel_scope.mode, channel_scope.guild_id, channel_scope.channel_id) == (
        "channel",
        10,
        20,
    )
    assert channel_scope.user_id is None
    assert memory.resolve_text_scope("derf", 10, 20, 99).conversation_id == (
        channel_scope.conversation_id
    )

    memory.set_text_mode("nic", 10, 20, "user")
    nic_scope = memory.resolve_text_scope("nic", 10, 20, 30)
    assert nic_scope.conversation_id == _sha("response_nic_queue:10:20:30")
    memory.set_text_mode("other", 10, 20, "user")
    other_scope = memory.resolve_text_scope("other", 10, 20, 30)
    assert other_scope.conversation_id == _sha("other_response_queue:10:20:30")

    history.set_memory_mode(11, 21, "derf", "pet", db_path=isolated_db)
    assert memory.resolve_text_scope("derf", 11, 21, 30) is None


def test_resolve_voice_scope_user_and_room(isolated_db):
    assert (
        memory.resolve_voice_scope("derf", 0, 20, 30) is None
    )
    assert memory.resolve_voice_scope("derf", 10, 0, 30) is None
    assert memory.resolve_voice_scope("derf", None, 20, 30) is None

    memory.set_voice_mode("derf", 10, 20, "user")
    scope = memory.resolve_voice_scope("derf", 10, 20, 30)
    assert scope is not None
    assert scope.conversation_id == _sha("voice:derf:user:10:20:30")
    assert (scope.mode, scope.source) == ("user", "voice")
    assert (scope.guild_id, scope.channel_id, scope.user_id) == (10, 20, 30)
    assert memory.resolve_voice_scope("derf", 10, 20, None) is None

    memory.set_voice_mode("derf", 10, 20, "room")
    room_scope = memory.resolve_voice_scope("derf", 10, 20, 30)
    assert room_scope is not None
    assert room_scope.conversation_id == _sha("voice:derf:room:10:20")
    assert (room_scope.mode, room_scope.source) == ("room", "voice")
    assert room_scope.user_id is None
    assert (
        memory.resolve_voice_scope("derf", 10, 20, 99).conversation_id
        == room_scope.conversation_id
    )
    history.set_memory_mode(10, 20, "nic", "channel", db_path=isolated_db)
    assert memory.resolve_voice_scope("nic", 10, 20, 30) is None


def test_resolve_pet_scope_and_session_validation(isolated_db):
    memory.set_pet_mode("derf", "pet")
    scope = memory.resolve_pet_scope("derf", "godot", "abc-123_X")
    assert scope is not None
    assert scope.conversation_id == _sha("pet:derf:godot:abc-123_X")
    assert (scope.mode, scope.persona, scope.source) == ("pet", "derf", "godot")
    assert (scope.guild_id, scope.channel_id, scope.user_id) == (None, None, None)

    android = memory.resolve_pet_scope("derf", "android", "abc-123_X")
    assert android is not None
    assert android.conversation_id == _sha("pet:derf:android:abc-123_X")
    assert android.source == "android"

    for bad_session in ("", None, "a" * 129, "bad id", "x/y"):
        assert memory.resolve_pet_scope("derf", "godot", bad_session) is None
    assert memory.resolve_pet_scope("derf", "", "valid-session") is None
    assert memory.resolve_pet_scope("derf", None, "valid-session") is None
    assert memory.resolve_pet_scope("derf", "slack", "valid-session") is None
    assert memory.resolve_pet_scope("nic", "godot", "valid-session") is not None

    memory.set_pet_mode("derf", "none")
    assert memory.resolve_pet_scope("derf", "godot", "abc-123_X") is None


def test_clear_helpers_are_scoped_and_silent_about_content(isolated_db, caplog):
    memory.set_text_mode("derf", 10, 20, "user")
    user_30 = memory.resolve_text_scope("derf", 10, 20, 30).conversation_id
    user_31 = memory.resolve_text_scope("derf", 10, 20, 31).conversation_id
    history.record_exchange(user_30, "derf", "private u30", "ans30", now=100)
    history.record_exchange(user_31, "derf", "private u31", "ans31", now=100)
    caplog.set_level("INFO")
    assert memory.clear_text_scope("derf", 10, 20, 30) == 2
    assert "private u30" not in caplog.text
    assert len(history.load_history(user_31, now=200, max_age_days=0)) == 2
    assert history.load_history(user_30, now=200, max_age_days=0) == []

    memory.set_text_mode("derf", 10, 20, "channel")
    channel_scope = memory.resolve_text_scope("derf", 10, 20, 30).conversation_id
    history.record_exchange(channel_scope, "derf", "chan q", "chan a", now=100)
    history.record_exchange(channel_scope, "derf", "chan q2", "chan a2", now=100)
    assert memory.clear_text_scope("derf", 10, 20, 31) == 4
    assert memory.clear_text_scope("derf", 90, 91, 31) == 0

    memory.set_voice_mode("derf", 10, 50, "user")
    voice_30 = memory.resolve_voice_scope("derf", 10, 50, 30).conversation_id
    voice_31 = memory.resolve_voice_scope("derf", 10, 50, 31).conversation_id
    history.record_exchange(voice_30, "derf", "voice u30", "vans30", source="voice")
    history.record_exchange(voice_31, "derf", "voice u31", "vans31", source="voice")
    assert memory.clear_voice_scope("derf", 10, 50, 30) == 2
    assert len(history.load_history(voice_31, now=200, max_age_days=0)) == 2

    memory.set_voice_mode("derf", 10, 50, "room")
    voice_room = memory.resolve_voice_scope("derf", 10, 50, 30).conversation_id
    history.record_exchange(voice_room, "derf", "room q", "room a", source="voice")
    history.record_exchange(voice_room, "derf", "room q2", "room a2", source="voice")
    assert memory.clear_voice_scope("derf", 10, 50, 99) == 4
    assert memory.clear_voice_scope("derf", 0, 0, 99) == 0

    memory.set_pet_mode("derf", "pet")
    history.record_exchange("p-godot", "derf", "g q", "g a", source="godot")
    history.record_exchange("p-android", "derf", "a q", "a a", source="android")
    history.record_exchange("p-text", "derf", "t q", "t a", source="text")
    history.record_exchange("p-nic", "nic", "n q", "n a", source="godot")
    memory.set_pet_mode("derf", "none")
    assert memory.clear_pet_scope() == 6
    assert len(history.load_history("p-text", now=200, max_age_days=0)) == 2
    assert history.load_history("p-nic", now=200, max_age_days=0) == []
