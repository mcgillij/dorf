"""D14 per-guild configuration store, command, and consumer coverage."""

import asyncio
import logging
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest
from discord.ext import commands

from bot import (
    config,
    data_admin,
    emoji,
    faction,
    image_jobs,
    leveling,
    macro,
    metrics,
    processing,
    quotes,
    scheduled_base,
    server_config,
    server_config_cog,
    voice_ops,
    voice_session,
)
from bot.guild_scope import configured_channel
from bot.migrations import apply_migrations, migration_status
from bot.voice_jobs import VoiceRoom


def _required_permissions(command):
    required = {}
    for check in command.checks:
        predicate = getattr(check, "predicate", None) or check
        code = getattr(predicate, "__code__", None)
        closure = getattr(predicate, "__closure__", None)
        if not code or not closure:
            continue
        for name, cell in zip(code.co_freevars, closure):
            if name == "perms":
                required.update(cell.cell_contents)
    return required


def _sent_text(ctx, reset=False):
    text = "\n".join(call.args[0] for call in ctx.send.await_args_list)
    if reset:
        ctx.send.reset_mock()
    return text


def test_migration_v5_preserves_existing_rows_and_language(tmp_path):
    path = tmp_path / "server_config.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        apply_migrations(
            conn,
            server_config.SERVER_CONFIG_MIGRATIONS[:4],
            "server_config.db",
            path=path,
        )
        conn.execute(
            "INSERT INTO ignore_rules(guild_id, scope_type, scope_id, feature) VALUES (1, 'channel', 10, 'xp')"
        )
        conn.execute(
            "INSERT INTO user_optouts(user_id, guild_id, feature) VALUES (7, 1, 'visibility')"
        )
        conn.execute(
            "INSERT INTO retention_settings(data_type, days) VALUES ('quotes', 12)"
        )
        conn.execute(
            "INSERT INTO guild_settings(guild_id, language) VALUES (1, 'mr')"
        )
        conn.commit()

    server_config.init_server_config_db(str(path))
    status = migration_status(
        path, server_config.SERVER_CONFIG_MIGRATIONS, db_name="server_config.db"
    )
    assert status.up_to_date
    assert [record.version for record in status.applied] == [1, 2, 3, 4, 5]
    with closing(sqlite3.connect(path)) as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert {"guild_config", "config_state"} <= tables
        assert conn.execute(
            "SELECT guild_id, scope_id, feature FROM ignore_rules"
        ).fetchall() == [(1, 10, "xp")]
        assert conn.execute(
            "SELECT user_id, guild_id, feature FROM user_optouts"
        ).fetchall() == [(7, 1, "visibility")]
        assert conn.execute(
            "SELECT data_type, days FROM retention_settings"
        ).fetchall() == [("quotes", 12)]
        assert conn.execute(
            "SELECT guild_id, language FROM guild_settings"
        ).fetchall() == [(1, "mr")]
        assert conn.execute(
            "SELECT revision FROM config_state WHERE id = 1"
        ).fetchone() == (0,)
    assert server_config.get_guild_language(1, db_path=path) == "mr"
    assert server_config.get_retention_days("quotes", db_path=path) == 12
    assert server_config.get_guild_config_overrides(1, db_path=path) == {}

    # Applying again is a no-op and keeps rows.
    server_config.init_server_config_db(str(path))
    assert server_config.get_guild_language(1, db_path=path) == "mr"


