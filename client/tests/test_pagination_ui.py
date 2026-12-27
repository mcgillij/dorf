import asyncio
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot import emoji, faction, leveling, macro, quotes
from bot.ui import ConfirmView, PaginatedView, send_confirmation


def make_interaction(user_id=42, *, edit_message=None, send_message=None):
    return SimpleNamespace(
        user=SimpleNamespace(id=user_id),
        response=SimpleNamespace(
            edit_message=edit_message or AsyncMock(),
            send_message=send_message or AsyncMock(),
        ),
    )


def button(view, text):
    return next(child for child in view.children if text in child.label)


def sent_content(send_mock):
    return send_mock.await_args.args[0]


def test_paginated_view_navigation_boundaries_and_invoker_check():
    view = PaginatedView(42, pages=["one", "two", "three"])
    target = SimpleNamespace(
        send=AsyncMock(
            return_value=SimpleNamespace(edit=AsyncMock(), delete=AsyncMock())
        )
    )
    asyncio.run(view.send(target))
    target.send.assert_awaited_once()
    assert target.send.await_args.args[0] == "one"
    assert target.send.await_args.kwargs["view"] is view
    assert button(view, "Page").label == "Page 1/3"
    assert button(view, "Prev").disabled is True
    assert button(view, "Next").disabled is False

    other = make_interaction(999)
    assert asyncio.run(view.interaction_check(other)) is False
    assert other.response.send_message.await_args.kwargs["ephemeral"] is True
    assert asyncio.run(view.interaction_check(make_interaction(42))) is True

    interaction = make_interaction(42)
    asyncio.run(button(view, "Next").callback(interaction))
    assert interaction.response.edit_message.await_args.kwargs["content"] == "two"
    assert interaction.response.edit_message.await_args.kwargs["view"] is view
    assert button(view, "Page").label == "Page 2/3"
    assert button(view, "Prev").disabled is False
    assert button(view, "Next").disabled is False

    asyncio.run(button(view, "Next").callback(interaction))
    assert button(view, "Page").label == "Page 3/3"
    assert button(view, "Next").disabled is True
    edits = interaction.response.edit_message.await_count
    asyncio.run(button(view, "Next").callback(interaction))
    assert view.page_number == 3
    assert interaction.response.edit_message.await_count == edits

    asyncio.run(button(view, "Prev").callback(interaction))
    assert button(view, "Page").label == "Page 2/3"
    assert interaction.response.edit_message.await_args.kwargs["content"] == "two"


def test_paginated_view_accepts_async_renderer_and_splits_long_pages():
    calls = []

    async def render(index):
        calls.append(index)
        return "x" * 2500 if index == 0 else "short page two"

    messages = [
        SimpleNamespace(edit=AsyncMock(), delete=AsyncMock()),
        SimpleNamespace(edit=AsyncMock(), delete=AsyncMock()),
    ]
    target = SimpleNamespace(send=AsyncMock(side_effect=messages))
    view = PaginatedView(42, render_page=render, total_pages=2)
    asyncio.run(view.send(target))
    assert calls == [0]
    assert target.send.await_count == 2
    assert all(len(call.args[0]) <= 2000 for call in target.send.await_args_list)
    assert target.send.await_args_list[0].kwargs["view"] is view

    interaction = make_interaction(42)
    asyncio.run(button(view, "Next").callback(interaction))
    assert calls == [0, 1]
    assert interaction.response.edit_message.await_args.kwargs["content"] == (
        "short page two"
    )
    messages[1].delete.assert_awaited_once()


def test_paginated_view_timeout_disables_and_safely_edits():
    view = PaginatedView(42, pages=["one", "two"])
    message = SimpleNamespace(edit=AsyncMock(side_effect=RuntimeError("gone")))
    view.message = message
    asyncio.run(view.on_timeout())
    assert all(child.disabled for child in view.children)
    message.edit.assert_awaited_once_with(view=view)

    view = PaginatedView(42, pages=["one", "two"])
    message = SimpleNamespace(edit=AsyncMock())
    view.message = message
    asyncio.run(view.on_timeout())
    assert all(child.disabled for child in view.children)
    message.edit.assert_awaited_once_with(view=view)


