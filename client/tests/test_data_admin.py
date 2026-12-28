"""Tests for the Discord data administration cog."""

import asyncio
import json
import logging
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from discord.ext import commands

from bot import config, data_admin as core, data_admin_cog


def _button(view, label):
    return next(child for child in view.children if label in child.label)


def _interaction(user_id=42):
    return SimpleNamespace(
        user=SimpleNamespace(id=user_id),
        response=SimpleNamespace(
            edit_message=AsyncMock(),
            send_message=AsyncMock(),
        ),
    )


class FakeAttachment:
    def __init__(self, content, filename="export.json", size=None):
        self.content = content
        self.filename = filename
        self.size = len(content) if size is None else size

    async def read(self):
        return self.content


def make_ctx(
    *,
    user_id=42,
    guild_id=1,
    manage_guild=True,
    prefix="!",
    attachments=(),
    display_name="Admin",
    dm_send=None,
):
    author = SimpleNamespace(
        id=user_id,
        display_name=display_name,
        name=display_name,
        mention=f"<@{user_id}>",
        guild_permissions=SimpleNamespace(manage_guild=manage_guild),
    )
    if dm_send is not None:
        author.send = dm_send
    else:
        author.send = AsyncMock()
    guild = SimpleNamespace(id=guild_id, name="Test Guild") if guild_id is not None else None
    message = SimpleNamespace(attachments=list(attachments))
    return SimpleNamespace(
        guild=guild,
        author=author,
        prefix=prefix,
        message=message,
        send=AsyncMock(return_value=SimpleNamespace(edit=AsyncMock())),
    )


def sent_text(ctx):
    return "\n".join(
        call.args[0]
        for call in ctx.send.await_args_list
        if call.args and isinstance(call.args[0], str)
    )


def add_row(payload, scope, table, values):
    entry = payload["datasets"][scope]["tables"][table]
    columns = entry["columns"]
    assert set(values) <= set(columns)
    entry["rows"].append([values.get(column) for column in columns])


def sample_payload(client_dir):
    payload = core.export_data(client_dir, "all", source="test")
    add_row(payload, "xp", "user_xp", {
        "user_id": 1, "xp": 100, "level": 2, "prestige": 0, "last_message_ts": 100.0,
    })
    add_row(payload, "xp", "user_xp", {
        "user_id": 2, "xp": 50, "level": 1, "prestige": 0, "last_message_ts": 90.0,
    })
    add_row(payload, "emoji", "emoji_usage", {
        "id": 1, "user_id": 1, "emoji": "👍", "usage_count": 2, "last_used": None,
    })
    add_row(payload, "emoji", "emoji_daily", {
        "emoji": "👍", "day": "2026-01-01", "usage_count": 2,
    })
    add_row(payload, "emoji", "emoji_daily_user", {
        "user_id": 1, "emoji": "👍", "day": "2026-01-01", "usage_count": 2,
    })
    add_row(payload, "factions", "factions", {
        "id": 1, "name": "Atiyas", "symbol": "🐺", "color": "#FFA500",
    })
    add_row(payload, "factions", "user_factions", {
        "user_id": 1, "faction_id": 1, "joined_at": "2026-01-01",
    })
    add_row(payload, "factions", "faction_scores", {
        "faction_id": 1, "emoji": "🐺", "usage_count": 5, "last_used": "2026-01-01",
    })
    add_row(payload, "factions", "war_history", {
        "id": 1, "ended_at": "2026-01-02", "faction_id": 1, "emoji": "🐺",
        "usage_count": 5, "war_match_id": 1,
    })
    add_row(payload, "factions", "war_state", {
        "id": 1, "started_at": "2026-01-01", "warning_24h_sent": 0,
        "warning_12h_sent": 0, "warning_1h_sent": 0, "ends_at": None,
    })
    add_row(payload, "factions", "war_announcements", {
        "started_at": "2026-01-01", "message": "war",
    })
    add_row(payload, "factions", "war_matches", {
        "id": 1, "started_at": "2026-01-01", "ended_at": "2026-01-08",
        "end_reason": "expired", "winner_faction_id": 1, "winner_name": "Atiyas",
        "winner_symbol": "🐺", "scores_json": "[]",
    })
    add_row(payload, "factions", "faction_optouts", {
        "user_id": 9, "opted_out_at": "2026-01-03",
    })
    add_row(payload, "quotes", "quotes", {
        "id": 1, "author": "Alice", "quote_text": "secret one", "added_by": "Bob",
        "added_at": "2026-01-01", "source": "chan", "pinned": 0,
        "guild_id": 1, "channel_id": 10,
    })
    add_row(payload, "quotes", "quotes", {
        "id": 2, "author": "Alice", "quote_text": "secret two", "added_by": "Bob",
        "added_at": "2026-01-01", "source": "chan", "pinned": 0,
        "guild_id": 1, "channel_id": 10,
    })
    add_row(payload, "quotes", "quotes", {
        "id": 3, "author": "Carol", "quote_text": "other guild", "added_by": "Dan",
        "added_at": "2026-01-01", "source": "chan", "pinned": 0,
        "guild_id": 2, "channel_id": 20,
    })
    add_row(payload, "quotes", "quotes", {
        "id": 4, "author": "Legacy", "quote_text": "unscoped", "added_by": "Old",
        "added_at": "2025-01-01", "source": None, "pinned": 0,
        "guild_id": None, "channel_id": None,
    })
    add_row(payload, "macros", "macros", {
        "id": 1, "guild_id": 1, "name": "hi", "response": "secret response",
        "created_by": "Alice", "creator_id": 1, "description": None,
        "alias": None, "usage": None, "updated_at": None,
    })
    add_row(payload, "macros", "macros", {
        "id": 2, "guild_id": 2, "name": "bye", "response": "goodbye",
        "created_by": "Carol", "creator_id": 3, "description": None,
        "alias": None, "usage": None, "updated_at": None,
    })
    add_row(payload, "macros", "macros", {
        "id": 3, "guild_id": None, "name": "legacy", "response": "old",
        "created_by": "Old", "creator_id": None, "description": None,
        "alias": None, "usage": None, "updated_at": None,
    })
    return payload


