import asyncio
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from discord.ext import commands

from bot import leveling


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


@pytest.fixture
def level_env(tmp_path, monkeypatch):
    monkeypatch.setattr(leveling, "XP_DB", tmp_path / "xp.db")
    monkeypatch.setattr(leveling, "LEVEL_ROLE_MAPPING", {0: 1, 10: 2})
    monkeypatch.delenv("LEVEL_ROLE_MAPPING_JSON", raising=False)
    cog = leveling.Leveling(None)
    ctx = SimpleNamespace(
        guild=SimpleNamespace(id=42),
        author=SimpleNamespace(
            id=900,
            display_name="Admin",
            name="Admin",
            guild_permissions=SimpleNamespace(manage_guild=True),
        ),
        send=AsyncMock(),
    )
    return cog, ctx


def make_member(member_id=77, guild_id=42, roles=None, name="Bob"):
    guild = SimpleNamespace(
        id=guild_id,
        get_role=lambda role_id: SimpleNamespace(id=role_id),
    )
    member = SimpleNamespace(
        id=member_id,
        display_name=name,
        name=name,
        guild=guild,
        roles=list(roles or []),
        add_roles=AsyncMock(),
        remove_roles=AsyncMock(),
    )
    return member


def test_admin_commands_require_manage_guild(level_env):
    cog, _ctx = level_env
    for command in (cog.adminxp, cog.levelrole):
        assert _required_permissions(command).get("manage_guild") is True
    denied = SimpleNamespace(
        author=SimpleNamespace(guild_permissions=SimpleNamespace(manage_guild=False)),
        permissions=SimpleNamespace(manage_guild=False),
    )
    check = getattr(cog.adminxp.checks[0], "predicate", None) or cog.adminxp.checks[0]
    with pytest.raises(commands.MissingPermissions):
        asyncio.run(check(denied))


def test_adminxp_add_remove_set_clamps_and_audits(level_env):
    cog, ctx = level_env
    member = make_member()

    asyncio.run(cog.adminxp.callback(cog, ctx, "add", member, 1200))
    text = ctx.send.await_args.args[0]
    assert "Admin" in text and "XP 0 → 1,200" in text and "level 1 → 11" in text
    assert "Roles updated" in text
    member.add_roles.assert_awaited_once()
    assert member.add_roles.await_args.args[0].id == 2
    with closing(sqlite3.connect(leveling.XP_DB)) as db:
        assert db.execute(
            "SELECT xp, level FROM user_xp WHERE user_id = 77"
        ).fetchone() == (1200, 11)

    ctx.send.reset_mock()
    asyncio.run(cog.adminxp.callback(cog, ctx, "remove", member, 999999))
    text = ctx.send.await_args.args[0]
    assert "XP 1,200 → 0" in text
    assert "level 11 → 1" in text
    assert member.add_roles.await_count == 2
    assert member.add_roles.await_args.args[0].id == 1
    with closing(sqlite3.connect(leveling.XP_DB)) as db:
        assert db.execute(
            "SELECT xp, level FROM user_xp WHERE user_id = 77"
        ).fetchone() == (0, 1)

    ctx.send.reset_mock()
    asyncio.run(cog.adminxp.callback(cog, ctx, "set", member, 5_000_000_000_000))
    with closing(sqlite3.connect(leveling.XP_DB)) as db:
        assert db.execute(
            "SELECT xp FROM user_xp WHERE user_id = 77"
        ).fetchone() == (leveling.MAX_XP,)
    assert "1,000,000,000" in ctx.send.await_args.args[0]

    for action, amount in (("add", -1), ("boost", 5)):
        ctx.send.reset_mock()
        before = ctx.send.await_count
        asyncio.run(cog.adminxp.callback(cog, ctx, action, member, amount))
        with closing(sqlite3.connect(leveling.XP_DB)) as db:
            assert db.execute(
                "SELECT xp FROM user_xp WHERE user_id = 77"
            ).fetchone() == (leveling.MAX_XP,)
        assert ctx.send.await_count == before + 1

    other_member = make_member(member_id=88, guild_id=999)
    ctx.send.reset_mock()
    asyncio.run(cog.adminxp.callback(cog, ctx, "add", other_member, 50))
    assert "not in this server" in ctx.send.await_args.args[0]
    with closing(sqlite3.connect(leveling.XP_DB)) as db:
        assert db.execute(
            "SELECT COUNT(*) FROM user_xp WHERE user_id = 88"
        ).fetchone() == (0,)