def test_effective_config_override_fallback_sources_and_reset(monkeypatch):
    monkeypatch.setattr(config, "GUILD_ID", "1")
    monkeypatch.setattr(config, "CHAT_CHANNEL_ID", 111)
    monkeypatch.setattr(config, "VOICE_CHANNEL_ID", 222)
    monkeypatch.setattr(leveling, "LEVEL_ROLE_MAPPING", {0: 1, 10: 2})
    monkeypatch.delenv("LEVEL_ROLE_MAPPING_JSON", raising=False)

    initial = server_config.get_effective_guild_config(1)
    assert initial["chat_channel_id"]["value"] == 111
    assert initial["chat_channel_id"]["source"] == "env"
    assert initial["voice_channel_id"]["value"] == 222
    assert initial["features.leveling"]["value"] is True
    assert initial["features.quotes"]["value"] is True
    assert initial["level_role.10"]["value"] == 2
    assert initial["level_role.10"]["source"] == "env"
    assert server_config.get_chat_channel_id(1) == 111
    assert server_config.get_voice_channel_id(1) == 222

    # Guild 2 is not the configured guild and has no row: no silent env enable.
    other = server_config.get_effective_guild_config(2)
    assert other["chat_channel_id"]["value"] is None
    assert other["features.leveling"]["value"] is False
    assert other["features.quotes"]["value"] is False
    assert other["prestige_role_id"]["value"] is None
    assert server_config.get_chat_channel_id(2) is None
    assert server_config.get_voice_channel_id(2) is None
    assert server_config.get_feature_enabled(2, "quotes") is False

    assert (
        server_config.set_guild_config(
            1, "chat_channel_id", "<#333>", updated_by=9
        )
        == "333"
    )
    assert (
        server_config.set_guild_config(
            1, "channels.voice", "444", updated_by=9
        )
        == "444"
    )
    assert (
        server_config.set_guild_config(1, "prestige_role", "<@&555>", updated_by=9)
        == "555"
    )
    assert (
        server_config.set_guild_config(1, "features.xp", "off", updated_by=9)
        == "false"
    )
    assert (
        server_config.set_guild_config(
            1, "xp.cooldown", "45", updated_by=9
        )
        == "45"
    )
    assert (
        server_config.set_guild_config(
            1, "level_role.10", "<@&999>", updated_by=9
        )
        == "999"
    )
    assert (
        server_config.set_guild_config(
            1, "level_roles", '{"5": 55, "10": 66}', updated_by=9
        )
        == '{"10":66,"5":55}'
    )
    assert (
        server_config.set_guild_config(
            1, "retention.quotes", "14", updated_by=9
        )
        == "14"
    )
    assert (
        server_config.set_guild_config(
            1, "image_allow_guild", "on", updated_by=9
        )
        == "true"
    )
    assert (
        server_config.set_guild_config(
            1, "image_quota_per_hour", "5", updated_by=9
        )
        == "5"
    )

    assert server_config.get_chat_channel_id(1) == 333
    assert server_config.get_voice_channel_id(1) == 444
    assert server_config.get_prestige_role_id(1) == 555
    assert server_config.get_feature_enabled(1, "leveling") is False
    assert server_config.get_xp_cooldown_seconds(1) == 45
    assert server_config.get_level_role_overrides(1) == {5: 55, 10: 66}
    assert server_config.get_retention_days("quotes", guild_id=1) == 14
    assert server_config.get_image_allow_guild(1) is True
    assert server_config.get_image_quota_per_hour(1) == 5

    effective = server_config.get_effective_guild_config(1)
    assert effective["chat_channel_id"] == {
        "key": "chat_channel_id",
        "value": 333,
        "source": "guild",
        "is_override": True,
    }
    assert effective["features.leveling"]["value"] is False
    assert effective["features.leveling"]["source"] == "guild"
    assert effective["level_role.10"]["value"] == 66
    assert effective["level_role.10"]["source"] == "guild"
    assert effective["level_roles"] == {
        "key": "level_roles",
        "value": {"5": 55, "10": 66},
        "source": "guild",
        "is_override": True,
    }
    assert effective["retention.quotes"]["value"] == 14
    assert effective["retention.quotes"]["source"] == "guild"

    # Guild 2 stays isolated from guild 1's overrides.
    assert server_config.get_chat_channel_id(2) is None
    assert server_config.get_level_role_overrides(2) == {}
    assert server_config.get_feature_enabled(2, "leveling") is False
    assert server_config.get_prestige_role_id(2) is None
    other_after = server_config.get_effective_guild_config(2)
    assert other_after["chat_channel_id"]["value"] is None
    assert other_after["chat_channel_id"]["source"] == "env"

    # Clearing one key restores env fallback; reset removes all overrides.
    assert server_config.clear_guild_config(1, "chat_channel_id") == 1
    assert server_config.get_chat_channel_id(1) == 111
    cleared = server_config.get_effective_guild_config(1)
    assert cleared["chat_channel_id"]["source"] == "env"
    assert cleared["chat_channel_id"]["value"] == 111
    assert server_config.clear_guild_config(1, "chat_channel_id") == 0
    assert server_config.clear_guild_config(1, "level_roles") == 2
    assert server_config.get_level_role_overrides(1) == {}
    remaining = server_config.clear_guild_config(1)
    assert remaining >= 1
    assert server_config.get_guild_config_overrides(1) == {}
    assert server_config.get_feature_enabled(1, "leveling") is True
    assert server_config.get_chat_channel_id(1) == 111


def test_legacy_unconfigured_install_falls_back_to_env(monkeypatch):
    monkeypatch.setattr(config, "GUILD_ID", "")
    monkeypatch.setattr(config, "CHAT_CHANNEL_ID", 100)
    monkeypatch.setattr(config, "VOICE_CHANNEL_ID", 200)
    monkeypatch.setattr(leveling, "LEVEL_ROLE_MAPPING", {0: 7})
    monkeypatch.delenv("LEVEL_ROLE_MAPPING_JSON", raising=False)
    assert server_config.get_chat_channel_id(42) == 100
    assert server_config.get_voice_channel_id(42) == 200
    assert server_config.get_feature_enabled(42, "quotes") is True
    assert server_config.get_prestige_role_id(42) is not None
    assert server_config.get_effective_guild_config(42)["chat_channel_id"][
        "value"
    ] == 100