def rows(path, query, params=()):
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(query, params).fetchall()


@pytest.fixture
def admin_env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "GUILD_ID", "1")
    monkeypatch.setattr(config, "OWNER_DISCORD_ID", "")
    client_dir = tmp_path / "client"
    client_dir.mkdir()
    backup_dir = tmp_path / "backups"
    payload = sample_payload(client_dir)
    core.import_data(client_dir, payload)
    bot = SimpleNamespace(command_prefix="!", name="derfbot")
    cog = data_admin_cog.DataAdminCog(
        bot, client_dir=client_dir, backup_dir=backup_dir
    )
    return SimpleNamespace(
        tmp=tmp_path,
        client=client_dir,
        backups=backup_dir,
        payload=payload,
        cog=cog,
        bot=bot,
    )


def test_cog_permission_gates_and_checks(admin_env, monkeypatch):
    cog = admin_env.cog
    denied = make_ctx(manage_guild=False)
    asyncio.run(cog.data.callback(cog, denied, args="status"))
    assert "Manage Server" in sent_text(denied)
    assert not admin_env.client.joinpath("xp_users.db").stat().st_size == 0

    wrong_guild = make_ctx(guild_id=2, manage_guild=True)
    asyncio.run(cog.data.callback(cog, wrong_guild, args="status"))
    assert "configured server" in sent_text(wrong_guild)

    dm = make_ctx(guild_id=None, manage_guild=True)
    asyncio.run(cog.data.callback(cog, dm, args="status"))
    assert "only work in a server" in sent_text(dm)

    owner = make_ctx(user_id=99, manage_guild=False)
    monkeypatch.setattr(config, "OWNER_DISCORD_ID", "99")
    asyncio.run(cog.data.callback(cog, owner, args="status"))
    assert "Data status" in sent_text(owner)

    monkeypatch.setattr(config, "GUILD_ID", "")
    unconfigured = make_ctx(manage_guild=True)
    asyncio.run(cog.data.callback(cog, unconfigured, args="status"))
    assert "GUILD_ID" in sent_text(unconfigured)

    # GuildCog and command check enforce the same boundaries for dispatch.
    monkeypatch.setattr(config, "GUILD_ID", "1")
    good = make_ctx(manage_guild=True)
    assert cog.cog_check(good) is True
    assert cog.cog_check(wrong_guild) is False
    with pytest.raises(commands.NoPrivateMessage):
        cog.cog_check(dm)
    check = cog.data.checks[0]
    predicate = getattr(check, "predicate", None) or check
    assert predicate(good) is True
    with pytest.raises(commands.CheckFailure):
        predicate(denied)
    with pytest.raises(commands.CheckFailure):
        predicate(wrong_guild)
    assert "!data status" in cog.data.help


