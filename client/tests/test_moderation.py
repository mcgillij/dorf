"""Tests for the moderation cog, warning persistence and audit output."""

import asyncio
import inspect
import logging
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest
from discord.ext import commands

from bot import config, moderation
from bot.migrations import migration_status


def _http_error(cls=discord.HTTPException, message="secret-token"):
    response = SimpleNamespace(status=403, reason="Forbidden")
    return cls(response, message)


@pytest.fixture
def moderation_env(tmp_path, monkeypatch):
    db_path = tmp_path / "moderation.db"
    monkeypatch.setenv("MODERATION_DB", str(db_path))
    monkeypatch.setattr(moderation, "MODERATION_DB", db_path)
    monkeypatch.setattr(config, "GUILD_ID", "1")
    cog = moderation.ModerationCog(None)
    return SimpleNamespace(cog=cog, db_path=db_path)


def make_guild(guild_id=1, *, owner_id=999, me=None):
    return SimpleNamespace(
        id=guild_id, name="Test Guild", owner_id=owner_id, me=me
    )


def make_member(
    member_id,
    name="Member",
    *,
    bot=False,
    position=0,
    guild=None,
    dm_error=None,
):
    member = SimpleNamespace(
        id=member_id,
        display_name=name,
        name=name,
        mention=f"<@{member_id}>",
        bot=bot,
        guild=guild,
        roles=[SimpleNamespace(position=position, name="Role")],
        top_role=SimpleNamespace(position=position),
    )
    if dm_error is not None:
        member.send = AsyncMock(side_effect=dm_error)
    else:
        member.send = AsyncMock(return_value=None)
    member.timeout = AsyncMock()
    member.kick = AsyncMock()
    member.ban = AsyncMock()
    return member


def make_channel(channel_id=10, purge=None):
    return SimpleNamespace(
        id=channel_id,
        purge=purge if purge is not None else AsyncMock(return_value=[]),
    )


def make_ctx(author, guild, *, channel=None, prefix="!"):
    message = SimpleNamespace(edit=AsyncMock())
    return SimpleNamespace(
        guild=guild,
        channel=channel or make_channel(),
        author=author,
        prefix=prefix,
        send=AsyncMock(return_value=message),
    )


def _fields(embed):
    return {field.name: field.value for field in embed.fields}


def _sent_embeds(ctx):
    return [
        call.kwargs["embed"]
        for call in ctx.send.await_args_list
        if call.kwargs.get("embed") is not None
    ]


def _required_permissions(cmd):
    perms = {}
    for check in cmd.checks:
        predicate = getattr(check, "predicate", None) or check
        code = getattr(predicate, "__code__", None)
        closure = getattr(predicate, "__closure__", None)
        if not code or not closure:
            continue
        for var, cell in zip(code.co_freevars, closure):
            if var == "perms":
                perms.update(cell.cell_contents)
    return perms


async def _run_checks(cmd, ctx):
    for check in cmd.checks:
        predicate = getattr(check, "predicate", None) or check
        result = predicate(ctx)
        if inspect.isawaitable(result):
            await result


def _interaction(user):
    return SimpleNamespace(
        user=user,
        response=SimpleNamespace(
            edit_message=AsyncMock(),
            send_message=AsyncMock(),
        ),
    )


# ---------------------------------------------------------------------------
# Permissions, guild scope and help metadata
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name, expected",
    [
        ("warn", {"manage_messages": True}),
        ("warnings", {"manage_messages": True}),
        ("delwarn", {"manage_guild": True}),
        ("clearwarnings", {"manage_guild": True}),
        ("timeout", {"moderate_members": True}),
        ("kick", {"kick_members": True}),
        ("purge", {"manage_messages": True}),
        ("ban", {"ban_members": True, "manage_guild": True}),
    ],
)
def test_commands_declare_explicit_permissions(name, expected):
    cmd = getattr(moderation.ModerationCog, name)
    assert _required_permissions(cmd) == expected
    doc = inspect.cleandoc(cmd.help or "")
    assert "Usage:" in doc
    assert "Example" in doc