@pytest.mark.parametrize(
    "key, value",
    [
        ("chat_channel_id", 0),
        ("chat_channel_id", "abc"),
        ("chat_channel_id", True),
        ("chat_channel_id", "<@&123>"),
        ("voice_channel_id", -5),
        ("prestige_role_id", "0"),
        ("features.not_a_feature", "true"),
        ("features.quotes", "maybe"),
        ("xp_cooldown_seconds", -1),
        ("xp_cooldown_seconds", server_config.XP_COOLDOWN_MAX_SECONDS + 1),
        ("xp_cooldown_seconds", True),
        ("image_allow_guild", "perhaps"),
        ("image_quota_per_hour", -1),
        ("image_quota_per_hour", server_config.IMAGE_QUOTA_MAX + 1),
        ("image_quota_per_day", "many"),
        ("retention.quotes", -1),
        ("retention.quotes", server_config.MAX_RETENTION_DAYS + 1),
        ("retention.quotes", True),
        ("level_role.10", "0"),
        ("level_role.10", "not-a-role"),
        ("level_roles", "not json"),
        ("level_roles", '{"-1": 123}'),
        ("level_roles", '{"10": 0}'),
        ("level_roles", "[1, 2]"),
    ],
)
def test_guild_config_value_validation(key, value):
    with pytest.raises(ValueError):
        server_config.set_guild_config(1, key, value)


@pytest.mark.parametrize(
    "key",
    [
        "",
        "bogus",
        "features.nope",
        "retention.nope",
        "level_role",
        "level_role.abc",
        "level_role.-1",
        "level_role.99999",
    ],
)
def test_guild_config_key_validation(key):
    with pytest.raises(ValueError):
        server_config.normalize_config_key(key)


def test_guild_config_guild_id_validation():
    with pytest.raises(ValueError, match="positive"):
        server_config.set_guild_config(0, "features.quotes", "true")
    with pytest.raises(ValueError, match="positive"):
        server_config.clear_guild_config(-1, "features.quotes")


def test_guild_config_cache_sees_cross_process_revision_change(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(config, "GUILD_ID", "1")
    path = tmp_path / "server_config.db"
    assert server_config.get_feature_enabled(1, "quotes", db_path=path) is True
    server_config.set_guild_config(
        1, "features.quotes", "false", db_path=path
    )
    assert server_config.get_feature_enabled(1, "quotes", db_path=path) is False

    # Simulate a second bot process updating the shared SQLite database and
    # bumping the revision without clearing this process's cache.
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "UPDATE guild_config SET value = 'true' WHERE guild_id = 1 AND key = 'features.quotes'"
        )
        conn.execute(
            "UPDATE config_state SET revision = revision + 1 WHERE id = 1"
        )
    assert server_config.get_feature_enabled(1, "quotes", db_path=path) is True

    # Local API mutation invalidates immediately too.
    server_config.set_guild_config(
        1, "features.quotes", "false", db_path=path
    )
    assert server_config.get_feature_enabled(1, "quotes", db_path=path) is False


# ---------------------------------------------------------------------------
# Consumers
# ---------------------------------------------------------------------------


def _activity_message(user_id, channel_id, content="👍", command="derf"):
    return SimpleNamespace(
        author=SimpleNamespace(id=user_id, bot=False),
        guild=SimpleNamespace(id=1),
        id=channel_id * 1000,
        channel=SimpleNamespace(id=channel_id, category_id=None),
        content=content,
        created_at=datetime.now(timezone.utc),
        command=SimpleNamespace(name=command),
        prefix="!",
    )


def _count(path, query):
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(query).fetchone()[0]


def test_listeners_honor_feature_toggles(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "GUILD_ID", "1")
    monkeypatch.setattr(leveling, "XP_DB", tmp_path / "xp.db")
    monkeypatch.setattr(emoji, "EMOJI_DB", tmp_path / "emoji.db")
    monkeypatch.setattr(metrics, "EMOJI_DB", emoji.EMOJI_DB)
    monkeypatch.setattr(metrics, "METRICS_DB", tmp_path / "metrics.db")
    monkeypatch.setattr(faction, "FACTION_DB", tmp_path / "faction.db")
    monkeypatch.setattr(faction, "redis_client", Mock())
    monkeypatch.setattr(faction.tasks.Loop, "start", Mock())
    monkeypatch.setattr(metrics.tasks.Loop, "start", Mock())
    levels = leveling.Leveling(None)
    emojis = emoji.EmojiUsageCog(None)
    war = faction.FactionCog(None)
    activity = metrics.Metrics(None)
    for feature in ("leveling", "emoji", "faction", "metrics"):
        server_config.set_guild_config(1, f"features.{feature}", "false")
    message = _activity_message(11, 101)
    reaction = SimpleNamespace(message=message, emoji="👍")
    viewer = SimpleNamespace(id=12, bot=False)

    async def dispatch():
        for cog in (levels, emojis, war):
            await cog.on_message(message)
        for cog in (levels, emojis, war, activity):
            await cog.on_reaction_add(reaction, viewer)
        await activity.on_command(message)
        await activity.on_message(message)

    asyncio.run(dispatch())
    assert _count(leveling.XP_DB, "SELECT COUNT(*) FROM user_xp") == 0
    assert _count(emoji.EMOJI_DB, "SELECT COUNT(*) FROM emoji_usage") == 0
    assert _count(faction.FACTION_DB, "SELECT COUNT(*) FROM user_factions") == 0
    assert _count(metrics.METRICS_DB, "SELECT COUNT(*) FROM bot_usage") == 0

    for feature in ("leveling", "emoji", "faction", "metrics"):
        server_config.set_guild_config(1, f"features.{feature}", "true")
    asyncio.run(dispatch())
    assert _count(leveling.XP_DB, "SELECT SUM(xp) FROM user_xp") == 15
    assert _count(emoji.EMOJI_DB, "SELECT SUM(usage_count) FROM emoji_usage") == 2
    assert _count(faction.FACTION_DB, "SELECT COUNT(*) FROM user_factions") == 2
    assert _count(metrics.METRICS_DB, "SELECT COUNT(*) FROM bot_usage") == 3