def test_status_counts_guild_filter_and_no_content_leak(admin_env):
    cog = admin_env.cog
    ctx = make_ctx(manage_guild=True)
    asyncio.run(cog.data.callback(cog, ctx, args="status"))
    text = sent_text(ctx)
    assert "Data status" in text
    assert "guild filter: 1" in text
    # Guild-scoped quotes count only configured guild rows (2 of 4).
    assert "quotes=2" in text
    assert "macros=1" in text
    assert "xp_users.db" in text
    assert "schema=" in text
    assert "secret one" not in text
    assert "secret response" not in text
    assert all(len(call.args[0]) <= 2000 for call in ctx.send.await_args_list)

    # Status reflects backups after a reset.
    ctx2 = make_ctx(manage_guild=True)
    asyncio.run(cog.data.callback(cog, ctx2, args="reset quotes"))
    view = ctx2.send.await_args.kwargs["view"]
    confirm = _button(view, "Confirm")
    interaction = _interaction(42)
    asyncio.run(confirm.callback(interaction))
    ctx3 = make_ctx(manage_guild=True)
    asyncio.run(cog.data.callback(cog, ctx3, args="status"))
    assert "backups: 1" in sent_text(ctx3)


def test_export_dm_scope_guild_filter_and_fallback(admin_env, monkeypatch):
    cog = admin_env.cog
    ctx = make_ctx(manage_guild=True)
    asyncio.run(cog.data.callback(cog, ctx, args="export quotes"))
    assert ctx.author.send.await_count == 1
    dm_kwargs = ctx.author.send.await_args.kwargs
    file = dm_kwargs["file"]
    file.fp.seek(0)
    payload = json.loads(file.fp.read().decode("utf-8"))
    assert payload["source"] == "discord"
    assert payload["scopes"] == ["quotes"]
    assert payload["guild_id"] == 1
    assert file.filename.endswith(".json")
    quote_ids = [
        row[0] for row in payload["datasets"]["quotes"]["tables"]["quotes"]["rows"]
    ]
    assert quote_ids == [1, 2]
    assert "secret one" not in dm_kwargs["content"]
    channel_text = sent_text(ctx)
    assert "sent to your DMs" in channel_text
    assert "secret one" not in channel_text
    assert all("file" not in call.kwargs for call in ctx.send.await_args_list)

    # Default scope exports all datasets.
    ctx_all = make_ctx(manage_guild=True)
    asyncio.run(cog.data.callback(cog, ctx_all, args="export"))
    file = ctx_all.author.send.await_args.kwargs["file"]
    file.fp.seek(0)
    all_payload = json.loads(file.fp.read().decode("utf-8"))
    assert all_payload["scopes"] == list(core.SCOPES)
    assert all_payload["guild_id"] == 1
    assert len(all_payload["datasets"]["xp"]["tables"]["user_xp"]["rows"]) == 2

    # DM failure falls back to the invoking channel.
    author = SimpleNamespace(
        id=42,
        display_name="Admin",
        guild_permissions=SimpleNamespace(manage_guild=True),
        send=AsyncMock(side_effect=RuntimeError("DM closed")),
    )
    fallback_ctx = make_ctx(manage_guild=True)
    fallback_ctx.author = author
    asyncio.run(cog.data.callback(cog, fallback_ctx, args="export quotes"))
    file_calls = [
        call for call in fallback_ctx.send.await_args_list if "file" in call.kwargs
    ]
    assert len(file_calls) == 1
    assert "DM unavailable" in file_calls[0].args[0]
    assert "secret one" not in file_calls[0].args[0]

    # Oversized exports are refused before delivery.
    monkeypatch.setattr(core, "MAX_EXPORT_BYTES", 20)
    too_big = make_ctx(manage_guild=True)
    asyncio.run(cog.data.callback(cog, too_big, args="export xp"))
    assert "too large" in sent_text(too_big)
    too_big.author.send.assert_not_awaited()

    # Unknown scope and export failures are safe messages.
    bad_scope = make_ctx(manage_guild=True)
    asyncio.run(cog.data.callback(cog, bad_scope, args="export bogus"))
    assert "Unknown scope" in sent_text(bad_scope)

    def fail_export(*args, **kwargs):
        raise core.DataAdminError("secret one failed")

    monkeypatch.setattr(core, "export_data", fail_export)
    failed = make_ctx(manage_guild=True)
    asyncio.run(cog.data.callback(cog, failed, args="export quotes"))
    assert "Could not create the export" in sent_text(failed)
    assert "secret one" not in sent_text(failed)