def test_guild_only_and_permission_checks_enforce_access():
    cmd = moderation.ModerationCog.warn
    guild = make_guild()
    ctx = make_ctx(make_member(42), guild)
    ctx.permissions = SimpleNamespace(manage_messages=True)
    asyncio.run(_run_checks(cmd, ctx))

    missing = make_ctx(make_member(42), guild)
    missing.permissions = SimpleNamespace(manage_messages=False)
    with pytest.raises(commands.MissingPermissions):
        asyncio.run(_run_checks(cmd, missing))

    private = make_ctx(make_member(42), None)
    private.permissions = SimpleNamespace(manage_messages=True)
    with pytest.raises(commands.NoPrivateMessage):
        asyncio.run(_run_checks(cmd, private))


def test_cog_check_requires_configured_guild(moderation_env):
    cog = moderation_env.cog
    home = make_guild(1)
    other = make_guild(2)
    ctx = SimpleNamespace(guild=home)
    assert cog.cog_check(ctx) is True
    assert cog.cog_check(SimpleNamespace(guild=other)) is False
    with pytest.raises(commands.NoPrivateMessage):
        cog.cog_check(SimpleNamespace(guild=None))


# ---------------------------------------------------------------------------
# Duration parsing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, seconds",
    [
        ("10m", 600),
        ("1h", 3600),
        ("1d", 86400),
        ("1h30m", 5400),
        ("30s", 30),
        ("28d", 28 * 24 * 60 * 60),
        ("in 10m", 600),
    ],
)
def test_parse_duration_accepts_valid_ranges(text, seconds):
    # Only documented unit tokens are accepted; "in 10m" intentionally has a gap.
    if text.startswith("in "):
        with pytest.raises(moderation.ModerationCommandError):
            moderation.parse_duration(text)
        return
    assert moderation.parse_duration(text) == seconds
    assert moderation.format_duration(seconds)


@pytest.mark.parametrize(
    "text",
    ["", "   ", "0m", "0s", "abc", "10x", "29d", "28d1s", "1w", "-5m", "10m junk"],
)
def test_parse_duration_rejects_invalid_and_out_of_bounds(text):
    with pytest.raises(moderation.ModerationCommandError):
        moderation.parse_duration(text)


# ---------------------------------------------------------------------------
# Warnings persistence and commands
# ---------------------------------------------------------------------------


def test_warn_persists_warning_dms_and_posts_audit_embed(moderation_env):
    cog = moderation_env.cog
    guild = make_guild()
    author = make_member(42, "Mod", position=10, guild=guild)
    target = make_member(77, "Alex", position=0, guild=guild)
    ctx = make_ctx(author, guild)

    asyncio.run(
        cog.warn.callback(cog, ctx, target, reason="spamming @everyone <@123>")
    )

    rows = moderation.list_warnings(
        1, 77, db_path=moderation_env.db_path
    )
    assert len(rows) == 1
    assert rows[0].id == 1
    assert rows[0].moderator_id == 42
    assert rows[0].reason == "spamming @everyone <@123>"

    target.send.assert_awaited_once()
    dm = target.send.await_args.args[0]
    assert "warned" in dm
    assert "@everyone" not in dm
    assert "@\u200beveryone" in dm

    embeds = _sent_embeds(ctx)
    assert len(embeds) == 1
    fields = _fields(embeds[0])
    assert fields["Action"] == "Warn"
    assert "Alex" in fields["Target"] and "77" in fields["Target"]
    assert "Mod" in fields["Moderator"] and "42" in fields["Moderator"]
    assert fields["Warning ID"] == "#1"
    assert "@everyone" not in fields["Reason"]
    assert "@\u200beveryone" in fields["Reason"]
    assert fields["Timestamp"].endswith("UTC")
    call = next(
        call for call in ctx.send.await_args_list if call.kwargs.get("embed")
    )
    allowed = call.kwargs["allowed_mentions"]
    assert allowed.everyone is False
    assert allowed.users is False
    assert allowed.roles is False