def test_quote_and_macro_feature_toggles(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "GUILD_ID", "1")
    monkeypatch.setattr(quotes, "QUOTE_DB", tmp_path / "quotes.db")
    monkeypatch.setattr(macro, "MACRO_DB", tmp_path / "macros.db")
    quote_cog = quotes.QuoteCog(None)
    macro_cog = macro.MacroCog(None)
    server_config.set_guild_config(1, "features.quotes", "false")
    server_config.set_guild_config(1, "features.macros", "false")
    guild = SimpleNamespace(id=1)
    channel = SimpleNamespace(id=10, send=AsyncMock())
    author = SimpleNamespace(id=42, display_name="Alex", bot=False)
    message = SimpleNamespace(
        id=1,
        guild=guild,
        channel=channel,
        author=author,
        content="hello",
        jump_url="example",
    )
    ctx = SimpleNamespace(
        guild=guild,
        channel=channel,
        author=author,
        prefix="!",
        send=AsyncMock(),
    )
    try:
        asyncio.run(
            quote_cog.on_reaction_add(
                SimpleNamespace(emoji="🏆", message=message),
                SimpleNamespace(id=43, bot=False),
            )
        )
        assert quote_cog.db.execute("SELECT COUNT(*) FROM quotes").fetchone() == (0,)
        asyncio.run(quote_cog.addquote.callback(quote_cog, ctx, text="hi"))
        assert "disabled" in _sent_text(ctx, reset=True).lower()

        asyncio.run(macro_cog.on_message(message))
        channel.send.assert_not_awaited()
        asyncio.run(macro_cog.addmacro.callback(macro_cog, ctx, "hi", response="hello"))
        assert "disabled" in _sent_text(ctx, reset=True).lower()

        server_config.set_guild_config(1, "features.quotes", "true")
        server_config.set_guild_config(1, "features.macros", "true")
        asyncio.run(
            quote_cog.on_reaction_add(
                SimpleNamespace(emoji="🏆", message=message),
                SimpleNamespace(id=43, bot=False),
            )
        )
        asyncio.run(macro_cog.addmacro.callback(macro_cog, ctx, "hi", response="hello"))
        message.content = "!hi"
        asyncio.run(macro_cog.on_message(message))
        assert quote_cog.db.execute("SELECT COUNT(*) FROM quotes").fetchone() == (1,)
        assert any(
            call.args and call.args[0] == "hello"
            for call in channel.send.await_args_list
        )
    finally:
        quote_cog.cog_unload()
        macro_cog.cog_unload()


def test_channel_resolution_uses_guild_overrides(monkeypatch):
    monkeypatch.setattr(config, "GUILD_ID", "1")
    monkeypatch.setattr(config, "CHAT_CHANNEL_ID", 11)
    monkeypatch.setattr(config, "VOICE_CHANNEL_ID", 22)
    server_config.set_guild_config(1, "chat_channel_id", "33")
    server_config.set_guild_config(1, "voice_channel_id", "44")
    text = SimpleNamespace(id=33, guild=SimpleNamespace(id=1))
    wrong = SimpleNamespace(id=33, guild=SimpleNamespace(id=2))
    bot = SimpleNamespace(get_channel=Mock(return_value=text))
    assert configured_channel(bot) is text
    bot.get_channel.assert_called_with(33)
    bot.get_channel.return_value = wrong
    assert configured_channel(bot) is None
    assert scheduled_base.ScheduledTaskCog._scope() == (1, 33)

    # VoiceSession default room resolution picks up the guild override.
    session = voice_session.VoiceSession(
        SimpleNamespace(persona="derf"), capture_persona="derf"
    )
    assert session.room == VoiceRoom(1, 44)
    session.channel_id = 44
    voice = SimpleNamespace(
        id=44,
        guild=SimpleNamespace(id=1),
        members=[SimpleNamespace(id=5, bot=False, can_read=True)],
    )
    text_channel = Mock(spec=discord.TextChannel)
    text_channel.permissions_for.side_effect = lambda member: SimpleNamespace(
        view_channel=member.can_read
    )
    voice.guild.get_channel = Mock(return_value=text_channel)
    monkeypatch.setattr(session, "channel_for", lambda _room: voice)
    monkeypatch.setattr(voice_ops, "get_relay_enabled", lambda: True)
    monkeypatch.setattr(voice_ops, "get_muted", lambda: False)
    assert session.can_relay_text(VoiceRoom(1, 44), 33) is True
    assert session.can_relay_text(VoiceRoom(1, 44), 11) is False


