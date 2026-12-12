import asyncio
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot import leveling


@pytest.fixture
def player(monkeypatch, tmp_path):
    monkeypatch.setattr(leveling, "XP_DB", tmp_path / "xp.db")
    member = SimpleNamespace(id=42, mention="<@42>", avatar=Mock(), add_roles=AsyncMock())
    guild = SimpleNamespace(get_member=Mock(return_value=member), get_role=Mock())
    ctx = SimpleNamespace(author=member, guild=guild, channel=object(), send=AsyncMock())
    cog = leveling.Leveling(SimpleNamespace())
    cog.check_and_assign_roles = AsyncMock()
    with closing(leveling.open_db(leveling.XP_DB)) as db:
        db.execute("INSERT INTO user_xp(user_id, xp, level, prestige) VALUES (42, 20000, 50, 2)")
        db.commit()
        yield cog, ctx, db


def test_one_reply_to_two_prompts_grants_prestige_once(player):
    cog, ctx, db = player
    reply = SimpleNamespace(author=ctx.author, channel=ctx.channel, content="yes")
    ctx.send.return_value = AsyncMock()

    async def scenario():
        both_ready = asyncio.Barrier(2)

        async def wait_for(event, *, check):
            if event == "reaction_add":
                await asyncio.Future()
            await both_ready.wait()
            assert check(reply)
            return reply

        cog.bot.wait_for = wait_for
        await asyncio.gather(cog.prestige.callback(cog, ctx), cog.prestige.callback(cog, ctx))

    asyncio.run(scenario())
    assert db.execute("SELECT xp, level, prestige FROM user_xp").fetchone() == (0, 1, 3)
    cog.check_and_assign_roles.assert_awaited_once_with(ctx.author, 0)
    ctx.author.add_roles.assert_awaited_once_with(ctx.guild.get_role.return_value)
    announcements = [call for call in ctx.send.await_args_list if "embed" in call.kwargs]
    assert len(announcements) == 1
    assert "Prestige 3" in announcements[0].kwargs["embed"].description


@pytest.mark.parametrize("level, prestige", [(49, 2), (50, 3)])
def test_reaction_to_stale_prompt_cannot_reset_progress(player, level, prestige):
    cog, ctx, db = player
    prompt = SimpleNamespace(id=99, add_reaction=AsyncMock())
    ctx.send.return_value = prompt

    async def wait_for(event, *, check):
        if event == "message":
            await asyncio.Future()
        db.execute("UPDATE user_xp SET level = ?, prestige = ?", (level, prestige))
        db.commit()
        reaction = SimpleNamespace(message=prompt, emoji="✅")
        assert check(reaction, ctx.author)
        return reaction, ctx.author

    cog.bot.wait_for = wait_for
    asyncio.run(cog.prestige.callback(cog, ctx))
    assert db.execute("SELECT xp, level, prestige FROM user_xp").fetchone() == (20000, level, prestige)
    cog.check_and_assign_roles.assert_not_awaited()
    ctx.author.add_roles.assert_not_awaited()
    assert not any("embed" in call.kwargs for call in ctx.send.await_args_list)


def test_timeout_leaves_prestige_unchanged(player, monkeypatch):
    cog, ctx, db = player
    ctx.send.return_value = AsyncMock()

    async def no_reply(event, *, check):
        await asyncio.Future()

    async def timeout(tasks, **kwargs):
        return set(), tasks

    cog.bot.wait_for = no_reply
    monkeypatch.setattr(leveling.asyncio, "wait", timeout)
    asyncio.run(cog.prestige.callback(cog, ctx))
    assert "timeout" in ctx.send.await_args.args[0]
    assert db.execute("SELECT xp, level, prestige FROM user_xp").fetchone() == (20000, 50, 2)
    cog.check_and_assign_roles.assert_not_awaited()
    ctx.author.add_roles.assert_not_awaited()
