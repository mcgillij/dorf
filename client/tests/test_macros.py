import asyncio
import logging
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from bot import macro
from bot.migrations import MACROS_MIGRATIONS, apply_migrations, migration_status


class Author:
    def __init__(self, user_id, name, mod=False):
        self.id = user_id
        self.name = name
        self.guild_permissions = SimpleNamespace(manage_messages=mod)

    def __str__(self):
        return self.name


class FakeBot:
    def __init__(self, *command_names):
        self.commands = {name.lower() for name in command_names}

    def get_command(self, name):
        return object() if name.lower() in self.commands else None


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    path = tmp_path / "macros.db"
    monkeypatch.setattr(macro, "MACRO_DB", path)
    return path


def make_cog(bot=None):
    return macro.MacroCog(bot)


def make_ctx(guild_id=1, author=None):
    author = author or Author(42, "Alex")
    return SimpleNamespace(
        guild=SimpleNamespace(id=guild_id),
        author=author,
        send=AsyncMock(),
    )


def make_message(guild_id, content, bot=False):
    return SimpleNamespace(
        guild=SimpleNamespace(id=guild_id),
        author=SimpleNamespace(bot=bot),
        content=content,
        channel=SimpleNamespace(send=AsyncMock()),
    )


def add(cog, ctx, name, response):
    asyncio.run(cog.addmacro.callback(cog, ctx, name, response=response))


def edit(cog, ctx, name, field=None, value=None):
    asyncio.run(
        cog.editmacro.callback(cog, ctx, name, field, value=value)
    )


def show(cog, ctx, name):
    asyncio.run(cog.showmacro.callback(cog, ctx, name))


def list_macros(cog, ctx):
    asyncio.run(cog.listmacros.callback(cog, ctx))


def invoke(cog, message):
    asyncio.run(cog.on_message(message))


def sent_text(ctx):
    return ctx.send.await_args.args[0]


def test_legacy_macros_table_upgrades_without_data_loss(db_path):
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute(
            "CREATE TABLE macros(id INTEGER PRIMARY KEY, guild_id INTEGER, "
            "name TEXT, response TEXT, created_by TEXT, UNIQUE(guild_id, name))"
        )
        db.execute(
            "INSERT INTO macros(guild_id, name, response, created_by) "
            "VALUES (1, 'old', 'old response', 'Alex')"
        )

    cog = make_cog()
    try:
        columns = {
            row[1] for row in cog.db.execute("PRAGMA table_info(macros)").fetchall()
        }
        assert {"creator_id", "description", "alias", "usage", "updated_at"} <= columns
        row = cog.db.execute(
            "SELECT guild_id, name, response, created_by, description, alias "
            "FROM macros WHERE name = 'old'"
        ).fetchone()
        assert tuple(row) == (1, "old", "old response", "Alex", None, None)
        versions = [
            row[0]
            for row in cog.db.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            ).fetchall()
        ]
        assert versions == [1, 2, 3]
    finally:
        cog.cog_unload()


def test_macros_migration_is_idempotent_and_keeps_checksums(tmp_path):
    path = tmp_path / "macros.db"
    with closing(sqlite3.connect(path)) as conn:
        apply_migrations(conn, MACROS_MIGRATIONS, "macros.db", path=path)
    status = migration_status(path, MACROS_MIGRATIONS, db_name="macros.db")
    assert status.up_to_date
    assert status.applied_count == len(MACROS_MIGRATIONS) == 3
    with closing(sqlite3.connect(path)) as conn:
        again = apply_migrations(conn, MACROS_MIGRATIONS, "macros.db", path=path)
    assert again.applied == ()
    assert again.already_applied == 3


def test_addmacro_validates_names_caps_and_collisions(db_path):
    cog = make_cog(FakeBot("ping"))
    ctx = make_ctx()
    try:
        add(cog, ctx, "Hi", "hello")
        assert cog.db.execute("SELECT name FROM macros").fetchone()[0] == "hi"

        add(cog, ctx, "x" * 51, "hello")
        assert "at most 50" in sent_text(ctx)

        add(cog, ctx, "bad name", "hello")
        assert "Macro names may only use" in sent_text(ctx)

        add(cog, ctx, "ping", "hello")
        assert "bot command" in sent_text(ctx)

        add(cog, ctx, "empty", "   ")
        assert "cannot be empty" in sent_text(ctx)

        add(cog, ctx, "big", "x" * 2001)
        assert "at most 2000" in sent_text(ctx)

        add(cog, ctx, "hi", "again")
        assert "already exists" in sent_text(ctx)
    finally:
        cog.cog_unload()