def test_import_validation_confirmation_cancel_apply_and_replace(
    admin_env, caplog
):
    cog = admin_env.cog
    export_payload = core.export_data(admin_env.client, "all", guild_id=1)
    raw = core.serialize_export(export_payload)

    # No attachment and invalid attachments fail before any writes.
    no_file = make_ctx(manage_guild=True)
    asyncio.run(cog.data.callback(cog, no_file, args="import"))
    assert "Attach a JSON export" in sent_text(no_file)
    assert not admin_env.backups.exists()

    json_error = make_ctx(
        manage_guild=True, attachments=[FakeAttachment(b"{not json")]
    )
    asyncio.run(cog.data.callback(cog, json_error, args="import"))
    assert "not valid JSON" in sent_text(json_error)

    utf8_error = make_ctx(
        manage_guild=True, attachments=[FakeAttachment(b"\xff\xfe")]
    )
    asyncio.run(cog.data.callback(cog, utf8_error, args="import"))
    assert "UTF-8 JSON" in sent_text(utf8_error)

    too_big = make_ctx(
        manage_guild=True,
        attachments=[FakeAttachment(b"{}", size=core.MAX_EXPORT_BYTES + 1)],
    )
    asyncio.run(cog.data.callback(cog, too_big, args="import"))
    assert "too large" in sent_text(too_big)

    invalid = json.loads(raw.decode("utf-8"))
    invalid["schema_version"] = 9
    invalid_ctx = make_ctx(
        manage_guild=True,
        attachments=[FakeAttachment(json.dumps(invalid).encode("utf-8"))],
    )
    asyncio.run(cog.data.callback(cog, invalid_ctx, args="import"))
    assert "Import validation failed" in sent_text(invalid_ctx)
    assert "secret one" not in sent_text(invalid_ctx)
    assert "view" not in invalid_ctx.send.await_args.kwargs
    assert not admin_env.backups.exists()

    # Remove a quote so the import has something to restore.
    with closing(sqlite3.connect(admin_env.client / "quotes.db")) as conn, conn:
        conn.execute("DELETE FROM quotes WHERE id = 1")
    assert rows(admin_env.client / "quotes.db", "SELECT COUNT(*) FROM quotes") == [(3,)]

    ctx = make_ctx(
        manage_guild=True,
        display_name="Admin <@everyone>",
        attachments=[FakeAttachment(raw)],
    )
    asyncio.run(cog.data.callback(cog, ctx, args="import"))
    prompt_call = ctx.send.await_args
    assert "Import preview" in prompt_call.args[0]
    assert "mode=merge" in prompt_call.args[0]
    assert "guild_filter=1" in prompt_call.args[0]
    assert "secret one" not in prompt_call.args[0]
    view = prompt_call.kwargs["view"]
    assert "secret one" not in sent_text(ctx)
    # Nothing is changed until confirmation.
    assert rows(admin_env.client / "quotes.db", "SELECT COUNT(*) FROM quotes") == [(3,)]
    assert not admin_env.backups.exists()

    # Another user cannot confirm.
    assert asyncio.run(view.interaction_check(_interaction(999))) is False

    # Cancel leaves data untouched.
    cancel = _button(view, "Cancel")
    cancel_interaction = _interaction(42)
    asyncio.run(cancel.callback(cancel_interaction))
    assert "cancelled" in cancel_interaction.response.edit_message.await_args.kwargs["content"]
    assert rows(admin_env.client / "quotes.db", "SELECT COUNT(*) FROM quotes") == [(3,)]

    # Confirm restores the quote, preserves other guild/legacy rows, and backs up.
    caplog.set_level(logging.INFO)
    ctx2 = make_ctx(
        manage_guild=True,
        display_name="Admin",
        attachments=[FakeAttachment(raw)],
    )
    asyncio.run(cog.data.callback(cog, ctx2, args="import"))
    view = ctx2.send.await_args.kwargs["view"]
    confirm = _button(view, "Confirm")
    interaction = _interaction(42)
    asyncio.run(confirm.callback(interaction))
    edited = interaction.response.edit_message.await_args.kwargs["content"]
    assert "Import complete" in edited
    assert "Admin" in edited
    assert "secret one" not in edited
    assert rows(
        admin_env.client / "quotes.db",
        "SELECT id, guild_id FROM quotes ORDER BY id",
    ) == [(1, 1), (2, 1), (3, 2), (4, None)]
    assert (admin_env.backups / "manifest.json").is_file()
    assert any(
        "data_admin.discord_import" in record.message for record in caplog.records
    )
    assert all("secret one" not in record.getMessage() for record in caplog.records)

    # Replace mode only replaces guild-scoped rows for the configured guild.
    replace_payload = core.export_data(admin_env.client, "quotes", guild_id=1)
    quotes_table = replace_payload["datasets"]["quotes"]["tables"]["quotes"]
    id_col = quotes_table["columns"].index("id")
    quotes_table["rows"] = [
        row for row in quotes_table["rows"] if row[id_col] == 2
    ]
    columns = quotes_table["columns"]
    new_row = [None] * len(columns)
    new_row[columns.index("id")] = 5
    new_row[columns.index("author")] = "New"
    new_row[columns.index("quote_text")] = "new quote"
    new_row[columns.index("added_by")] = "Admin"
    new_row[columns.index("pinned")] = 0
    new_row[columns.index("guild_id")] = 1
    new_row[columns.index("channel_id")] = 10
    quotes_table["rows"].append(new_row)
    replace_raw = core.serialize_export(replace_payload)
    replace_ctx = make_ctx(
        manage_guild=True,
        attachments=[FakeAttachment(replace_raw)],
    )
    asyncio.run(cog.data.callback(cog, replace_ctx, args="import replace"))
    prompt = replace_ctx.send.await_args
    assert "mode=replace" in prompt.args[0]
    view = prompt.kwargs["view"]
    interaction = _interaction(42)
    asyncio.run(_button(view, "Confirm").callback(interaction))
    edited = interaction.response.edit_message.await_args.kwargs["content"]
    assert "Import complete" in edited and "mode=replace" in edited
    assert rows(
        admin_env.client / "quotes.db",
        "SELECT id, guild_id FROM quotes ORDER BY id",
    ) == [(2, 1), (3, 2), (4, None), (5, 1)]

    # Import runtime failure is reported without changing data.
    before = core.export_data(admin_env.client, "all", guild_id=1)
    failing_ctx = make_ctx(
        manage_guild=True,
        attachments=[FakeAttachment(raw)],
    )
    asyncio.run(cog.data.callback(cog, failing_ctx, args="import replace"))
    view = failing_ctx.send.await_args.kwargs["view"]
    original_import = core.import_data

    def fail_import(*args, **kwargs):
        raise core.DataAdminError("backup failed")

    core.import_data = fail_import
    try:
        interaction = _interaction(42)
        asyncio.run(_button(view, "Confirm").callback(interaction))
    finally:
        core.import_data = original_import
    edited = interaction.response.edit_message.await_args.kwargs["content"]
    assert "Import failed" in edited
    after = core.export_data(admin_env.client, "all", guild_id=1)
    assert before["datasets"] == after["datasets"]


