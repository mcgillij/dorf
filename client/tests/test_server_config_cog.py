import asyncio
import logging
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from discord.ext import commands

from bot import config, emoji, macro, metrics, quotes, server_config, server_config_cog
from bot.migrations import (
    EMOJI_MIGRATIONS,
    MACROS_MIGRATIONS,
    METRICS_MIGRATIONS,
    QUOTES_MIGRATIONS,
    migrate_database,
)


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


@pytest.fixture
def cog_env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "GUILD_ID", "1")
    monkeypatch.setattr(config, "OWNER_DISCORD_ID", "")
    metrics_path = tmp_path / "metrics.db"
    emoji_path = tmp_path / "emojis.db"
    quotes_path = tmp_path / "quotes.db"
    macros_path = tmp_path / "macros.db"
    migrate_database(metrics_path, METRICS_MIGRATIONS, "metrics.db")
    migrate_database(emoji_path, EMOJI_MIGRATIONS, "emojis.db")
    migrate_database(quotes_path, QUOTES_MIGRATIONS, "quotes.db")
    migrate_database(macros_path, MACROS_MIGRATIONS, "macros.db")
    monkeypatch.setattr(metrics, "METRICS_DB", metrics_path)
    monkeypatch.setattr(emoji, "EMOJI_DB", emoji_path)
    monkeypatch.setattr(metrics, "EMOJI_DB", emoji_path)
    monkeypatch.setattr(quotes, "QUOTE_DB", quotes_path)
    monkeypatch.setattr(macro, "MACRO_DB", macros_path)

    general = SimpleNamespace(id=10, name="general", category_id=5)
    random_channel = SimpleNamespace(id=11, name="random", category_id=6)
    info = SimpleNamespace(id=5, name="Info")
    by_id = {10: general, 11: random_channel, 5: info}

    class Guild:
        id = 1
        name = "Test Guild"

        def __init__(self):
            self.channels = [general, random_channel, info]
            self.text_channels = [general, random_channel]
            self.categories = [info]

        def get_channel(self, channel_id):
            return by_id.get(channel_id)

        def get_member(self, _user_id):
            return None

    guild = Guild()
    cog = server_config_cog.ServerConfigCog(None)

    def make_ctx(user_id=42, manage=True, guild_id=1):
        author = SimpleNamespace(
            id=user_id,
            display_name="Admin" if manage else "Member",
            name="Admin" if manage else "Member",
            guild_permissions=SimpleNamespace(manage_guild=manage, manage_messages=manage),
        )
        ctx_guild = (
            guild if guild_id == 1 else SimpleNamespace(id=guild_id, name="Other")
        )
        return SimpleNamespace(
            guild=ctx_guild,
            channel=general,
            author=author,
            prefix="!",
            send=AsyncMock(),
            bot=SimpleNamespace(),
        )

    return SimpleNamespace(
        cog=cog,
        guild=guild,
        general=general,
        random_channel=random_channel,
        info=info,
        make_ctx=make_ctx,
        paths=SimpleNamespace(
            metrics=metrics_path,
            emoji=emoji_path,
            quotes=quotes_path,
            macros=macros_path,
        ),
    )


def test_admin_commands_require_manage_guild_and_configured_guild(cog_env):
    cog = cog_env.cog
    for command in (
        cog.ignore_channel,
        cog.ignore_category,
        cog.unignore,
        cog.ignored,
        cog.retention,
        cog.sweep,
    ):
        assert _required_permissions(command).get("manage_guild") is True

    denied = SimpleNamespace(
        guild=SimpleNamespace(id=1),
        author=SimpleNamespace(guild_permissions=SimpleNamespace(manage_guild=False)),
        permissions=SimpleNamespace(manage_guild=False),
    )
    permission_check = None
    for check in cog.ignore_channel.checks:
        predicate = getattr(check, "predicate", None) or check
        names = getattr(getattr(predicate, "__code__", None), "co_freevars", ())
        if "perms" in names:
            permission_check = predicate
            break
    assert permission_check is not None
    with pytest.raises(commands.MissingPermissions):
        asyncio.run(permission_check(denied))

    assert cog.cog_check(SimpleNamespace(guild=SimpleNamespace(id=1))) is True
    assert cog.cog_check(SimpleNamespace(guild=SimpleNamespace(id=2))) is False
    with pytest.raises(commands.NoPrivateMessage):
        cog.cog_check(SimpleNamespace(guild=None))