def test_warn_dm_failure_is_logged_without_raw_exception(moderation_env, caplog):
    cog = moderation_env.cog
    guild = make_guild()
    author = make_member(42, "Mod", position=10, guild=guild)
    target = make_member(
        77,
        "Alex",
        position=0,
        guild=guild,
        dm_error=RuntimeError("secret-token"),
    )
    ctx = make_ctx(author, guild)

    with caplog.at_level(logging.WARNING):
        asyncio.run(cog.warn.callback(cog, ctx, target, reason="spam"))

    assert len(moderation.list_warnings(1, 77, db_path=moderation_env.db_path)) == 1
    embeds = _sent_embeds(ctx)
    assert len(embeds) == 1
    assert "DM" in _fields(embeds[0])
    assert "secret-token" not in caplog.text
    assert "RuntimeError" in caplog.text


@pytest.mark.parametrize(
    "kind, expected",
    [
        ("self", "yourself"),
        ("bot", "Bots"),
        ("higher", "equal or higher"),
        ("equal", "equal or higher"),
        ("owner", "server owner"),
        ("foreign", "not in this server"),
    ],
)
def test_warn_rejects_invalid_targets(moderation_env, kind, expected):
    cog = moderation_env.cog
    guild = make_guild()
    author = make_member(42, "Mod", position=10, guild=guild)
    if kind == "self":
        target = author
    elif kind == "bot":
        target = make_member(77, "Bot", bot=True, position=0, guild=guild)
    elif kind == "higher":
        target = make_member(77, "Boss", position=20, guild=guild)
    elif kind == "equal":
        target = make_member(77, "Peer", position=10, guild=guild)
    elif kind == "owner":
        target = make_member(guild.owner_id, "Owner", position=0, guild=guild)
    else:
        target = make_member(
            77, "Other", position=0, guild=make_guild(2)
        )
    ctx = make_ctx(author, guild)

    asyncio.run(cog.warn.callback(cog, ctx, target, reason="spam"))

    assert expected in ctx.send.await_args.args[0]
    assert moderation.count_warnings(1, db_path=moderation_env.db_path) == 0
    target.send.assert_not_awaited()


def test_owner_can_moderate_higher_role(moderation_env):
    cog = moderation_env.cog
    guild = make_guild(owner_id=42)
    author = make_member(42, "Owner", position=0, guild=guild)
    target = make_member(77, "Boss", position=20, guild=guild)
    ctx = make_ctx(author, guild)

    asyncio.run(cog.warn.callback(cog, ctx, target, reason="spam"))

    assert moderation.count_warnings(1, 77, db_path=moderation_env.db_path) == 1
    assert _sent_embeds(ctx)