def test_confirm_view_confirm_cancel_invoker_and_timeout():
    target = SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(edit=AsyncMock())))
    confirmed = []
    view = ConfirmView(
        42,
        on_confirm=lambda interaction: confirmed.append(interaction) or "Done!",
        cancel_message="Cancelled.",
    )
    message = asyncio.run(send_confirmation(target, "Delete it?", view))
    assert view.message is message

    other = make_interaction(999)
    assert asyncio.run(view.interaction_check(other)) is False
    assert other.response.send_message.await_args.kwargs["ephemeral"] is True

    cancel_interaction = make_interaction(42)
    asyncio.run(button(view, "Cancel").callback(cancel_interaction))
    assert cancel_interaction.response.edit_message.await_args.kwargs["content"] == (
        "Cancelled."
    )
    assert view.value is False
    assert not confirmed
    assert all(child.disabled for child in view.children)

    view = ConfirmView(
        42,
        on_confirm=lambda interaction: confirmed.append(interaction) or "Done!",
    )
    confirm_interaction = make_interaction(42)
    asyncio.run(button(view, "Confirm").callback(confirm_interaction))
    assert len(confirmed) == 1
    assert confirm_interaction.response.edit_message.await_args.kwargs["content"] == (
        "Done!"
    )
    assert view.value is True
    assert all(child.disabled for child in view.children)

    timeout_view = ConfirmView(42, on_confirm=lambda interaction: "unused")
    timeout_view.message = SimpleNamespace(edit=AsyncMock(side_effect=RuntimeError))
    asyncio.run(timeout_view.on_timeout())
    assert all(child.disabled for child in timeout_view.children)


@pytest.fixture
def leveling_cog(tmp_path, monkeypatch):
    monkeypatch.setattr(leveling, "XP_DB", tmp_path / "xp.db")
    cog = leveling.Leveling(None)
    with closing(leveling.open_db(leveling.XP_DB)) as db, db:
        db.executemany(
            "INSERT INTO user_xp(user_id, xp, level, prestige) VALUES (?, ?, 1, 0)",
            [(user_id, user_id * 10) for user_id in range(1, 16)],
        )
    return cog


def test_leveling_leaderboard_paginates_before_resolving_and_shares_full_total(
    leveling_cog,
):
    cog = leveling_cog
    members = {
        user_id: SimpleNamespace(id=user_id, display_name=f"user{user_id}")
        for user_id in range(1, 16)
    }
    guild = SimpleNamespace(
        id=1, get_member=Mock(side_effect=lambda uid: members.get(uid))
    )
    ctx = SimpleNamespace(
        guild=guild,
        author=members[15],
        send=AsyncMock(),
    )
    asyncio.run(cog.leaderboard.callback(cog, ctx))
    assert guild.get_member.call_count == 10
    first_messages = ctx.send.await_args_list
    assert len(first_messages) == 1
    embed = first_messages[0].kwargs["embed"]
    view = first_messages[0].kwargs["view"]
    assert "Page 1/2" in embed.footer.text
    assert button(view, "Page").label == "Page 1/2"
    assert button(view, "Prev").disabled is True
    assert "12.5% of server XP" in embed.description  # user15: 150 / 1200
    assert "**1. user15**" in embed.description

    interaction = make_interaction(ctx.author.id)
    asyncio.run(button(view, "Next").callback(interaction))
    assert guild.get_member.call_count == 15  # 10 on page 1 + 5 on page 2
    edited_embed = interaction.response.edit_message.await_args.kwargs["embed"]
    assert "Page 2/2" in edited_embed.footer.text
    assert "**11. user5**" in edited_embed.description
    assert "Page 2/2" in button(view, "Page").label
    assert button(view, "Next").disabled is True

    # Prefix page argument renders that page directly with a bounded lookup.
    ctx.send.reset_mock()
    guild.get_member.reset_mock()
    asyncio.run(cog.leaderboard.callback(cog, ctx, 2))
    assert guild.get_member.call_count == 5
    embed = ctx.send.await_args.kwargs["embed"]
    assert "Page 2/2" in embed.footer.text
    assert "**15. user1**" in embed.description

    # Rank reports the same full-server XP denominator.
    ctx.send.reset_mock()
    asyncio.run(cog.rank.callback(cog, ctx, members[15]))
    text = sent_content(ctx.send)
    assert "#1" in text and "out of 15" in text
    assert "12.5% of server XP" in text


