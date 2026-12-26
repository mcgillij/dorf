import asyncio
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest
from discord.ext import commands

from bot import misc, quotes


def make_context(guild=1, channel=10, *, prefix="#", author_id=42):
    return SimpleNamespace(
        guild=SimpleNamespace(id=guild) if guild else None,
        channel=SimpleNamespace(id=channel, send=AsyncMock()),
        author=SimpleNamespace(
            id=author_id, display_name="Author", mention="<@42>", bot=False
        ),
        prefix=prefix,
        send=AsyncMock(),
    )


class FakeBot:
    def __init__(self, commands_list):
        self.commands = list(commands_list)
        self.help_command = None
        self.launch_time = None

    def get_command(self, name):
        for cmd in self.commands:
            if cmd.name == name or name in cmd.aliases:
                return cmd
        return None


def make_cog(namespace, name):
    return type(name, (commands.Cog,), {"__module__": namespace})()


def make_command(callback, *, name, aliases=(), cog=None):
    cmd = commands.Command(callback, name=name, aliases=list(aliases))
    if cog is not None:
        cmd.cog = cog
    return cmd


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


def build_help_cog():
    alpha = make_cog(__name__, "AlphaCog")
    beta = make_cog(__name__, "BetaCog")

    async def ping(ctx, target: str = "world"):
        """Ping latency.
        Example: `!ping`"""

    async def secret(ctx):
        """Admin secret command."""

    secret = commands.has_permissions(manage_messages=True)(secret)

    commands_list = [
        make_command(ping, name="ping", aliases=["p"], cog=alpha),
        make_command(secret, name="secret", cog=alpha),
    ]
    for index in range(1, 8):

        async def beta_command(ctx, index=index):
            """Beta command."""

        commands_list.append(
            make_command(beta_command, name=f"beta{index}", cog=beta)
        )
    return misc.MiscCog(FakeBot(commands_list))


def test_help_uses_prefix_categories_aliases_and_permissions():
    cog = build_help_cog()
    ctx = make_context()
    asyncio.run(cog.help.callback(cog, ctx))
    sent = [call.args[0] for call in ctx.send.await_args_list]
    assert all(len(chunk) <= 2000 for chunk in sent)
    text = "\n".join(sent)
    assert "Help - Page 1/2" in text
    assert "prefix `#`" in text
    assert "AlphaCog" in text
    assert "**#ping [target=world]**" in text
    assert "Ping latency." in text
    assert "#p" in text
    assert "manage_messages" in text
    assert "!ping" not in text  # details/examples only shown in command detail

    ctx.send.reset_mock()
    asyncio.run(cog.help.callback(cog, ctx, arg="2"))
    text = "\n".join(call.args[0] for call in ctx.send.await_args_list)
    assert "Help - Page 2/2" in text
    assert "#beta7" in text

    ctx.send.reset_mock()
    asyncio.run(cog.help.callback(cog, ctx, arg="99"))
    assert "does not exist" in ctx.send.await_args.args[0]

    assert "list" in cog.help.aliases and "commands" in cog.help.aliases


def test_help_command_detail_includes_docstring_examples_and_chunks():
    cog = build_help_cog()
    ctx = make_context()
    asyncio.run(cog.help.callback(cog, ctx, arg="ping"))
    text = "\n".join(call.args[0] for call in ctx.send.await_args_list)
    assert "**#ping [target=world]**" in text
    assert "Example: `!ping`" in text

    ctx.send.reset_mock()
    asyncio.run(cog.help.callback(cog, ctx, arg="p"))
    assert "Example: `!ping`" in "\n".join(
        call.args[0] for call in ctx.send.await_args_list
    )

    async def long_help(ctx):
        """Start of a long docstring."""

    long_help.__doc__ = "Start of a long docstring.\n" + ("detail " * 600)
    description = commands.Command(long_help, name="longcmd")
    cog = misc.MiscCog(FakeBot([description]))
    ctx.send.reset_mock()
    asyncio.run(cog.help.callback(cog, ctx, arg="longcmd"))
    sent = [call.args[0] for call in ctx.send.await_args_list]
    assert len(sent) > 1
    assert all(len(chunk) <= 2000 for chunk in sent)
    assert "Start of a long docstring." in sent[0]


def test_help_replaces_default_help_command_on_bot():
    bot = commands.Bot(command_prefix="#", intents=discord.Intents.none())
    assert bot.get_command("help") is not None
    cog = misc.MiscCog(bot)
    asyncio.run(bot.add_cog(cog))
    assert bot.get_command("help") is cog.help


@pytest.fixture
def quote_cog(tmp_path, monkeypatch):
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