def test_ignore_channel_category_unignore_and_ignored_listing(cog_env):
    cog = cog_env.cog
    ctx = cog_env.make_ctx()

    asyncio.run(cog.ignore_channel.callback(cog, ctx, "xp", "#general"))
    text = _sent_text(ctx, reset=True)
    assert "Ignoring **xp**" in text and "#general" in text and "`10`" in text
    assert server_config.is_feature_ignored(1, cog_env.general, "xp")
    assert not server_config.is_feature_ignored(1, cog_env.general, "emoji")

    asyncio.run(cog.ignore_channel.callback(cog, ctx, "xp", "#general"))
    assert "already ignored" in _sent_text(ctx, reset=True)

    asyncio.run(cog.ignore_category.callback(cog, ctx, "emoji", "Info"))
    assert "Ignoring **emoji**" in _sent_text(ctx, reset=True)
    assert server_config.is_feature_ignored(1, cog_env.general, "emoji")

    asyncio.run(cog.ignore_category.callback(cog, ctx, "all", "5"))
    assert server_config.is_feature_ignored(1, cog_env.general, "faction")

    asyncio.run(cog.ignored.callback(cog, ctx))
    listing = _sent_text(ctx, reset=True)
    assert "Ignored scopes" in listing
    assert "channel #general (`10`): **xp**" in listing
    assert "category Info (`5`): **emoji**" in listing
    assert "category Info (`5`): **all**" in listing

    asyncio.run(cog.unignore.callback(cog, ctx, "channel", "xp", "#general"))
    assert "No longer ignoring **xp**" in _sent_text(ctx, reset=True)
    assert all(
        rule["feature"] != "xp"
        for rule in server_config.list_ignore_rules(1)
    )
    # Category "all" still applies to the channel.
    assert server_config.is_feature_ignored(1, cog_env.general, "xp")

    asyncio.run(cog.unignore.callback(cog, ctx, "category", "emoji", "Info"))
    assert "No longer ignoring **emoji**" in _sent_text(ctx, reset=True)
    assert all(
        rule["feature"] != "emoji"
        for rule in server_config.list_ignore_rules(1)
    )
    asyncio.run(cog.unignore.callback(cog, ctx, "category", "emoji", "Info"))
    assert "No **emoji** ignore rule existed" in _sent_text(ctx, reset=True)

    # Validation messages and target resolution failures.
    asyncio.run(cog.ignore_channel.callback(cog, ctx, "bogus", "#general"))
    assert "Feature must be one of" in _sent_text(ctx, reset=True)
    asyncio.run(cog.ignore_channel.callback(cog, ctx, "xp", "missing"))
    assert "was not found" in _sent_text(ctx, reset=True)
    asyncio.run(cog.ignore_channel.callback(cog, ctx, "xp", "999"))
    assert "was not found" in _sent_text(ctx, reset=True)
    asyncio.run(cog.unignore.callback(cog, ctx, "thread", "xp", "#general"))
    assert "Scope must be" in _sent_text(ctx, reset=True)
    asyncio.run(cog.unignore.callback(cog, ctx, "channel", "xp", "999"))
    assert "was not found" in _sent_text(ctx, reset=True)

    server_config.clear_ignore_rules(1)
    asyncio.run(cog.ignored.callback(cog, ctx))
    assert "No channel or category ignores" in _sent_text(ctx, reset=True)


def test_ignored_listing_is_paginated(cog_env):
    cog = cog_env.cog
    ctx = cog_env.make_ctx()
    for index in range(12):
        server_config.set_ignore_rule(
            1, "channel", 200 + index, "xp", created_by=42
        )
    asyncio.run(cog.ignored.callback(cog, ctx, 2))
    text = _sent_text(ctx, reset=True)
    assert "page 2/2" in text and "12 rules" in text
    assert "`211`" in text
    assert "`200`" not in text


