import asyncio
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from discord.ext import commands

from bot import quotes


def context(guild, channel):
    return SimpleNamespace(
        guild=SimpleNamespace(id=guild) if guild else None,
        channel=SimpleNamespace(id=channel, send=AsyncMock()),
        author=SimpleNamespace(display_name="Author", bot=False),
        send=AsyncMock(),
    )


@pytest.fixture
def cog(tmp_path, monkeypatch):
    monkeypatch.setattr(quotes, "QUOTE_DB", tmp_path / "quotes.db")
    with closing(sqlite3.connect(quotes.QUOTE_DB)) as db, db:
        db.execute("""
            CREATE TABLE quotes (
                id INTEGER PRIMARY KEY, author TEXT, quote_text TEXT, source TEXT, added_by TEXT
            )
        """)
        db.execute("INSERT INTO quotes(quote_text) VALUES ('old private quote')")
    cog = quotes.QuoteCog(None)
    yield cog
    cog.cog_unload()


def test_quotes_require_matching_channel_and_guild_for_all_reads_and_deletion(cog):
    private = context(1, 10)
    asyncio.run(cog.addquote.callback(cog, private, text="Alex | private quote"))
    for ctx in (context(1, 11), context(2, 10)):
        for arg in (None, "2", "private"):
            asyncio.run(cog.quote.callback(cog, ctx, arg))
            assert ctx.send.await_args.args[0] == "Quote not found!"
        asyncio.run(cog.listquotes.callback(cog, ctx))
        assert "No quotes" in ctx.send.await_args.args[0]
        asyncio.run(cog.searchquote.callback(cog, ctx, keyword="private"))
        assert "No quotes" in ctx.send.await_args.args[0]
        asyncio.run(cog.deletequote.callback(cog, ctx, 2))
        assert ctx.send.await_args.args[0] == "Quote not found!"

    asyncio.run(cog.listquotes.callback(cog, private))
    text = private.send.await_args.args[0]
    assert "Alex: private quote" in text and "old private" not in text
    asyncio.run(cog.deletequote.callback(cog, private, 1))
    asyncio.run(cog.deletequote.callback(cog, private, 2))
    assert cog.db.execute("SELECT quote_text, guild_id, channel_id FROM quotes").fetchall() == [
        ("old private quote", None, None)
    ]


def test_reaction_deduplication_is_local_and_dms_are_ignored(cog):
    dm = context(None, 99)
    with pytest.raises(commands.NoPrivateMessage):
        cog.cog_check(dm)
    for message in (dm, context(1, 10), context(1, 11), context(2, 10)):
        message.content = "same words"
        message.jump_url = "example"
        reaction = SimpleNamespace(emoji="🏆", message=message)
        for _ in range(2):
            asyncio.run(cog.on_reaction_add(reaction, message.author))
        assert message.channel.send.await_count == (1 if message.guild else 0)
    assert cog.db.execute("SELECT COUNT(*) FROM quotes").fetchone() == (4,)


def test_formatted_quote_results_respect_message_size(cog):
    private = context(1, 10)
    for _ in range(5):
        asyncio.run(cog.addquote.callback(cog, private, text="Alex | " + "a" * 1999))
    private.send.reset_mock()
    asyncio.run(cog.listquotes.callback(cog, private))
    asyncio.run(cog.searchquote.callback(cog, private, keyword="a"))
    asyncio.run(cog.quote.callback(cog, private))
    assert all(len(call.args[0]) <= 2000 for call in private.send.await_args_list)