@pytest.fixture
def emoji_cog(tmp_path, monkeypatch):
    monkeypatch.setattr(emoji, "EMOJI_DB", tmp_path / "emojis.db")
    return emoji.EmojiUsageCog(None)


def test_emojistats_paginates_and_uses_full_user_total(emoji_cog):
    cog = emoji_cog
    emojis = [chr(0x1F600 + offset) for offset in range(12)]
    with closing(emoji.open_db(emoji.EMOJI_DB)) as db, db:
        db.executemany(
            "INSERT INTO emoji_usage(user_id, emoji, usage_count) VALUES (1, ?, ?)",
            [(item, 12 - index) for index, item in enumerate(emojis)],
        )
    author = SimpleNamespace(id=1, display_name="Alex")
    ctx = SimpleNamespace(author=author, guild=None, send=AsyncMock())
    asyncio.run(cog.emojistats.callback(cog, ctx))
    view = ctx.send.await_args.kwargs["view"]
    content = sent_content(ctx.send)
    assert "Page 1/2" in content
    assert "15.4% of your usage" in content  # 12 / 78
    assert button(view, "Page").label == "Page 1/2"

    interaction = make_interaction(1)
    asyncio.run(button(view, "Next").callback(interaction))
    page_two = interaction.response.edit_message.await_args.kwargs["content"]
    assert "Page 2/2" in page_two
    # Page two's counts still divide by the full 78-use denominator.
    assert "2.6% of your usage" in page_two  # 2 / 78
    assert "1.3% of your usage" in page_two  # 1 / 78


def test_emoji_leaderboard_paginates_and_uses_server_wide_total(emoji_cog):
    cog = emoji_cog
    with closing(emoji.open_db(emoji.EMOJI_DB)) as db, db:
        db.execute(
            "INSERT INTO emoji_usage(user_id, emoji, usage_count) VALUES (1, '👍', 100)"
        )
        db.executemany(
            "INSERT INTO emoji_usage(user_id, emoji, usage_count) VALUES (?, '🐕', 1)",
            [(user_id,) for user_id in range(2, 31)],
        )
    guild = Mock()
    guild.get_member.side_effect = lambda uid: SimpleNamespace(
        display_name=f"user{uid}"
    )
    ctx = SimpleNamespace(guild=guild, send=AsyncMock())
    asyncio.run(cog.emoji_leaderboard.callback(cog, ctx))
    assert guild.get_member.call_count == 25
    view = ctx.send.await_args.kwargs["view"]
    embed = ctx.send.await_args.kwargs["embed"]
    assert button(view, "Page").label == "Page 1/3"
    assert "77.5%" in embed.description  # 100 / 129 across all users
    assert "**user1** - 100 uses" in embed.description
    assert all(child.label for child in view.children)

    interaction = make_interaction(42)
    asyncio.run(button(view, "Next").callback(interaction))
    edited = interaction.response.edit_message.await_args.kwargs["embed"]
    assert "Page 2/3" in edited.footer.text
    assert "`#11`" in edited.description
    assert guild.get_member.call_count == 25


@pytest.fixture
def faction_cog(tmp_path, monkeypatch):
    monkeypatch.setattr(faction, "FACTION_DB", tmp_path / "faction.db")
    monkeypatch.setattr(faction.tasks.Loop, "start", Mock())
    bot = SimpleNamespace(
        get_channel=Mock(return_value=None),
        get_user=Mock(return_value=SimpleNamespace(display_name="Member")),
        fetch_user=AsyncMock(),
    )
    cog = faction.FactionCog(bot)
    with closing(faction.open_db(faction.FACTION_DB)) as db, db:
        db.execute(
            "INSERT INTO faction_scores(faction_id, emoji, usage_count) "
            "VALUES (1, '🐺', 75)"
        )
        db.execute(
            "INSERT INTO faction_scores(faction_id, emoji, usage_count) "
            "VALUES (2, '🐕', 25)"
        )
        db.executemany(
            "INSERT INTO user_factions(user_id, faction_id) VALUES (?, 1)",
            [(user_id,) for user_id in range(1, 26)],
        )
        db.executemany(
            "INSERT INTO user_factions(user_id, faction_id) VALUES (?, 2)",
            [(user_id,) for user_id in range(101, 106)],
        )
    return cog


