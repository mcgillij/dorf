import asyncio
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord

from bot import leveling


def test_one_level_read_and_only_changed_roles(monkeypatch, tmp_path):
    monkeypatch.setattr(leveling, "XP_DB", tmp_path / "xp.db")
    monkeypatch.setattr(leveling, "LEVEL_ROLE_MAPPING", {0: 1, 5: 2})
    cog = leveling.Leveling(None)
    with closing(leveling.open_db(leveling.XP_DB)) as db, db:
        db.executemany("INSERT INTO user_xp(user_id, level) VALUES (?, 5)", [(1,), (2,), (3,), (4,)])
    open_db = Mock(wraps=leveling.open_db)
    monkeypatch.setattr(leveling, "open_db", open_db)
    first, target = SimpleNamespace(id=1), SimpleNamespace(id=2)
    guild = SimpleNamespace(get_role=lambda rid: target)
    guild.members = [
        SimpleNamespace(id=i, bot=False, roles=roles, guild=guild,
                        add_roles=AsyncMock(), remove_roles=AsyncMock())
        for i, roles in enumerate(([target], [first], [first, target], [first], []), 1)
    ]
    correct, change, stale, denied, unknown = guild.members
    denied.add_roles.side_effect = discord.Forbidden(SimpleNamespace(status=403, reason="denied"), "")
    ctx = SimpleNamespace(guild=guild, send=AsyncMock())
    asyncio.run(cog.reassign_all_roles.callback(cog, ctx))
    open_db.assert_called_once()
    for unchanged in (correct, unknown):
        unchanged.add_roles.assert_not_awaited()
        unchanged.remove_roles.assert_not_awaited()
    change.add_roles.assert_awaited_once_with(target)
    change.remove_roles.assert_awaited_once_with(first)
    stale.add_roles.assert_not_awaited()
    stale.remove_roles.assert_awaited_once_with(first)
    denied.remove_roles.assert_not_awaited()
    assert "2 users updated, 2 skipped, ❌ 1 failed" in ctx.send.await_args.args[0]