def test_showmacro_detail_chunks_and_prevents_pings(db_path):
    cog = make_cog()
    ctx = make_ctx()
    try:
        add(cog, ctx, "alpha", "y" * 2000)
        edit(cog, ctx, "alpha", "description", "A friendly macro")
        edit(cog, ctx, "alpha", "alias", "a1, a2")
        edit(cog, ctx, "alpha", "usage", "!alpha <target>")
        ctx.send.reset_mock()

        show(cog, ctx, "alpha")
        chunks = [call.args[0] for call in ctx.send.await_args_list]
        assert len(chunks) > 1
        assert all(len(chunk) <= 2000 for chunk in chunks)
        joined = "".join(chunks)
        assert "Macro `alpha`" in joined
        assert "A friendly macro" in joined
        assert "`a1`, `a2`" in joined
        assert "!alpha <target>" in joined
        assert "Creator: Alex" in joined
        assert "y" * 2000 in joined
        for call in ctx.send.await_args_list:
            mentions = call.kwargs["allowed_mentions"]
            assert isinstance(mentions, discord.AllowedMentions)
            assert not mentions.everyone and not mentions.users and not mentions.roles

        ctx.send.reset_mock()
        show(cog, ctx, "missing")
        assert "No such macro found" in sent_text(ctx)

        # Aliases can be inspected with showmacro too.
        ctx.send.reset_mock()
        show(cog, ctx, "a1")
        assert "Macro `alpha`" in "".join(
            call.args[0] for call in ctx.send.await_args_list
        )
    finally:
        cog.cog_unload()


def test_editmacro_permissions_caps_clearing_and_validation(db_path):
    cog = make_cog(FakeBot("ping"))
    owner = make_ctx(1, Author(42, "Alex"))
    other = make_ctx(1, Author(43, "Other"))
    mod = make_ctx(1, Author(44, "Mod", mod=True))
    try:
        add(cog, owner, "alpha", "hello")

        edit(cog, other, "alpha", "response", "nope")
        assert "only edit" in sent_text(other)
        assert cog.db.execute("SELECT response FROM macros").fetchone()[0] == "hello"

        edit(cog, owner, "alpha", "response", "updated")
        assert "Updated `response`" in sent_text(owner)
        edit(cog, owner, "alpha", "description", "A description")
        edit(cog, owner, "alpha", "alias", "a, b, a")
        edit(cog, owner, "alpha", "usage", "use it")
        row = cog.db.execute(
            "SELECT response, description, alias, usage, updated_at FROM macros"
        ).fetchone()
        assert tuple(row[:4]) == ("updated", "A description", "a,b", "use it")
        assert row[4]

        edit(cog, owner, "alpha", "description", "x" * 201)
        assert "Description must be at most 200" in sent_text(owner)
        edit(cog, owner, "alpha", "usage", "x" * 301)
        assert "Usage must be at most 300" in sent_text(owner)
        edit(cog, owner, "alpha", "response", "x" * 2001)
        assert "response must be at most 2000" in sent_text(owner)
        edit(cog, owner, "alpha", "response", "   ")
        assert "response cannot be empty" in sent_text(owner)
        edit(cog, owner, "alpha", "bogus", "x")
        assert "Unknown field" in sent_text(owner)
        edit(cog, owner, "alpha", "description")
        assert "Missing value" in sent_text(owner)

        edit(cog, owner, "alpha", "description", "-")
        edit(cog, mod, "alpha", "alias", "")
        edit(cog, owner, "alpha", "usage", "-")
        row = cog.db.execute(
            "SELECT description, alias, usage FROM macros"
        ).fetchone()
        assert tuple(row) == (None, None, None)

        # Without a field, editmacro shows current details.
        owner.send.reset_mock()
        edit(cog, owner, "alpha")
        assert "Macro `alpha`" in sent_text(owner)
    finally:
        cog.cog_unload()