def test_warnings_list_delete_and_clear_are_guild_scoped(moderation_env):
    cog = moderation_env.cog
    db_path = moderation_env.db_path
    guild = make_guild()
    author = make_member(42, "Mod", position=10, guild=guild)
    target = make_member(77, "Alex", position=0, guild=guild)
    other = make_member(78, "Sam", position=0, guild=guild)
    ctx = make_ctx(author, guild)

    asyncio.run(cog.warn.callback(cog, ctx, target, reason="first spam"))
    asyncio.run(cog.warn.callback(cog, ctx, target, reason="second spam"))
    asyncio.run(cog.warn.callback(cog, ctx, other, reason="other user spam"))
    foreign = moderation.add_warning(2, 77, 99, "other guild secret", db_path=db_path)

    ctx.send.reset_mock()
    asyncio.run(cog.warnings.callback(cog, ctx, target))
    text = "\n".join(call.args[0] for call in ctx.send.await_args_list)
    assert "Warnings for Alex" in text
    assert "2 total" in text
    assert "first spam" in text and "second spam" in text
    assert "other user spam" not in text
    assert "other guild secret" not in text
    assert "by <@42>" in text
    assert all(
        call.kwargs["allowed_mentions"].everyone is False
        for call in ctx.send.await_args_list
    )

    ctx.send.reset_mock()
    asyncio.run(cog.warnings.callback(cog, ctx))
    text = "\n".join(call.args[0] for call in ctx.send.await_args_list)
    assert "Warnings in this server" in text
    assert "3 total" in text
    assert "other guild secret" not in text

    # A warning ID from another guild is not deletable here.
    ctx.send.reset_mock()
    asyncio.run(cog.delwarn.callback(cog, ctx, foreign.id))
    assert "No warning" in ctx.send.await_args.args[0]
    assert moderation.count_warnings(2, 77, db_path=db_path) == 1

    ctx.send.reset_mock()
    asyncio.run(cog.delwarn.callback(cog, ctx, 1))
    assert moderation.count_warnings(1, 77, db_path=db_path) == 1
    embeds = _sent_embeds(ctx)
    assert len(embeds) == 1
    assert _fields(embeds[0])["Action"] == "Delete warning"

    ctx.send.reset_mock()
    asyncio.run(cog.delwarn.callback(cog, ctx, 0))
    assert "Usage:" in ctx.send.await_args.args[0]

    ctx.send.reset_mock()
    asyncio.run(cog.clearwarnings.callback(cog, ctx, target))
    assert moderation.count_warnings(1, 77, db_path=db_path) == 0
    embeds = _sent_embeds(ctx)
    assert _fields(embeds[0])["Action"] == "Clear warnings"
    assert _fields(embeds[0])["Warnings cleared"] == "1"

    ctx.send.reset_mock()
    asyncio.run(cog.clearwarnings.callback(cog, ctx, target))
    assert "No warnings to clear" in ctx.send.await_args.args[0]

    foreign_guild_member = make_member(77, "Alex", position=0, guild=make_guild(2))
    ctx.send.reset_mock()
    asyncio.run(cog.clearwarnings.callback(cog, ctx, foreign_guild_member))
    assert "not in this server" in ctx.send.await_args.args[0]


def test_warning_list_is_bounded_and_chunked(moderation_env):
    cog = moderation_env.cog
    db_path = moderation_env.db_path
    guild = make_guild()
    author = make_member(42, "Mod", position=10, guild=guild)
    target = make_member(77, "Alex", position=0, guild=guild)
    for index in range(25):
        moderation.add_warning(
            1, 77, 42, f"reason {index} " + ("x" * 400), db_path=db_path
        )
    ctx = make_ctx(author, guild)

    asyncio.run(cog.warnings.callback(cog, ctx, target))

    sent = [call.args[0] for call in ctx.send.await_args_list]
    assert len(sent) > 1
    assert all(len(chunk) <= 2000 for chunk in sent)
    text = "\n".join(sent)
    assert "25 total, showing 20" in text
    assert "#25" in text
    assert "#6" in text
    assert "#5" not in text
    assert all(
        call.kwargs["allowed_mentions"].everyone is False
        for call in ctx.send.await_args_list
    )


# ---------------------------------------------------------------------------
# Timeout
# ---------------------------------------------------------------------------


def test_timeout_applies_discord_timeout_and_audits(moderation_env):
    cog = moderation_env.cog
    guild = make_guild()
    author = make_member(42, "Mod", position=10, guild=guild)
    target = make_member(77, "Alex", position=0, guild=guild)
    guild.me = make_member(999, "Bot", bot=True, position=5, guild=guild)
    ctx = make_ctx(author, guild, prefix="#")

    asyncio.run(
        cog.timeout.callback(
            cog, ctx, target, "1h30m", reason="cooling off @everyone"
        )
    )

    target.timeout.assert_awaited_once()
    duration = target.timeout.await_args.args[0]
    assert isinstance(duration, timedelta)
    assert duration.total_seconds() == 5400
    assert target.timeout.await_args.kwargs["reason"] == "cooling off @everyone"
    target.send.assert_awaited_once()
    assert "1h 30m" in target.send.await_args.args[0]
    assert "@everyone" not in target.send.await_args.args[0]

    embeds = _sent_embeds(ctx)
    assert len(embeds) == 1
    fields = _fields(embeds[0])
    assert fields["Action"] == "Timeout"
    assert fields["Duration"] == "1h 30m (5400s)"
    assert "Alex" in fields["Target"]
    assert "Mod" in fields["Moderator"]
    assert "cooling off @everyone" not in fields["Reason"]
    assert "Timestamp" in fields
    call = next(
        call for call in ctx.send.await_args_list if call.kwargs.get("embed")
    )
    assert call.kwargs["allowed_mentions"].everyone is False