def test_reset_confirmation_guild_scope_backup_and_failure(admin_env, caplog):
    cog = admin_env.cog
    ctx = make_ctx(manage_guild=True)
    asyncio.run(cog.data.callback(cog, ctx, args="reset quotes"))
    prompt_call = ctx.send.await_args
    assert "Reset preview" in prompt_call.args[0]
    assert "Rows to delete: 2" in prompt_call.args[0]
    assert "guild_filter=1" in prompt_call.args[0]
    assert "secret one" not in prompt_call.args[0]
    view = prompt_call.kwargs["view"]
    assert rows(
        admin_env.client / "quotes.db",
        "SELECT id, guild_id FROM quotes ORDER BY id",
    ) == [(1, 1), (2, 1), (3, 2), (4, None)]
    assert not admin_env.backups.exists()

    # Invoker-only check and cancel.
    assert asyncio.run(view.interaction_check(_interaction(999))) is False
    cancel_interaction = _interaction(42)
    asyncio.run(_button(view, "Cancel").callback(cancel_interaction))
    assert "cancelled" in cancel_interaction.response.edit_message.await_args.kwargs["content"]
    assert rows(admin_env.client / "quotes.db", "SELECT COUNT(*) FROM quotes") == [(4,)]
    assert not admin_env.backups.exists()

    # Confirm deletes only configured-guild rows and preserves legacy/other guild.
    caplog.set_level(logging.INFO)
    ctx2 = make_ctx(manage_guild=True, display_name="Admin")
    asyncio.run(cog.data.callback(cog, ctx2, args="reset quotes"))
    view = ctx2.send.await_args.kwargs["view"]
    interaction = _interaction(42)
    asyncio.run(_button(view, "Confirm").callback(interaction))
    edited = interaction.response.edit_message.await_args.kwargs["content"]
    assert "Reset complete" in edited
    assert "Admin" in edited
    assert "secret one" not in edited
    assert rows(
        admin_env.client / "quotes.db",
        "SELECT id, guild_id FROM quotes ORDER BY id",
    ) == [(3, 2), (4, None)]
    assert (admin_env.backups / "manifest.json").is_file()
    assert any(
        "data_admin.discord_reset" in record.message for record in caplog.records
    )
    assert all("secret one" not in record.getMessage() for record in caplog.records)

    # Reset all clears every scope's tables.
    ctx_all = make_ctx(manage_guild=True)
    asyncio.run(cog.data.callback(cog, ctx_all, args="reset all"))
    view = ctx_all.send.await_args.kwargs["view"]
    asyncio.run(_button(view, "Confirm").callback(_interaction(42)))
    for db_name, query, expected in (
        ("xp_users.db", "SELECT COUNT(*) FROM user_xp", 0),
        ("emojis.db", "SELECT COUNT(*) FROM emoji_usage", 0),
        ("emojis.db", "SELECT COUNT(*) FROM emoji_daily", 0),
        ("emojis.db", "SELECT COUNT(*) FROM emoji_daily_user", 0),
        # Guild-scoped tables keep other guild and legacy unscoped rows.
        ("quotes.db", "SELECT COUNT(*) FROM quotes", 2),
        ("macros.db", "SELECT COUNT(*) FROM macros", 2),
        ("faction_data.db", "SELECT COUNT(*) FROM factions", 0),
        ("faction_data.db", "SELECT COUNT(*) FROM faction_optouts", 0),
    ):
        assert rows(admin_env.client / db_name, query) == [(expected,)]

    # Backup failure aborts reset without changing rows.
    # Reset all emptied xp; insert one row directly to detect changes.
    with closing(sqlite3.connect(admin_env.client / "xp_users.db")) as conn, conn:
        conn.execute(
            "INSERT INTO user_xp(user_id, xp, level, prestige) VALUES (7, 7, 1, 0)"
        )
    original_snapshot = core._snapshot_sqlite

    def fail_backup(*args, **kwargs):
        raise OSError("disk full")

    core._snapshot_sqlite = fail_backup
    try:
        ctx_fail = make_ctx(manage_guild=True)
        asyncio.run(cog.data.callback(cog, ctx_fail, args="reset xp"))
        view = ctx_fail.send.await_args.kwargs["view"]
        interaction = _interaction(42)
        asyncio.run(_button(view, "Confirm").callback(interaction))
        edited = interaction.response.edit_message.await_args.kwargs["content"]
        assert "Reset failed" in edited
        assert rows(
            admin_env.client / "xp_users.db",
            "SELECT COUNT(*) FROM user_xp",
        ) == [(1,)]
    finally:
        core._snapshot_sqlite = original_snapshot

    # Unknown/missing scopes give usage text.
    bad = make_ctx(manage_guild=True)
    asyncio.run(cog.data.callback(cog, bad, args="reset bogus"))
    assert "Unknown scope" in sent_text(bad)
    missing = make_ctx(manage_guild=True)
    asyncio.run(cog.data.callback(cog, missing, args="reset"))
    assert "Usage:" in sent_text(missing)


def test_help_and_setup_wiring(admin_env):
    cog = admin_env.cog
    ctx = make_ctx(prefix="#", manage_guild=True)
    asyncio.run(cog.data.callback(cog, ctx, args=""))
    text = sent_text(ctx)
    assert "#data status" in text
    assert "#data export [scope]" in text
    assert "#data reset <scope>" in text
    assert not admin_env.client.joinpath("backups").exists()

    async def run_setup():
        bot = SimpleNamespace(add_cog=AsyncMock())
        await data_admin_cog.setup(bot)
        return bot

    bot = asyncio.run(run_setup())
    bot.add_cog.assert_awaited_once()
    assert isinstance(bot.add_cog.await_args.args[0], data_admin_cog.DataAdminCog)