def test_processing_relay_uses_overridden_chat_channel(monkeypatch):
    monkeypatch.setattr(config, "GUILD_ID", "1")
    monkeypatch.setattr(processing, "CHAT_CHANNEL_ID", 11)
    server_config.set_guild_config(1, "chat_channel_id", "33")
    deliver = AsyncMock()
    monkeypatch.setattr(
        processing,
        "poll_redis_for_key_with_timeout",
        AsyncMock(return_value="answer"),
    )
    monkeypatch.setattr(processing, "redis_client", Mock(get=Mock(return_value=None)))
    monkeypatch.setattr(processing, "deliver_existing_response", deliver)
    monkeypatch.setattr(voice_ops, "get_relay_enabled", lambda: True)
    monkeypatch.setattr(voice_ops, "get_muted", lambda: False)
    session = SimpleNamespace(
        room=VoiceRoom(1, 10),
        can_relay_text=lambda *_: True,
    )
    context = SimpleNamespace(
        guild=SimpleNamespace(id=1),
        channel=Mock(spec=discord.TextChannel, id=33),
        author=SimpleNamespace(id=5),
        bot=SimpleNamespace(persona="derf", voice_session=session),
        send=AsyncMock(),
    )
    asyncio.run(processing.process_derf_response(context, "id", 100))
    request = deliver.await_args.kwargs["ctx"]
    assert request.speech is not None
    assert request.speech.text_channel_id == 33