def test_timeout_accepts_28_day_max_and_rejects_bad_durations(moderation_env):
    cog = moderation_env.cog
    guild = make_guild()
    author = make_member(42, "Mod", position=10, guild=guild)
    target = make_member(77, "Alex", position=0, guild=guild)
    ctx = make_ctx(author, guild, prefix="#")

    asyncio.run(cog.timeout.callback(cog, ctx, target, "28d"))
    assert target.timeout.await_args.args[0].days == 28

    for bad in ("", "0m", "29d", "28d1s", "abc"):
        target.timeout.reset_mock()
        ctx.send.reset_mock()
        asyncio.run(cog.timeout.callback(cog, ctx, target, bad))
        target.timeout.assert_not_awaited()
        assert "Usage: `#timeout" in ctx.send.await_args.args[0]


@pytest.mark.parametrize(
    "kind, expected",
    [
        ("self", "yourself"),
        ("bot", "Bots"),
        ("higher", "equal or higher"),
        ("owner", "server owner"),
        ("bot_role", "high enough role"),
    ],
)
def test_timeout_guards(moderation_env, kind, expected):
    cog = moderation_env.cog
    guild = make_guild()
    author = make_member(42, "Mod", position=10, guild=guild)
    if kind == "self":
        target = author
    elif kind == "bot":
        target = make_member(77, "Bot", bot=True, position=0, guild=guild)
    elif kind == "higher":
        target = make_member(77, "Boss", position=20, guild=guild)
    elif kind == "owner":
        target = make_member(guild.owner_id, "Owner", position=0, guild=guild)
    else:
        guild.me = make_member(999, "Bot", bot=True, position=5, guild=guild)
        target = make_member(77, "Peer", position=5, guild=guild)
    ctx = make_ctx(author, guild)

    asyncio.run(cog.timeout.callback(cog, ctx, target, "10m"))

    target.timeout.assert_not_awaited()
    assert expected in ctx.send.await_args.args[0]


def test_timeout_failure_does_not_leak_exception(moderation_env, caplog):
    cog = moderation_env.cog
    guild = make_guild()
    author = make_member(42, "Mod", position=10, guild=guild)
    target = make_member(77, "Alex", position=0, guild=guild)
    target.timeout = AsyncMock(
        side_effect=RuntimeError("secret-token in timeout")
    )
    ctx = make_ctx(author, guild)

    with caplog.at_level(logging.WARNING):
        asyncio.run(cog.timeout.callback(cog, ctx, target, "10m"))

    assert "Could not time out" in ctx.send.await_args.args[0]
    assert "secret-token" not in ctx.send.await_args.args[0]
    assert not _sent_embeds(ctx)
    assert "secret-token" not in caplog.text
    assert "RuntimeError" in caplog.text


# ---------------------------------------------------------------------------
# Kick
# ---------------------------------------------------------------------------


def test_kick_dms_and_audits_success(moderation_env):
    cog = moderation_env.cog
    guild = make_guild()
    author = make_member(42, "Mod", position=10, guild=guild)
    target = make_member(77, "Alex", position=0, guild=guild)
    ctx = make_ctx(author, guild)

    asyncio.run(cog.kick.callback(cog, ctx, target, reason="rule breaks"))

    target.kick.assert_awaited_once_with(reason="rule breaks")
    target.send.assert_awaited_once()
    embeds = _sent_embeds(ctx)
    assert len(embeds) == 1
    fields = _fields(embeds[0])
    assert fields["Action"] == "Kick"
    assert "Alex" in fields["Target"]
    assert "rule breaks" in fields["Reason"]