def test_editmacro_alias_collision_rules_and_guild_scoping(db_path):
    cog = make_cog(FakeBot("ping"))
    ctx1 = make_ctx(1, Author(42, "Alex"))
    ctx2 = make_ctx(2, Author(43, "Other"))
    try:
        add(cog, ctx1, "alpha", "one")
        add(cog, ctx1, "beta", "two")
        edit(cog, ctx1, "alpha", "alias", "shared")

        edit(cog, ctx1, "beta", "alias", "shared")
        assert "already used by macro `alpha`" in sent_text(ctx1)
        edit(cog, ctx1, "beta", "alias", "alpha")
        assert "already the name of macro `alpha`" in sent_text(ctx1)
        edit(cog, ctx1, "beta", "alias", "ping")
        assert "bot command" in sent_text(ctx1)
        edit(cog, ctx1, "beta", "alias", "beta")
        assert "same as the macro name" in sent_text(ctx1)
        edit(cog, ctx1, "beta", "alias", "bad alias")
        assert "invalid" in sent_text(ctx1)
        edit(cog, ctx1, "beta", "alias", "a" * 50 + "," + "b" * 50)
        assert "at most 100" in sent_text(ctx1)

        # The same alias is fine in another guild.
        add(cog, ctx2, "alpha", "other guild")
        edit(cog, ctx2, "alpha", "alias", "shared")
        assert "Updated `alias`" in sent_text(ctx2)
    finally:
        cog.cog_unload()


def test_alias_invocation_precedence_and_duplicate_disable(db_path, caplog):
    cog = make_cog(FakeBot("ping"))
    ctx = make_ctx()
    try:
        add(cog, ctx, "hello", "hello response")
        edit(cog, ctx, "hello", "alias", "hi, hey")

        msg = make_message(1, "!hi")
        invoke(cog, msg)
        msg.channel.send.assert_awaited_once()
        assert msg.channel.send.await_args.args[0] == "hello response"

        msg = make_message(1, "!HEY")
        invoke(cog, msg)
        msg.channel.send.assert_awaited_once()

        # Real commands win over macro names and aliases.
        cog.bot.commands.add("hello")
        for content in ("!ping", "!hello"):
            msg = make_message(1, content)
            invoke(cog, msg)
            msg.channel.send.assert_not_awaited()

        # Bots and DMs are ignored.
        msg = make_message(1, "!hi", bot=True)
        invoke(cog, msg)
        msg.channel.send.assert_not_awaited()
        dm = make_message(1, "!hi")
        dm.guild = None
        invoke(cog, dm)
        dm.channel.send.assert_not_awaited()

        # Legacy/duplicate aliases are ambiguous, so they do not trigger.
        add(cog, ctx, "second", "second response")
        with cog.db:
            cog.db.execute(
                "UPDATE macros SET alias = 'hi' WHERE name = 'second'"
            )
        caplog.set_level(logging.WARNING, logger="bot.macro")
        msg = make_message(1, "!hi")
        invoke(cog, msg)
        msg.channel.send.assert_not_awaited()
        assert any("macro.alias.ambiguous" in record.message for record in caplog.records)

        # Exact macro names still win even if another row stores that alias.
        add(cog, ctx, "third", "third response")
        with cog.db:
            cog.db.execute(
                "UPDATE macros SET alias = 'second' WHERE name = 'third'"
            )
        msg = make_message(1, "!second")
        invoke(cog, msg)
        msg.channel.send.assert_awaited_once()
        assert msg.channel.send.await_args.args[0] == "second response"
    finally:
        cog.cog_unload()


def test_listmacros_and_guild_isolation(db_path):
    cog = make_cog()
    ctx1 = make_ctx(1, Author(42, "Alex"))
    ctx2 = make_ctx(2, Author(43, "Other"))
    try:
        list_macros(cog, ctx1)
        assert "No macros" in sent_text(ctx1)

        add(cog, ctx1, "alpha", "one")
        edit(cog, ctx1, "alpha", "description", "A long " + "x" * 80)
        edit(cog, ctx1, "alpha", "alias", "a1")
        ctx1.send.reset_mock()
        list_macros(cog, ctx1)
        text = "".join(call.args[0] for call in ctx1.send.await_args_list)
        assert "Available macros:" in text
        assert "`alpha`" in text
        assert "A long" in text
        assert "(aliases: `a1`)" in text
        assert "..." in text

        list_macros(cog, ctx2)
        assert "No macros" in sent_text(ctx2)
        show(cog, ctx2, "alpha")
        assert "No such macro found" in sent_text(ctx2)
        msg = make_message(2, "!alpha")
        invoke(cog, msg)
        msg.channel.send.assert_not_awaited()
        msg = make_message(2, "!a1")
        invoke(cog, msg)
        msg.channel.send.assert_not_awaited()
    finally:
        cog.cog_unload()