def test_level_roles_prestige_role_and_xp_cooldown_overrides(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(config, "GUILD_ID", "1")
    monkeypatch.setattr(leveling, "XP_DB", tmp_path / "xp.db")
    monkeypatch.setattr(leveling, "LEVEL_ROLE_MAPPING", {0: 1, 10: 2})
    monkeypatch.delenv("LEVEL_ROLE_MAPPING_JSON", raising=False)
    server_config.set_guild_config(1, "level_role.10", "99")
    server_config.set_guild_config(1, "prestige_role_id", "777")
    server_config.set_guild_config(1, "xp_cooldown_seconds", "60")
    cog = leveling.Leveling(None)
    target = SimpleNamespace(id=99)
    guild = SimpleNamespace(
        id=1,
        get_role=lambda role_id: target if role_id == 99 else SimpleNamespace(id=role_id),
        get_member=lambda _uid: None,
    )
    member = SimpleNamespace(
        id=42,
        display_name="Alex",
        guild=guild,
        roles=[SimpleNamespace(id=1)],
        add_roles=AsyncMock(),
        remove_roles=AsyncMock(),
    )
    result = asyncio.run(cog.check_and_assign_roles(member, 10))
    assert result == "updated"
    assert member.add_roles.await_args.args[0].id == 99
    assert member.remove_roles.await_args.args[0].id == 1
    assert server_config.get_prestige_role_id(1) == 777
    assert leveling.effective_level_role_mapping(2) == {}

    assert asyncio.run(cog.add_xp(50, 10, guild=guild)) == 10
    assert asyncio.run(cog.add_xp(50, 10, guild=guild)) == 0
    server_config.set_guild_config(1, "xp_cooldown_seconds", "0")
    assert asyncio.run(cog.add_xp(50, 10, guild=guild)) == 10


def test_prestige_uses_per_guild_prestige_role_override(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "GUILD_ID", "1")
    server_config.set_guild_config(1, "prestige_role_id", "777")
    monkeypatch.setattr(leveling, "XP_DB", tmp_path / "xp.db")
    premium_role = SimpleNamespace(id=777)
    member = SimpleNamespace(
        id=42,
        mention="<@42>",
        avatar=Mock(),
        add_roles=AsyncMock(),
    )
    guild = SimpleNamespace(
        id=1,
        get_member=Mock(return_value=member),
        get_role=Mock(return_value=premium_role),
    )
    ctx = SimpleNamespace(
        author=member, guild=guild, channel=object(), send=AsyncMock()
    )
    cog = leveling.Leveling(SimpleNamespace())
    cog.check_and_assign_roles = AsyncMock()

    async def wait_for(event, *, check):
        return SimpleNamespace(
            author=ctx.author, channel=ctx.channel, content="yes"
        )

    cog.bot.wait_for = wait_for
    with closing(leveling.open_db(leveling.XP_DB)) as db:
        db.execute(
            "INSERT INTO user_xp(user_id, xp, level, prestige) VALUES (42, 20000, 50, 0)"
        )
        db.commit()
    # Only the message waiter should finish; the reaction waiter is cancelled.
    original_wait = asyncio.wait

    async def one_done(tasks, *, timeout, return_when):
        done, pending = await original_wait(
            tasks, timeout=0.01, return_when=asyncio.FIRST_COMPLETED
        )
        return done, pending

    monkeypatch.setattr(leveling.asyncio, "wait", one_done)
    asyncio.run(cog.prestige.callback(cog, ctx))
    guild.get_role.assert_called_with(777)
    member.add_roles.assert_awaited_with(premium_role)


def test_image_permissions_and_quota_overrides(monkeypatch):
    monkeypatch.setattr(config, "GUILD_ID", "1")
    monkeypatch.setenv("IMAGE_ALLOW_GUILD", "false")
    monkeypatch.setenv("IMAGE_QUOTA_PER_HOUR", "10")
    monkeypatch.setenv("IMAGE_QUOTA_PER_DAY", "20")
    assert image_jobs.image_location_error(in_guild=True, guild_id=1) is not None
    server_config.set_guild_config(1, "image_allow_guild", "true")
    server_config.set_guild_config(1, "image_quota_per_hour", "1")
    assert image_jobs.image_location_error(in_guild=True, guild_id=1) is None
    assert image_jobs.image_location_error(in_guild=True, guild_id=2) is not None
    store = image_jobs.ImageJobStore(image_jobs.redis_client)
    now = 7200.0
    assert store.admit_job(
        user_id=10, guild_id=1, task_type="img", prompt="a", now=now
    )["admitted"]
    blocked = store.admit_job(
        user_id=10, guild_id=1, task_type="img", prompt="b", now=now + 1
    )
    assert blocked["admitted"] is False
    assert blocked["reason"] == "quota"
    # Guild 2 has no row and keeps the env/default quota (10).
    for index in range(3):
        assert store.admit_job(
            user_id=11,
            guild_id=2,
            task_type="img",
            prompt=f"g{index}",
            now=now + index,
        )["admitted"]


def test_data_admin_and_backup_compatibility(tmp_path):
    client_dir = tmp_path / "client"
    client_dir.mkdir()
    path = client_dir / "server_config.db"
    server_config.set_guild_config(1, "features.quotes", "false", db_path=path)
    payload = data_admin.export_data(client_dir, "all", guild_id=1)
    assert payload["scopes"] == list(data_admin.SCOPES)
    assert "server_config" not in payload["datasets"]
    assert server_config.get_feature_enabled(
        1, "quotes", db_path=path
    ) is False
    status = data_admin.status(client_dir, "all", guild_id=1)
    assert "server_config" not in status["scopes"]
    assert server_config.get_guild_config_overrides(1, db_path=path) == {
        "features.quotes": "false"
    }


# ---------------------------------------------------------------------------
# !config / #config command
# ---------------------------------------------------------------------------


@pytest.fixture
def config_env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "GUILD_ID", "1")
    monkeypatch.setattr(config, "CHAT_CHANNEL_ID", 11)
    monkeypatch.setattr(config, "VOICE_CHANNEL_ID", 12)
    monkeypatch.setattr(config, "OWNER_DISCORD_ID", "")
    general = SimpleNamespace(id=10, name="general", category_id=5)
    random_channel = SimpleNamespace(id=11, name="random", category_id=6)
    info = SimpleNamespace(id=5, name="Info")
    by_id = {10: general, 11: random_channel, 5: info}
    role = SimpleNamespace(id=555, name="Knight")

    class Guild:
        id = 1
        name = "Test Guild"

        def __init__(self):
            self.channels = [general, random_channel, info]
            self.text_channels = [general, random_channel]
            self.categories = [info]
            self.roles = [role]

        def get_channel(self, channel_id):
            return by_id.get(channel_id)

        def get_member(self, _user_id):
            return None

    guild = Guild()
    cog = server_config_cog.ServerConfigCog(None)

    def make_ctx(user_id=42, manage=True, guild_id=1, prefix="!"):
        author = SimpleNamespace(
            id=user_id,
            display_name="Admin" if manage else "Member",
            name="Admin" if manage else "Member",
            bot=False,
            guild_permissions=SimpleNamespace(manage_guild=manage),
        )
        ctx_guild = (
            guild if guild_id == 1 else SimpleNamespace(id=guild_id, name="Other")
        )
        return SimpleNamespace(
            guild=ctx_guild,
            channel=general,
            author=author,
            prefix=prefix,
            send=AsyncMock(),
            bot=SimpleNamespace(),
        )

    return SimpleNamespace(cog=cog, guild=guild, role=role, make_ctx=make_ctx)


def test_config_command_permission_and_help_metadata(config_env):
    cog = config_env.cog
    assert _required_permissions(cog.config).get("manage_guild") is True
    assert cog.config.aliases == ["serverconfig", "guildconfig"]
    assert "Manage Server" in cog.config.help
    assert "usage" in cog.config.help.lower()
    ctx = config_env.make_ctx()
    asyncio.run(cog.config.callback(cog, ctx, "help"))
    text = _sent_text(ctx, reset=True)
    for key in (
        "chat_channel_id",
        "voice_channel_id",
        "prestige_role_id",
        "level_role.<level>",
        "level_roles",
        "features.<feature>",
        "xp_cooldown_seconds",
        "retention.<type>",
        "image_allow_guild",
    ):
        assert key in text