def test_pin_unpin_and_pinned_filters_are_channel_scoped(quote_cog):
    cog = quote_cog
    private = make_context(1, 10)
    other_channel = make_context(1, 11)
    other_guild = make_context(2, 10)

    asyncio.run(cog.addquote.callback(cog, private, text="Alex | pinned one"))
    asyncio.run(cog.addquote.callback(cog, private, text="Alex | normal one"))

    for cmd in (cog.pinquote, cog.unpinquote, cog.deletequote):
        assert _required_permissions(cmd).get("manage_messages") is True

    asyncio.run(cog.pinquote.callback(cog, private, 2))
    assert "pinned" in private.send.await_args.args[0]
    assert cog.db.execute("SELECT pinned FROM quotes WHERE id = 2").fetchone() == (1,)

    for ctx in (other_channel, other_guild):
        asyncio.run(cog.pinquote.callback(cog, ctx, 2))
        assert ctx.send.await_args.args[0] == "Quote not found!"
        asyncio.run(cog.unpinquote.callback(cog, ctx, 2))
        assert ctx.send.await_args.args[0] == "Quote not found!"
        asyncio.run(cog.pinquote.callback(cog, ctx, 1))
        assert ctx.send.await_args.args[0] == "Quote not found!"
    assert cog.db.execute("SELECT pinned FROM quotes WHERE id = 2").fetchone() == (1,)

    private.send.reset_mock()
    asyncio.run(cog.quote.callback(cog, private, "pinned"))
    text = "\n".join(call.args[0] for call in private.send.await_args_list)
    assert "pinned one" in text and "normal one" not in text
    assert "pinned" in text

    private.send.reset_mock()
    asyncio.run(cog.listquotes.callback(cog, private))
    text = "\n".join(call.args[0] for call in private.send.await_args_list)
    assert "Page 1/1" in text and "2 total" in text
    assert "pinned one" in text and "pinned" in text

    private.send.reset_mock()
    asyncio.run(cog.listquotes.callback(cog, private, page="pinned"))
    text = "\n".join(call.args[0] for call in private.send.await_args_list)
    assert "pinned only" in text
    assert "pinned one" in text and "normal one" not in text

    private.send.reset_mock()
    asyncio.run(cog.searchquote.callback(cog, private, keyword="one"))
    text = "\n".join(call.args[0] for call in private.send.await_args_list)
    assert "pinned one" in text and "normal one" in text
    assert "2 matching quote(s)." in text
    assert "pinned" in text

    asyncio.run(cog.unpinquote.callback(cog, private, 2))
    assert "unpinned" in private.send.await_args.args[0]
    private.send.reset_mock()
    asyncio.run(cog.quote.callback(cog, private, "pinned"))
    assert private.send.await_args.args[0] == "Quote not found!"


def test_quote_list_pagination_and_long_search_are_chunked(quote_cog):
    cog = quote_cog
    private = make_context(1, 10)
    for index in range(7):
        asyncio.run(
            cog.addquote.callback(
                cog, private, text=f"User | long{index} " + ("z" * 700)
            )
        )

    private.send.reset_mock()
    asyncio.run(cog.listquotes.callback(cog, private, page="1"))
    sent = [call.args[0] for call in private.send.await_args_list]
    assert all(len(chunk) <= 2000 for chunk in sent)
    text = "\n".join(sent)
    assert "Page 1/2" in text and "7 total" in text

    private.send.reset_mock()
    asyncio.run(cog.listquotes.callback(cog, private, page="2"))
    text = "\n".join(call.args[0] for call in private.send.await_args_list)
    assert "Page 2/2" in text

    private.send.reset_mock()
    asyncio.run(cog.listquotes.callback(cog, private, page="99"))
    assert "No quotes found on that page" in private.send.await_args.args[0]

    private.send.reset_mock()
    asyncio.run(cog.searchquote.callback(cog, private, keyword="long"))
    sent = [call.args[0] for call in private.send.await_args_list]
    assert len(sent) > 1
    assert all(len(chunk) <= 2000 for chunk in sent)
    assert "7 matching quote(s)." in "\n".join(sent)


def test_deletequote_requires_confirmation_and_cancel_keeps_quote(quote_cog):
    cog = quote_cog
    private = make_context(1, 10)
    asyncio.run(cog.addquote.callback(cog, private, text="Alex | delete me"))

    # Out-of-scope delete never creates a confirmation prompt.
    other = make_context(1, 11)
    asyncio.run(cog.deletequote.callback(cog, other, 2))
    assert other.send.await_args.args[0] == "Quote not found!"
    assert not other.send.await_args.kwargs

    private.send.reset_mock()
    asyncio.run(cog.deletequote.callback(cog, private, 2))
    prompt = private.send.await_args
    view = prompt.kwargs["view"]
    assert "Delete quote #2?" in prompt.args[0]
    assert cog.db.execute("SELECT COUNT(*) FROM quotes WHERE id = 2").fetchone() == (1,)

    interaction = SimpleNamespace(
        user=private.author,
        response=SimpleNamespace(
            edit_message=AsyncMock(), send_message=AsyncMock()
        ),
    )
    cancel = next(child for child in view.children if child.label == "Cancel")
    asyncio.run(cancel.callback(interaction))
    assert "cancelled" in interaction.response.edit_message.await_args.kwargs["content"]
    assert cog.db.execute("SELECT COUNT(*) FROM quotes WHERE id = 2").fetchone() == (1,)

    # Another user cannot confirm the original requester's prompt.
    interaction_other = SimpleNamespace(
        user=SimpleNamespace(id=999),
        response=SimpleNamespace(
            edit_message=AsyncMock(), send_message=AsyncMock()
        ),
    )
    confirm = next(child for child in view.children if child.label == "Confirm")
    assert asyncio.run(view.interaction_check(interaction_other)) is False
    assert interaction_other.response.send_message.await_args.kwargs["ephemeral"] is True

    private.send.reset_mock()
    asyncio.run(cog.deletequote.callback(cog, private, 2))
    view = private.send.await_args.kwargs["view"]
    confirm = next(child for child in view.children if child.label == "Confirm")
    interaction = SimpleNamespace(
        user=private.author,
        response=SimpleNamespace(
            edit_message=AsyncMock(), send_message=AsyncMock()
        ),
    )
    asyncio.run(confirm.callback(interaction))
    content = interaction.response.edit_message.await_args.kwargs["content"]
    assert "Quote #2 deleted" in content
    assert cog.db.execute("SELECT COUNT(*) FROM quotes WHERE id = 2").fetchone() == (0,)
    assert cog.db.execute(
        "SELECT quote_text, guild_id, channel_id FROM quotes"
    ).fetchall() == [("old private quote", None, None)]