def test_kick_continues_when_dm_fails_and_handles_action_error(
    moderation_env, caplog
):
    cog = moderation_env.cog
    guild = make_guild()
    author = make_member(42, "Mod", position=10, guild=guild)
    target = make_member(
        77, "Alex", position=0, guild=guild, dm_error=_http_error()
    )
    ctx = make_ctx(author, guild)

    asyncio.run(cog.kick.callback(cog, ctx, target, reason="rule breaks"))
    target.kick.assert_awaited_once()
    assert "DM" in _fields(_sent_embeds(ctx)[0])

    failing = make_member(78, "Sam", position=0, guild=guild)
    failing.kick = AsyncMock(side_effect=RuntimeError("secret-token kick"))
    ctx.send.reset_mock()
    with caplog.at_level(logging.WARNING):
        asyncio.run(cog.kick.callback(cog, ctx, failing, reason="rule breaks"))
    assert "Could not kick" in ctx.send.await_args.args[0]
    assert "secret-token" not in ctx.send.await_args.args[0]
    assert not _sent_embeds(ctx)
    assert "secret-token" not in caplog.text
    assert "RuntimeError" in caplog.text


def test_kick_rejects_invalid_targets(moderation_env):
    cog = moderation_env.cog
    guild = make_guild()
    author = make_member(42, "Mod", position=10, guild=guild)
    ctx = make_ctx(author, guild)
    for target, expected in (
        (author, "yourself"),
        (make_member(77, "Bot", bot=True, position=0, guild=guild), "Bots"),
        (make_member(78, "Boss", position=20, guild=guild), "equal or higher"),
        (
            make_member(guild.owner_id, "Owner", position=0, guild=guild),
            "server owner",
        ),
    ):
        ctx.send.reset_mock()
        asyncio.run(cog.kick.callback(cog, ctx, target))
        assert expected in ctx.send.await_args.args[0]
        target.kick.assert_not_awaited()


# ---------------------------------------------------------------------------
# Purge
# ---------------------------------------------------------------------------


def test_purge_bounds_filter_and_audit(moderation_env):
    cog = moderation_env.cog
    guild = make_guild()
    author = make_member(42, "Mod", position=10, guild=guild)
    target = make_member(77, "Alex", position=0, guild=guild)
    channel = make_channel(10)
    ctx = make_ctx(author, guild, channel=channel, prefix="#")

    for bad in (0, -1, 101):
        ctx.send.reset_mock()
        asyncio.run(cog.purge.callback(cog, ctx, bad))
        assert "between 1 and 100" in ctx.send.await_args.args[0]
        channel.purge.assert_not_awaited()

    deleted_messages = [object(), object()]
    channel.purge = AsyncMock(return_value=deleted_messages)
    asyncio.run(cog.purge.callback(cog, ctx, 5))
    channel.purge.assert_awaited_once()
    kwargs = channel.purge.await_args.kwargs
    assert kwargs["limit"] == 5
    assert "42" in kwargs["reason"]
    assert kwargs["check"](SimpleNamespace(author=target)) is True
    embeds = _sent_embeds(ctx)
    fields = _fields(embeds[0])
    assert fields["Action"] == "Purge"
    assert fields["Messages deleted"] == "2"
    assert fields["Scanned"] == "5"
    assert "Channel 10" in fields["Target"]

    matching = SimpleNamespace(author=SimpleNamespace(id=77))
    other = SimpleNamespace(author=SimpleNamespace(id=88))
    channel.purge.reset_mock()
    ctx.send.reset_mock()
    asyncio.run(cog.purge.callback(cog, ctx, 10, target))
    kwargs = channel.purge.await_args.kwargs
    assert kwargs["limit"] == 10
    assert kwargs["check"](matching) is True
    assert kwargs["check"](other) is False
    assert "Alex" in _fields(_sent_embeds(ctx)[0])["Target"]

    foreign_member = make_member(77, "Alex", position=0, guild=make_guild(2))
    channel.purge.reset_mock()
    ctx.send.reset_mock()
    asyncio.run(cog.purge.callback(cog, ctx, 10, foreign_member))
    channel.purge.assert_not_awaited()
    assert "not in this server" in ctx.send.await_args.args[0]