def test_privacy_command_status_on_off_visibility_and_all(cog_env):
    cog = cog_env.cog
    ctx = cog_env.make_ctx(user_id=42, manage=False)

    asyncio.run(cog.privacy.callback(cog, ctx))
    text = _sent_text(ctx, reset=True)
    assert "Your privacy settings" in text
    assert "`xp` tracking: opted in" in text
    assert "`visibility`: visible" in text

    asyncio.run(cog.privacy.callback(cog, ctx, "xp", "on"))
    assert "opted out of `xp` tracking" in _sent_text(ctx, reset=True)
    assert server_config.is_user_opted_out(42, 1, "xp")

    asyncio.run(cog.privacy.callback(cog, ctx, "xp"))
    assert "`xp` setting is **opted out**" in _sent_text(ctx, reset=True)

    asyncio.run(
        cog.privacy.callback(cog, ctx, "optout", "visibility", "on")
    )
    assert "hidden from leaderboards" in _sent_text(ctx, reset=True)
    assert server_config.is_user_hidden(42, 1)
    asyncio.run(cog.privacy.callback(cog, ctx, "visibility", "status"))
    assert "**hidden**" in _sent_text(ctx, reset=True)

    asyncio.run(cog.privacy.callback(cog, ctx, "xp", "off"))
    assert "opted back into `xp` tracking" in _sent_text(ctx, reset=True)
    assert not server_config.is_user_opted_out(42, 1, "xp")
    asyncio.run(cog.privacy.callback(cog, ctx, "visibility", "off"))
    assert "visible on leaderboards" in _sent_text(ctx, reset=True)
    assert not server_config.is_user_hidden(42, 1)

    asyncio.run(cog.privacy.callback(cog, ctx, "all", "on"))
    assert "opted out of all tracking" in _sent_text(ctx, reset=True)
    assert server_config.is_user_opted_out(42, 1, "emoji")
    assert server_config.is_user_hidden(42, 1)
    asyncio.run(cog.privacy.callback(cog, ctx, "status"))
    summary = _sent_text(ctx, reset=True)
    assert "`emoji` tracking: opted out" in summary
    assert "`all`: opted out" in summary
    assert "`visibility`: hidden" in summary

    asyncio.run(cog.privacy.callback(cog, ctx, "all", "off"))
    assert "opted back into all tracking" in _sent_text(ctx, reset=True)
    assert not server_config.is_user_opted_out(42, 1, "emoji")
    assert not server_config.is_user_hidden(42, 1)

    asyncio.run(cog.privacy.callback(cog, ctx, "bogus", "on"))
    assert "Feature must be one of" in _sent_text(ctx, reset=True)
    asyncio.run(cog.privacy.callback(cog, ctx, "xp", "maybe"))
    assert "Use `!privacy xp on|off|status`" in _sent_text(ctx, reset=True)
    asyncio.run(cog.privacy.callback(cog, ctx, "help"))
    assert "Manage your privacy options" in _sent_text(ctx, reset=True)

    # Other users and other guilds are unaffected.
    other = cog_env.make_ctx(user_id=99, manage=False)
    asyncio.run(cog.privacy.callback(cog, other))
    assert "`xp` tracking: opted in" in _sent_text(other, reset=True)
    assert not server_config.is_user_opted_out(42, 2, "xp")


def test_retention_command_show_set_validate_and_reset(cog_env):
    cog = cog_env.cog
    ctx = cog_env.make_ctx()
    now = datetime.now(timezone.utc)
    old = (now - timedelta(days=200)).strftime("%Y-%m-%d %H:%M:%S")
    recent = now.strftime("%Y-%m-%d %H:%M:%S")
    with closing(sqlite3.connect(cog_env.paths.metrics)) as conn, conn:
        conn.execute(
            "INSERT INTO bot_usage(type, timestamp) VALUES ('message', ?), ('message', ?)",
            (old, recent),
        )

    asyncio.run(cog.retention.callback(cog, ctx))
    text = _sent_text(ctx, reset=True)
    assert "Data retention (UTC)" in text
    assert "`bot_usage`: 90d (default) — 2 rows" in text
    assert "`quotes`: keep forever (default)" in text
    assert "1 due" in text  # old row beyond 90 days

    asyncio.run(cog.retention.callback(cog, ctx, "set", "bot_usage", "30"))
    assert "set to 30 days" in _sent_text(ctx, reset=True)
    assert server_config.get_retention_days("bot_usage") == 30
    asyncio.run(cog.retention.callback(cog, ctx, "show"))
    assert "`bot_usage`: 30d (custom)" in _sent_text(ctx, reset=True)

    asyncio.run(cog.retention.callback(cog, ctx, "set", "quotes", "0"))
    assert "keep forever" in _sent_text(ctx, reset=True)

    asyncio.run(cog.retention.callback(cog, ctx, "set", "bogus", "10"))
    assert "Data type must be one of" in _sent_text(ctx, reset=True)
    asyncio.run(cog.retention.callback(cog, ctx, "set", "bot_usage", "-1"))
    assert "Days must be" in _sent_text(ctx, reset=True)
    asyncio.run(cog.retention.callback(cog, ctx, "set", "bot_usage"))
    assert "retention set <type> <days>" in _sent_text(ctx, reset=True)
    asyncio.run(cog.retention.callback(cog, ctx, "reset"))
    assert "retention reset <type|all>" in _sent_text(ctx, reset=True)
    asyncio.run(cog.retention.callback(cog, ctx, "bogus"))
    assert "retention [show]" in _sent_text(ctx, reset=True)

    asyncio.run(cog.retention.callback(cog, ctx, "reset", "bot_usage"))
    assert "reset to default (90 days)" in _sent_text(ctx, reset=True)
    assert server_config.get_retention_days("bot_usage") == 90
    asyncio.run(cog.retention.callback(cog, ctx, "reset", "bot_usage"))
    assert "already uses the default" in _sent_text(ctx, reset=True)
    server_config.set_retention_days("macros", 30)
    asyncio.run(cog.retention.callback(cog, ctx, "reset", "all"))
    assert "All retention settings reset" in _sent_text(ctx, reset=True)
    asyncio.run(cog.retention.callback(cog, ctx, "reset", "all"))
    assert "already use defaults" in _sent_text(ctx, reset=True)