def test_levelrole_set_clear_list_reset_and_persistence(level_env):
    cog, ctx = level_env
    asyncio.run(cog.levelrole.callback(cog, ctx, "set", "15", "3"))
    assert "level 15" in ctx.send.await_args.args[0]
    assert cog.level_role_mapping[15] == 3
    with closing(sqlite3.connect(leveling.XP_DB)) as db:
        assert db.execute(
            "SELECT role_id FROM level_roles WHERE level = 15"
        ).fetchone() == (3,)

    member = make_member()
    result = asyncio.run(cog.check_and_assign_roles(member, 15))
    assert result == "updated"
    assert member.add_roles.await_args.args[0].id == 3

    ctx.send.reset_mock()
    asyncio.run(cog.levelrole.callback(cog, ctx, "list"))
    listing = "\n".join(call.args[0] for call in ctx.send.await_args_list)
    assert "Level 15" in listing and "custom" in listing
    assert "Level 10" in listing and "default" in listing
    assert "<@&3>" in listing

    ctx.send.reset_mock()
    asyncio.run(cog.levelrole.callback(cog, ctx, "clear", "10"))
    assert "using default" in ctx.send.await_args.args[0]
    assert cog.level_role_mapping[10] == 2

    asyncio.run(cog.levelrole.callback(cog, ctx, "set", "10", "99"))
    assert cog.level_role_mapping[10] == 99
    asyncio.run(cog.levelrole.callback(cog, ctx, "clear", "10"))
    assert cog.level_role_mapping[10] == 2

    asyncio.run(cog.levelrole.callback(cog, ctx, "clear", "15"))
    assert 15 not in cog.level_role_mapping

    asyncio.run(cog.levelrole.callback(cog, ctx, "set", "18", "7"))
    restarted = leveling.Leveling(None)
    assert restarted.level_role_mapping[18] == 7
    assert restarted.level_role_mapping[10] == 2

    asyncio.run(restarted.levelrole.callback(restarted, ctx, "reset"))
    assert restarted.level_role_mapping == {0: 1, 10: 2}
    with closing(sqlite3.connect(leveling.XP_DB)) as db:
        assert db.execute("SELECT COUNT(*) FROM level_roles").fetchone() == (0,)


def test_levelrole_validation(level_env):
    cog, ctx = level_env
    cases = (
        (("set", "abc", "3"), "whole number"),
        (("set", "-1", "3"), "cannot be negative"),
        (("set", "5", "abc"), "Role must be"),
        (("clear",), "Use `!levelrole set"),
        (("bogus",), "Use `!levelrole list"),
    )
    for args, expected in cases:
        ctx.send.reset_mock()
        asyncio.run(cog.levelrole.callback(cog, ctx, *args))
        assert expected in ctx.send.await_args.args[0]


def test_level_role_env_json_and_invalid_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(leveling, "XP_DB", tmp_path / "env.db")
    monkeypatch.setattr(leveling, "LEVEL_ROLE_MAPPING", {0: 1, 10: 2})
    monkeypatch.setenv("LEVEL_ROLE_MAPPING_JSON", '{"0": 11, "20": 22}')
    cog = leveling.Leveling(None)
    assert cog.level_role_mapping == {0: 11, 20: 22}

    monkeypatch.setattr(leveling, "XP_DB", tmp_path / "invalid.db")
    monkeypatch.setenv("LEVEL_ROLE_MAPPING_JSON", "{not-json")
    fallback = leveling.Leveling(None)
    assert fallback.level_role_mapping == {0: 1, 10: 2}


def test_adminxp_role_sync_uses_configured_mapping(level_env):
    cog, ctx = level_env
    asyncio.run(cog.levelrole.callback(cog, ctx, "set", "15", "3"))
    member = make_member()
    asyncio.run(cog.adminxp.callback(cog, ctx, "add", member, 2000))
    with closing(sqlite3.connect(leveling.XP_DB)) as db:
        xp, level = db.execute(
            "SELECT xp, level FROM user_xp WHERE user_id = 77"
        ).fetchone()
    assert xp == 2000 and level >= 15
    member.add_roles.assert_awaited_once()
    assert member.add_roles.await_args.args[0].id == 3