def test_faction_leaderboard_paginates_members_and_full_score_share(faction_cog):
    cog = faction_cog
    ctx = SimpleNamespace(send=AsyncMock())
    asyncio.run(cog.factionleaderboard.callback(cog, ctx))
    assert cog.bot.get_user.call_count == 25  # 20 from faction 1 + 5 from faction 2
    view = ctx.send.await_args.kwargs["view"]
    embed = ctx.send.await_args.kwargs["embed"]
    assert button(view, "Page").label == "Page 1/2"
    assert "75.0% of total" in embed.fields[0].value
    assert "Members (25), page 1/2" in embed.fields[0].value
    assert "25.0% of total" in embed.fields[1].value

    interaction = make_interaction(42)
    asyncio.run(button(view, "Next").callback(interaction))
    assert cog.bot.get_user.call_count == 30  # only 5 remaining on page 2
    edited = interaction.response.edit_message.await_args.kwargs["embed"]
    assert "Members (25), page 2/2" in edited.fields[0].value
    assert "Page 2/2" in edited.footer.text


def test_factioninfo_paginates_members_and_shows_full_score_share(faction_cog):
    cog = faction_cog
    members = {}
    for user_id in range(1, 26):
        members[user_id] = SimpleNamespace(
            id=user_id, display_name=f"member{user_id}"
        )
    guild = SimpleNamespace(
        id=1, get_member=Mock(side_effect=lambda uid: members.get(uid))
    )
    ctx = SimpleNamespace(
        author=SimpleNamespace(id=1),
        guild=guild,
        send=AsyncMock(),
    )
    asyncio.run(cog.factioninfo.callback(cog, ctx))
    assert guild.get_member.call_count == 20
    view = ctx.send.await_args.kwargs["view"]
    embed = ctx.send.await_args.kwargs["embed"]
    assert button(view, "Page").label == "Page 1/2"
    field_names = {field.name: field.value for field in embed.fields}
    assert field_names["👥 Member List (Page 1/2)"]
    assert field_names["📊 Share of Total"] == "75.0%"

    interaction = make_interaction(1)
    asyncio.run(button(view, "Next").callback(interaction))
    assert guild.get_member.call_count == 25
    edited = interaction.response.edit_message.await_args.kwargs["embed"]
    names = {field.name: field.value for field in edited.fields}
    assert "👥 Member List (Page 2/2)" in names


class MacroAuthor:
    def __init__(self, user_id, name, mod=False):
        self.id = user_id
        self.name = name
        self.guild_permissions = SimpleNamespace(manage_messages=mod)

    def __str__(self):
        return self.name


@pytest.fixture
def macro_cog(tmp_path, monkeypatch):
    monkeypatch.setattr(macro, "MACRO_DB", tmp_path / "macros.db")
    return macro.MacroCog(None)


def test_macro_list_paginates_chunks_and_preserves_details(macro_cog):
    cog = macro_cog
    ctx = SimpleNamespace(
        guild=SimpleNamespace(id=1),
        author=MacroAuthor(42, "Alex"),
        send=AsyncMock(),
    )
    for index in range(12):
        name = f"macro_{index:02d}"
        asyncio.run(cog.addmacro.callback(cog, ctx, name, response="response"))
        aliases = ",".join(f"alias{index:02d}{n:02d}" for n in range(10))
        asyncio.run(
            cog.editmacro.callback(
                cog, ctx, name, "description", value="A description " + "x" * 60
            )
        )
        asyncio.run(cog.editmacro.callback(cog, ctx, name, "alias", value=aliases))
    ctx.send.reset_mock()
    asyncio.run(cog.listmacros.callback(cog, ctx))
    chunks = [call.args[0] for call in ctx.send.await_args_list]
    assert all(len(chunk) <= 2000 for chunk in chunks)
    joined = "".join(chunks)
    assert "Available macros:" in joined
    assert "Page 1/2" in joined
    assert "macro_00" in joined and "macro_09" in joined
    assert "macro_10" not in joined
    assert "macro_11" not in joined
    assert "A description" in joined
    assert "(aliases: `alias0000`" in joined
    view = next(
        call.kwargs["view"]
        for call in ctx.send.await_args_list
        if "view" in call.kwargs
    )
    assert button(view, "Page").label == "Page 1/2"

    interaction = make_interaction(42)
    asyncio.run(button(view, "Next").callback(interaction))
    page_two = interaction.response.edit_message.await_args.kwargs["content"]
    assert "Page 2/2" in page_two
    assert "macro_10" in page_two and "macro_11" in page_two