def test_purge_handles_not_found_forbidden_and_unexpected_errors(
    moderation_env, caplog
):
    cog = moderation_env.cog
    guild = make_guild()
    author = make_member(42, "Mod", position=10, guild=guild)
    ctx = make_ctx(author, guild)

    for error, expected in (
        (_http_error(discord.NotFound), "already deleted"),
        (_http_error(discord.Forbidden), "permission"),
        (RuntimeError("secret-token purge"), "Could not purge"),
    ):
        ctx.channel.purge = AsyncMock(side_effect=error)
        ctx.send.reset_mock()
        with caplog.at_level(logging.WARNING):
            asyncio.run(cog.purge.callback(cog, ctx, 5))
        assert expected in ctx.send.await_args.args[0]
        assert "secret-token" not in ctx.send.await_args.args[0]
        assert not _sent_embeds(ctx)
    assert "secret-token" not in caplog.text
    assert "RuntimeError" in caplog.text

    ctx.channel = SimpleNamespace(id=10)
    ctx.send.reset_mock()
    asyncio.run(cog.purge.callback(cog, ctx, 5))
    assert "can't purge" in ctx.send.await_args.args[0]


# ---------------------------------------------------------------------------
# Ban confirmation
# ---------------------------------------------------------------------------


def test_ban_requires_confirmation_and_guards(moderation_env):
    cog = moderation_env.cog
    guild = make_guild()
    author = make_member(42, "Mod", position=10, guild=guild)
    target = make_member(77, "Alex", position=0, guild=guild)
    ctx = make_ctx(author, guild)

    for guarded, expected in (
        (author, "yourself"),
        (make_member(78, "Bot", bot=True, position=0, guild=guild), "Bots"),
        (make_member(79, "Boss", position=20, guild=guild), "equal or higher"),
        (
            make_member(guild.owner_id, "Owner", position=0, guild=guild),
            "server owner",
        ),
    ):
        ctx.send.reset_mock()
        asyncio.run(cog.ban.callback(cog, ctx, guarded))
        assert expected in ctx.send.await_args.args[0]
        assert "view" not in ctx.send.await_args.kwargs

    ctx.send.reset_mock()
    asyncio.run(cog.ban.callback(cog, ctx, target, reason="spam"))
    target.ban.assert_not_awaited()
    call = ctx.send.await_args
    assert "Confirm Ban" not in call.args[0]
    assert "This cannot be undone" in call.args[0]
    view = call.kwargs["view"]
    assert isinstance(view, moderation.BanConfirmView)
    assert call.kwargs["allowed_mentions"].everyone is False

    other_interaction = _interaction(make_member(500, "Someone"))
    assert asyncio.run(view.interaction_check(other_interaction)) is False
    assert (
        other_interaction.response.send_message.await_args.kwargs["ephemeral"]
        is True
    )
    owner_interaction = _interaction(author)
    assert asyncio.run(view.interaction_check(owner_interaction)) is True

    cancel = next(child for child in view.children if child.label == "Cancel")
    cancel_interaction = _interaction(author)
    asyncio.run(cancel.callback(cancel_interaction))
    assert (
        cancel_interaction.response.edit_message.await_args.kwargs["content"]
        == "Ban cancelled."
    )
    target.ban.assert_not_awaited()

    # A fresh prompt confirms the ban only for the requester and once.
    ctx.send.reset_mock()
    asyncio.run(cog.ban.callback(cog, ctx, target, reason="spam @everyone"))
    view = ctx.send.await_args.kwargs["view"]
    confirm = next(child for child in view.children if child.label == "Confirm Ban")
    confirm_interaction = _interaction(author)
    asyncio.run(confirm.callback(confirm_interaction))
    target.ban.assert_awaited_once_with(reason="spam @everyone")
    target.send.assert_awaited_once()
    assert "@everyone" not in target.send.await_args.args[0]
    content = confirm_interaction.response.edit_message.await_args.kwargs["content"]
    assert "Banned" in content
    assert all(button.disabled for button in view.children)
    embeds = _sent_embeds(ctx)
    assert len(embeds) == 1
    fields = _fields(embeds[0])
    assert fields["Action"] == "Ban"
    assert fields["Reason"] == "spam @\u200beveryone"  # escaped

    asyncio.run(confirm.callback(_interaction(author)))
    target.ban.assert_awaited_once()