def test_config_command_show_set_get_clear_reset_and_errors(
    config_env, caplog
):
    cog = config_env.cog
    ctx = config_env.make_ctx()
    caplog.set_level(logging.INFO)

    asyncio.run(cog.config.callback(cog, ctx))
    show = _sent_text(ctx, reset=True)
    assert "Server configuration" in show
    assert "`chat_channel_id` = `11` (source: env" in show
    assert "`features.quotes` = `true` (source: env" in show

    asyncio.run(cog.config.callback(cog, ctx, "set", "chat_channel_id", "#general"))
    assert "set to `10`" in _sent_text(ctx, reset=True)
    assert server_config.get_chat_channel_id(1) == 10
    asyncio.run(cog.config.callback(cog, ctx, "get", "chat_channel_id"))
    get_text = _sent_text(ctx, reset=True)
    assert "`chat_channel_id` = `10`" in get_text and "source: guild" in get_text

    asyncio.run(cog.config.callback(cog, ctx, "set", "voice_channel_id", "12"))
    asyncio.run(cog.config.callback(cog, ctx, "set", "features.quotes", "off"))
    assert "`features.quotes` set to `off`" in _sent_text(ctx, reset=True)
    assert server_config.get_feature_enabled(1, "quotes") is False
    asyncio.run(cog.config.callback(cog, ctx, "set", "level_role.10", "@Knight"))
    assert server_config.get_level_role_overrides(1) == {10: 555}
    asyncio.run(cog.config.callback(cog, ctx, "set", "level_roles", '{"10": 555, "5": 55}'))
    assert server_config.get_level_role_overrides(1) == {5: 55, 10: 555}
    asyncio.run(cog.config.callback(cog, ctx, "set", "xp_cooldown_seconds", "987654321"))
    assert "must be between" in _sent_text(ctx, reset=True)
    assert "987654321" not in caplog.text

    caplog.clear()
    asyncio.run(cog.config.callback(cog, ctx, "set", "image_quota_per_hour", "7"))
    assert server_config.get_image_quota_per_hour(1) == 7
    assert "guild_config" in caplog.text
    assert "image_quota_per_hour" in caplog.text

    asyncio.run(cog.config.callback(cog, ctx, "show"))
    show = _sent_text(ctx, reset=True)
    assert "source: guild" in show
    assert "`features.quotes` = `false`" in show

    asyncio.run(cog.config.callback(cog, ctx, "keys"))
    keys_text = _sent_text(ctx, reset=True)
    assert "Server configuration keys" in keys_text
    assert "`retention.<type>`" in keys_text

    asyncio.run(cog.config.callback(cog, ctx, "clear", "chat_channel_id"))
    assert "Cleared `chat_channel_id`" in _sent_text(ctx, reset=True)
    assert server_config.get_chat_channel_id(1) == 11
    asyncio.run(cog.config.callback(cog, ctx, "clear", "chat_channel_id"))
    assert "No per-server override" in _sent_text(ctx, reset=True)

    asyncio.run(cog.config.callback(cog, ctx, "reset", "level_roles"))
    assert server_config.get_level_role_overrides(1) == {}
    asyncio.run(cog.config.callback(cog, ctx, "reset", "all"))
    assert "Reset all per-server" in _sent_text(ctx, reset=True)
    assert server_config.get_guild_config_overrides(1) == {}
    asyncio.run(cog.config.callback(cog, ctx, "reset", "all"))
    assert "No per-server" in _sent_text(ctx, reset=True)

    for tokens, expected in (
        (("set",), "config set <key> <value>"),
        (("get",), "config get <key>"),
        (("clear",), "config clear <key>"),
        (("set", "bogus", "1"), "Unknown config key"),
        (("set", "features.quotes", "maybe"), "must be true or false"),
        (("set", "chat_channel_id", "#missing"), "was not found"),
        (("set", "chat_channel_id", "0"), "positive integer"),
        (("reset", "bogus"), "Unknown config key"),
        (("bogus",), "Unknown config action"),
    ):
        ctx.send.reset_mock()
        asyncio.run(cog.config.callback(cog, ctx, *tokens))
        assert expected.lower() in _sent_text(ctx).lower()


class _FakeMessage:
    def __init__(self, bot, content, guild, channel, author):
        self.id = 1
        self.content = content
        self.guild = guild
        self.channel = channel
        self.author = author
        self.attachments = []
        self.mentions = []
        self.role_mentions = []
        self.mention_everyone = False
        self._state = bot._connection
        self.created_at = discord.utils.utcnow()
        self.type = discord.MessageType.default
        self.reference = None
        self.webhook_id = None
        self.application = None
        self.interaction = None
        self.stickers = []
        self.components = []
        self.edited_at = None
        self.flags = discord.MessageFlags()
        self.embeds = []
        self.pinned = False
        self.tts = False
        self.nonce = None
        self.clean_content = content