def test_delmacro_requires_invoker_confirmation_and_preserves_ownership(macro_cog):
    cog = macro_cog
    owner = MacroAuthor(42, "Alex")
    ctx = SimpleNamespace(
        guild=SimpleNamespace(id=1), author=owner, send=AsyncMock()
    )
    asyncio.run(cog.addmacro.callback(cog, ctx, "alpha", response="hello"))

    other_ctx = SimpleNamespace(
        guild=SimpleNamespace(id=1),
        author=MacroAuthor(43, "Other"),
        send=AsyncMock(),
    )
    asyncio.run(cog.delmacro.callback(cog, other_ctx, "alpha"))
    assert "only delete" in sent_content(other_ctx.send)
    assert "view" not in other_ctx.send.await_args.kwargs

    ctx.send.reset_mock()
    asyncio.run(cog.delmacro.callback(cog, ctx, "alpha"))
    prompt = ctx.send.await_args
    view = prompt.kwargs["view"]
    assert "Delete macro `alpha`?" in prompt.args[0]
    assert cog.db.execute("SELECT COUNT(*) FROM macros").fetchone()[0] == 1

    denied = make_interaction(999)
    assert asyncio.run(view.interaction_check(denied)) is False
    assert denied.response.send_message.await_args.kwargs["ephemeral"] is True

    cancel_interaction = make_interaction(42)
    asyncio.run(button(view, "Cancel").callback(cancel_interaction))
    assert "cancelled" in cancel_interaction.response.edit_message.await_args.kwargs[
        "content"
    ]
    assert cog.db.execute("SELECT COUNT(*) FROM macros").fetchone()[0] == 1

    ctx.send.reset_mock()
    asyncio.run(cog.delmacro.callback(cog, ctx, "alpha"))
    view = ctx.send.await_args.kwargs["view"]
    confirm_interaction = make_interaction(42)
    asyncio.run(button(view, "Confirm").callback(confirm_interaction))
    assert "deleted" in confirm_interaction.response.edit_message.await_args.kwargs[
        "content"
    ]
    assert cog.db.execute("SELECT COUNT(*) FROM macros").fetchone()[0] == 0


@pytest.fixture
def quote_cog(tmp_path, monkeypatch):
    monkeypatch.setattr(quotes, "QUOTE_DB", tmp_path / "quotes.db")
    with closing(sqlite3.connect(quotes.QUOTE_DB)) as db, db:
        db.execute("""
            CREATE TABLE quotes (
                id INTEGER PRIMARY KEY, author TEXT, quote_text TEXT, source TEXT,
                added_by TEXT
            )
        """)
    cog = quotes.QuoteCog(None)
    yield cog
    cog.cog_unload()


def test_quote_list_and_search_paginate_with_buttons(quote_cog):
    cog = quote_cog
    ctx = SimpleNamespace(
        guild=SimpleNamespace(id=1),
        channel=SimpleNamespace(id=10),
        author=SimpleNamespace(id=42, display_name="Author"),
        send=AsyncMock(),
    )
    for index in range(12):
        asyncio.run(
            cog.addquote.callback(cog, ctx, text=f"Author | match quote {index:02d}")
        )

    ctx.send.reset_mock()
    asyncio.run(cog.listquotes.callback(cog, ctx, page="1"))
    view = ctx.send.await_args.kwargs["view"]
    assert "Page 1/3" in sent_content(ctx.send)
    assert button(view, "Page").label == "Page 1/3"
    interaction = make_interaction(42)
    asyncio.run(button(view, "Next").callback(interaction))
    assert "Page 2/3" in interaction.response.edit_message.await_args.kwargs["content"]

    ctx.send.reset_mock()
    asyncio.run(cog.searchquote.callback(cog, ctx, keyword="match"))
    view = ctx.send.await_args.kwargs["view"]
    content = sent_content(ctx.send)
    assert "Page 1/2" in content
    assert "12 matching quote(s)." in content
    assert button(view, "Page").label == "Page 1/2"
    interaction = make_interaction(42)
    asyncio.run(button(view, "Next").callback(interaction))
    page_two = interaction.response.edit_message.await_args.kwargs["content"]
    assert "Page 2/2" in page_two
    assert "match quote 11" in page_two
    assert "match quote 00" not in page_two