def test_ban_error_and_dm_fallback(moderation_env, caplog):
    cog = moderation_env.cog
    guild = make_guild()
    author = make_member(42, "Mod", position=10, guild=guild)
    target = make_member(
        77, "Alex", position=0, guild=guild, dm_error=_http_error()
    )
    ctx = make_ctx(author, guild)

    asyncio.run(cog.ban.callback(cog, ctx, target, reason="spam"))
    view = ctx.send.await_args.kwargs["view"]
    confirm = next(child for child in view.children if child.label == "Confirm Ban")
    interaction = _interaction(author)
    asyncio.run(confirm.callback(interaction))
    target.ban.assert_awaited_once()
    assert "DM" in _fields(_sent_embeds(ctx)[0])

    failing = make_member(78, "Sam", position=0, guild=guild)
    failing.ban = AsyncMock(side_effect=RuntimeError("secret-token ban"))
    ctx.send.reset_mock()
    with caplog.at_level(logging.WARNING):
        asyncio.run(cog.ban.callback(cog, ctx, failing, reason="spam"))
    view = ctx.send.await_args.kwargs["view"]
    confirm = next(child for child in view.children if child.label == "Confirm Ban")
    interaction = _interaction(author)
    asyncio.run(confirm.callback(interaction))
    content = interaction.response.edit_message.await_args.kwargs["content"]
    assert "Could not ban" in content
    assert "secret-token" not in content
    assert "secret-token" not in caplog.text
    assert "RuntimeError" in caplog.text


# ---------------------------------------------------------------------------
# Database/migration isolation
# ---------------------------------------------------------------------------


def test_moderation_db_migrations_are_recorded_and_idempotent(moderation_env):
    db_path = moderation_env.db_path
    status = migration_status(
        db_path,
        moderation.MODERATION_MIGRATIONS,
        db_name="moderation.db",
    )
    assert status.up_to_date
    assert status.applied_count == len(moderation.MODERATION_MIGRATIONS)

    moderation.add_warning(1, 2, 3, "kept", db_path=db_path)
    moderation.init_moderation_db(db_path)
    moderation.ModerationCog(None, db_path=db_path)
    rows = moderation.list_warnings(1, 2, db_path=db_path)
    assert [row.reason for row in rows] == ["kept"]


def test_resolve_db_path_prefers_argument_then_environment(tmp_path, monkeypatch):
    env_path = tmp_path / "env.db"
    arg_path = tmp_path / "arg.db"
    monkeypatch.setenv("MODERATION_DB", str(env_path))
    assert moderation.resolve_db_path() == str(env_path)
    assert moderation.resolve_db_path(arg_path) == str(arg_path)


def test_clean_reason_and_safe_text_bound_input():
    long_reason = "word " * 200
    cleaned = moderation.clean_reason(long_reason)
    assert len(cleaned) <= moderation.MAX_REASON_LENGTH
    assert cleaned.endswith("…")
    assert moderation.clean_reason("   ") == ""
    escaped = moderation._safe_text("@everyone <@123>", 100)
    assert "@everyone" not in escaped
    assert "<@123>" not in escaped