def test_config_command_real_dispatch_prefixes_guild_and_permissions(
    config_env, monkeypatch
):
    config_env.cog.bot = None

    async def scenario():
        async def make_bot(prefix, sent, errors):
            bot = commands.Bot(
                command_prefix=prefix, intents=discord.Intents.none()
            )
            bot._connection.user = SimpleNamespace(id=999, bot=True)
            bot.loop = asyncio.get_running_loop()

            async def on_command_error(_ctx, error):
                errors.append(error)

            bot.on_command_error = on_command_error
            cog = server_config_cog.ServerConfigCog(bot)
            await bot.add_cog(cog)
            original_get_context = bot.get_context

            async def get_context(message):
                ctx = await original_get_context(message)
                ctx.send = AsyncMock(
                    side_effect=lambda text, **kwargs: sent.append(str(text))
                )
                return ctx

            bot.get_context = get_context
            return bot

        for prefix in ("!", "#"):
            sent = []
            errors = []
            bot = await make_bot(prefix, sent, errors)
            channel = SimpleNamespace(
                id=10,
                type=discord.ChannelType.text,
                guild=config_env.guild,
                permissions_for=lambda author: author.guild_permissions,
            )
            admin = SimpleNamespace(
                id=42,
                display_name="Admin",
                bot=False,
                guild_permissions=discord.Permissions(
                    manage_guild=True, send_messages=True
                ),
            )
            member = SimpleNamespace(
                id=43,
                display_name="Member",
                bot=False,
                guild_permissions=discord.Permissions(send_messages=True),
            )
            await bot.process_commands(
                _FakeMessage(
                    bot,
                    f"{prefix}config set chat_channel_id 123",
                    config_env.guild,
                    channel,
                    admin,
                )
            )
            assert server_config.get_chat_channel_id(1) == 123
            assert any("chat_channel_id" in text for text in sent)
            sent.clear()
            await bot.process_commands(
                _FakeMessage(
                    bot,
                    f"{prefix}config show",
                    config_env.guild,
                    channel,
                    admin,
                )
            )
            assert any("Server configuration" in text for text in sent)
            assert not errors

            # Non-managers are rejected by the permission check.
            sent.clear()
            await bot.process_commands(
                _FakeMessage(
                    bot,
                    f"{prefix}config set chat_channel_id 456",
                    config_env.guild,
                    channel,
                    member,
                )
            )
            await asyncio.sleep(0)
            assert server_config.get_chat_channel_id(1) == 123
            assert errors and isinstance(errors[-1], commands.MissingPermissions)

            # DM invocation is rejected (guild-only).
            errors.clear()
            dm_channel = SimpleNamespace(
                id=77,
                type=discord.ChannelType.private,
            )
            await bot.process_commands(
                _FakeMessage(
                    bot,
                    f"{prefix}config show",
                    None,
                    dm_channel,
                    admin,
                )
            )
            await asyncio.sleep(0)
            assert errors and isinstance(errors[-1], commands.NoPrivateMessage)

            # Old admin commands still require an active/configured guild.
            errors.clear()
            other_guild = SimpleNamespace(
                id=2,
                name="Other",
                channels=[],
                text_channels=[],
                categories=[],
                roles=[],
                get_channel=lambda _cid: None,
            )
            other_channel = SimpleNamespace(
                id=20,
                type=discord.ChannelType.text,
                guild=other_guild,
                permissions_for=lambda author: author.guild_permissions,
            )
            await bot.process_commands(
                _FakeMessage(
                    bot,
                    f"{prefix}ignore_channel xp 10",
                    other_guild,
                    other_channel,
                    admin,
                )
            )
            await asyncio.sleep(0)
            assert errors and isinstance(errors[-1], commands.CheckFailure)

        # Config commands are guild-scoped for admins in a second guild too.
        server_config.set_guild_config(1, "features.quotes", "false")
        sent = []
        errors = []
        bot = await make_bot("!", sent, errors)
        other_guild = SimpleNamespace(
            id=2, name="Other", channels=[], text_channels=[], categories=[], roles=[]
        )
        other_channel = SimpleNamespace(
            id=20,
            type=discord.ChannelType.text,
            guild=other_guild,
            permissions_for=lambda author: author.guild_permissions,
        )
        await bot.process_commands(
            _FakeMessage(
                bot,
                "!config set features.quotes true",
                other_guild,
                other_channel,
                admin,
            )
        )
        assert server_config.get_feature_enabled(2, "quotes") is True
        assert server_config.get_feature_enabled(1, "quotes") is False
        assert not errors

    monkeypatch.setattr(config_env.cog, "cog_check", config_env.cog.cog_check)
    asyncio.run(scenario())


def test_config_command_guild_and_dm_guards(config_env):
    cog = config_env.cog
    assert cog.cog_check(SimpleNamespace(guild=SimpleNamespace(id=1))) is True
    assert cog.cog_check(SimpleNamespace(guild=SimpleNamespace(id=2))) is False
    with pytest.raises(commands.NoPrivateMessage):
        cog.cog_check(SimpleNamespace(guild=None))
    # The config command is allowed to initialize a new guild in real dispatch
    # while old admin commands remain scoped.
    assert (
        cog.cog_check(
            SimpleNamespace(
                guild=SimpleNamespace(id=2),
                command=SimpleNamespace(name="config"),
            )
        )
        is True
    )
    assert (
        cog.cog_check(
            SimpleNamespace(
                guild=SimpleNamespace(id=2),
                command=SimpleNamespace(name="ignore_channel"),
            )
        )
        is False
    )
