import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import lmstudio as lms
import pytest

from bot import adventure, config


@pytest.fixture(autouse=True)
def run_model_inline(monkeypatch):
    async def run(fn):
        return fn()

    monkeypatch.setattr(adventure.asyncio, "to_thread", run)


def prediction(text):
    return lms.PredictionResult(
        content=text,
        parsed=text,
        stats=None,
        model_info=None,
        load_config=None,
        prediction_config=None,
    )


@pytest.mark.parametrize(
    "roll, outcome, xp, granted",
    [(0.1, "Victory!", 100, 110), (0.9, "Defeat!", 30, 0)],
)
def test_adventure_completes_and_attempts_xp_once(monkeypatch, roll, outcome, xp, granted):
    monkeypatch.setattr(config, "GUILD_ID", "73")
    monkeypatch.setattr(adventure.random, "random", lambda: roll)
    monkeypatch.setattr(adventure.random, "randint", lambda low, high: low)
    message = SimpleNamespace(id=1, add_reaction=AsyncMock())
    ctx = SimpleNamespace(
        author=SimpleNamespace(id=42), guild=SimpleNamespace(id=73), send=AsyncMock(return_value=message)
    )
    leveling = SimpleNamespace(
        get_user_stats=AsyncMock(return_value="Ranger"), add_xp=AsyncMock(return_value=granted)
    )
    reaction = SimpleNamespace(message=message, emoji="⚔️")
    bot = SimpleNamespace(
        get_cog=Mock(return_value=leveling), wait_for=AsyncMock(return_value=(reaction, ctx.author))
    )
    cog = adventure.Adventure(bot)
    ending = "The end. " * 300
    cog._model = Mock()
    cog._model.respond.side_effect = [prediction("Choose a path.")] * 3 + [prediction(ending)]

    asyncio.run(cog.adventure.callback(cog, ctx))

    sent = [call.args[0] for call in ctx.send.await_args_list]
    assert outcome in sent[-4]
    assert sent[-3:-1] == adventure.chunk_discord_content(ending)
    assert all(len(text) <= adventure.DISCORD_MSG_LIMIT for text in sent)
    leveling.add_xp.assert_awaited_once_with(ctx.author.id, xp, guild=ctx.guild)
    assert (f"{granted} XP" if granted else "no XP this time") in sent[-1]
    assert not cog.active_quests


def test_blank_prediction_releases_quest():
    cog = adventure.Adventure(SimpleNamespace(get_cog=lambda name: None))
    cog._model = Mock()
    cog._model.respond.return_value = prediction("  \n")
    ctx = SimpleNamespace(author=SimpleNamespace(id=42), guild=None, send=AsyncMock())

    with pytest.raises(RuntimeError, match="empty"):
        asyncio.run(cog.adventure.callback(cog, ctx))

    ctx.send.assert_not_awaited()
    assert not cog.active_quests
