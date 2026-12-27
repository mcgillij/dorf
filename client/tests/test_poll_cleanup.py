import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from bot import poll


@pytest.mark.parametrize("failure", ["send", "deleted", "missing_channel", "edit", "cancel", None])
def test_poll_releases_view_and_task_on_every_exit(monkeypatch, failure):
    monkeypatch.setattr(poll, "POLL_SECONDS", 0)

    async def scenario():
        message = SimpleNamespace(edit=AsyncMock())
        ctx = SimpleNamespace(send=AsyncMock(return_value=message))
        cog = poll.PollCog(None)
        if failure == "send":
            ctx.send.side_effect = RuntimeError("initial send")
            with pytest.raises(RuntimeError, match="initial send"):
                await cog.poll.callback(cog, ctx, question="Tea?")
        else:
            if failure in ("deleted", "missing_channel"):
                message.edit.side_effect = discord.NotFound(
                    SimpleNamespace(status=404, reason="gone"), failure
                )
            if failure == "edit":
                message.edit.side_effect = RuntimeError("edit failed")
            await cog.poll.callback(cog, ctx, question="Tea?")
            if failure == "cancel":
                await cog.cog_unload()
            else:
                view = ctx.send.await_args.kwargs["view"]
                voter = SimpleNamespace(user=SimpleNamespace(id=42), response=AsyncMock())
                await view.yes_button.callback(voter)
                await asyncio.gather(*cog.active_polls, return_exceptions=True)
                # Live updates edit on each vote; the last edit closes the poll.
                message.edit.assert_awaited()
                final_embed = message.edit.await_args.kwargs["embed"]
                assert final_embed.title == "📋 Poll Ended!"
                assert "Yes: 1" in final_embed.description
        view = ctx.send.await_args.kwargs["view"]
        assert not cog.active_polls
        assert view.is_finished() and all(child.disabled for child in view.children)
        late = SimpleNamespace(user=SimpleNamespace(id=43), response=AsyncMock())
        await view.no_button.callback(late)
        assert view.votes_no == 0
        assert "ended" in late.response.send_message.await_args.args[0]

    asyncio.run(scenario())