def _seed_old_quote(path, secret="old quote"):
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "INSERT INTO quotes(quote_text, added_at) VALUES (?, ?)",
            (
                secret,
                (datetime.now(timezone.utc) - timedelta(days=10)).strftime(
                    "%Y-%m-%d %H:%M:%S"
                ),
            ),
        )


def _quote_count(path):
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute("SELECT COUNT(*) FROM quotes").fetchone()[0]


def test_sweep_command_dry_run_preview_confirmation_confirm_and_logging(
    cog_env, caplog
):
    cog = cog_env.cog
    ctx = cog_env.make_ctx()
    _seed_old_quote(cog_env.paths.quotes, "PRIVATE_SWEEP_SECRET_51")
    server_config.set_retention_days("quotes", 1)
    caplog.set_level(logging.INFO)

    asyncio.run(cog.sweep.callback(cog, ctx, "quotes", "dry-run"))
    preview = _sent_text(ctx, reset=True)
    assert "Retention sweep (dry run)" in preview
    assert "`quotes`: 1 due" in preview and "No changes made" in preview
    assert _quote_count(cog_env.paths.quotes) == 1
    assert not (cog_env.paths.quotes.parent / "sweep-backups").exists()

    # Default invocation previews and opens a confirmation view.
    asyncio.run(cog.sweep.callback(cog, ctx))
    send_call = ctx.send.await_args_list[0]
    preview = send_call.args[0]
    view = send_call.kwargs["view"]
    assert "Confirm to delete" in preview
    assert _quote_count(cog_env.paths.quotes) == 1
    interaction = SimpleNamespace(
        user=SimpleNamespace(id=42),
        response=SimpleNamespace(
            edit_message=AsyncMock(),
            send_message=AsyncMock(),
        ),
    )
    confirm = next(child for child in view.children if child.label == "Confirm")
    asyncio.run(confirm.callback(interaction))
    result_text = interaction.response.edit_message.await_args.kwargs["content"]
    assert "Retention sweep" in result_text and "1/1 deleted" in result_text
    assert "**Total deleted:** 1 of 1 due" in result_text
    assert _quote_count(cog_env.paths.quotes) == 0
    assert any(
        path.is_file()
        for path in (cog_env.paths.quotes.parent / "sweep-backups").glob("*.db")
    )
    assert "PRIVATE_SWEEP_SECRET_51" not in result_text
    assert "PRIVATE_SWEEP_SECRET_51" not in caplog.text
    assert "retention_sweep" in caplog.text
    ctx.send.reset_mock()

    # Explicit confirm executes immediately; zero candidates skips the view.
    asyncio.run(cog.sweep.callback(cog, ctx, "quotes", "confirm"))
    text = _sent_text(ctx, reset=True)
    assert "**Total deleted:** 0 of 0 due" in text
    asyncio.run(cog.sweep.callback(cog, ctx, "quotes"))
    no_op_call = ctx.send.await_args
    assert "Nothing to delete" in no_op_call.args[0]
    assert "view" not in no_op_call.kwargs
    ctx.send.reset_mock()

    _seed_old_quote(cog_env.paths.quotes)
    asyncio.run(cog.sweep.callback(cog, ctx, "quotes", "confirm"))
    assert "1/1 deleted" in _sent_text(ctx, reset=True)
    assert _quote_count(cog_env.paths.quotes) == 0

    asyncio.run(cog.sweep.callback(cog, ctx, "bogus", "dry-run"))
    assert "Data type must be one of" in _sent_text(ctx, reset=True)
    asyncio.run(cog.sweep.callback(cog, ctx, "quotes", "bogus"))
    assert "Use `!sweep" in _sent_text(ctx, reset=True)


def test_sweep_command_target_filter_leaves_other_types(cog_env):
    cog = cog_env.cog
    ctx = cog_env.make_ctx()
    _seed_old_quote(cog_env.paths.quotes)
    with closing(sqlite3.connect(cog_env.paths.metrics)) as conn, conn:
        conn.execute(
            "INSERT INTO bot_usage(type, timestamp) VALUES ('message', ?)",
            (
                (datetime.now(timezone.utc) - timedelta(days=200)).strftime(
                    "%Y-%m-%d %H:%M:%S"
                ),
            ),
        )
    server_config.set_retention_days("quotes", 1)
    asyncio.run(cog.sweep.callback(cog, ctx, "quotes", "confirm"))
    assert _quote_count(cog_env.paths.quotes) == 0
    with closing(sqlite3.connect(cog_env.paths.metrics)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM bot_usage").fetchone() == (1,)
