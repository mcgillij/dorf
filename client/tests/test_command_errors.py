import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from discord.ext import commands


@pytest.mark.parametrize("name", ["derf", "nic"])
@pytest.mark.parametrize(
    "failure, expected",
    [
        ("cooldown", "Slow down — try again in 5s"),
        ("missing", "Bad arguments: message"),
        ("unexpected", "Something went wrong"),
    ],
)
def test_dispatch_error_replies_once(name, failure, expected, caplog):
    from bot.bots import DerfBot, NicBot

    async def scenario():
        bot_type = DerfBot if name == "derf" else NicBot
        async with bot_type() as bot:
            command = bot.get_command(name)
            ctx = SimpleNamespace(bot=bot, command=command, send=AsyncMock())
            if failure == "cooldown":
                error = commands.CommandOnCooldown(
                    commands.Cooldown(3, 30), 5, commands.BucketType.user
                )
            elif failure == "missing":
                error = commands.MissingRequiredArgument(command.clean_params["message"])
            else:
                error = commands.CommandInvokeError(RuntimeError("worker failed"))

            await command.dispatch_error(ctx, error)
            # The bot schedules the global handler on its event loop.
            await asyncio.sleep(0)
            ctx.send.assert_awaited_once()
            assert ctx.send.await_args.args[0].startswith(expected)

    asyncio.run(scenario())
    errors = [r for r in caplog.records if r.name == "bot.bots" and r.levelno >= logging.ERROR]
    if failure == "unexpected":
        assert len(errors) == 1
        assert isinstance(errors[0].exc_info[1], RuntimeError)
    else:
        assert not errors
