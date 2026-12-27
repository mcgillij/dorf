"""Tests for notes/checklists persistence, commands, tools, and adapters."""

import asyncio
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot import bots, db, notes, notes_cog
from bot.migrations import apply_migrations, migration_status
from bot.tools import adapters, intents, registry
from bot.tools import notes as notes_tools
from bot.tools.context import ToolContext, use_tool_context


@pytest.fixture
def notes_env(tmp_path, monkeypatch):
    notes_db = tmp_path / "notes.db"
    monkeypatch.setenv("NOTES_DB", str(notes_db))
    monkeypatch.setattr(notes, "NOTES_DB", notes_db)
    notes.init_notes_db(str(notes_db))
    return notes_db


# ---------------------------------------------------------------------------
# Migrations
# ---------------------------------------------------------------------------


def test_notes_migrations_and_startup_spec(notes_env):
    status = migration_status(
        notes_env, notes.NOTES_MIGRATIONS, db_name="notes.db"
    )
    assert status.up_to_date
    assert status.applied_count == len(notes.NOTES_MIGRATIONS)
    specs = {spec.name: spec for spec in db.startup_database_specs()}
    assert "notes.db" in specs
    assert specs["notes.db"].migrations == notes.NOTES_MIGRATIONS
    assert any(str(path).endswith("notes.db") for path in db.SQLITE_FILES)


def test_legacy_notes_table_is_upgraded_with_backup(tmp_path, monkeypatch):
    path = tmp_path / "legacy-notes.db"
    backup_dir = tmp_path / "backups"
    monkeypatch.setenv("DORF_MIGRATION_BACKUP_DIR", str(backup_dir))
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "CREATE TABLE notes (id INTEGER PRIMARY KEY, user_id INTEGER, text TEXT)"
        )
        conn.execute(
            "INSERT INTO notes(id, user_id, text) VALUES (1, 42, 'legacy note')"
        )
    with closing(db.open_db(str(path))) as conn:
        result = apply_migrations(
            conn,
            notes.NOTES_MIGRATIONS,
            "notes.db",
            path=path,
        )
    assert result.applied_count == len(notes.NOTES_MIGRATIONS)
    assert result.backup_path is not None
    assert any(backup_dir.iterdir())
    with closing(sqlite3.connect(path)) as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(notes)")
        }
        row = conn.execute(
            "SELECT id, user_id, text, guild_id, created_at, updated_at "
            "FROM notes WHERE id = 1"
        ).fetchone()
    assert {"notes", "lists", "list_items"} <= tables
    assert {"guild_id", "created_at", "updated_at"} <= columns
    assert row[0:3] == (1, 42, "legacy note")
    assert row[3] is None and row[4] and row[5]
    assert notes.init_notes_db(str(path)) is None
    assert len(list(backup_dir.glob("*.bak"))) == 1


# ---------------------------------------------------------------------------
# Validation / caps
# ---------------------------------------------------------------------------


def test_note_validation_and_caps(notes_env):
    with pytest.raises(ValueError, match="Discord user"):
        notes.add_note(None, 10, "text")
    with pytest.raises(ValueError, match="empty"):
        notes.add_note(5, 10, "   ")
    with pytest.raises(ValueError, match="too long"):
        notes.add_note(5, 10, "x" * (notes.MAX_NOTE_LENGTH + 1))
    with pytest.raises(ValueError, match="empty"):
        notes.search_notes(5, 10, "")
    with pytest.raises(ValueError, match="too long"):
        notes.search_notes(5, 10, "x" * (notes.MAX_SEARCH_QUERY_LENGTH + 1))

    first = notes.add_note(5, 10, "one", max_notes=2)
    notes.add_note(5, 10, "two", max_notes=2)
    with pytest.raises(notes.NoteLimitError, match="2 notes"):
        notes.add_note(5, 10, "three", max_notes=2)
    assert first.id > 0


def test_list_and_item_validation_and_caps(notes_env):
    with pytest.raises(ValueError, match="empty"):
        notes.create_list(5, 10, "  ")
    with pytest.raises(ValueError, match="too long"):
        notes.create_list(5, 10, "x" * (notes.MAX_LIST_NAME_LENGTH + 1))
    with pytest.raises(ValueError, match="single line"):
        notes.create_list(5, 10, "two\nlines")
    notes.create_list(5, 10, "Groceries", max_lists=1)
    with pytest.raises(ValueError, match="already have"):
        notes.create_list(5, 10, "groceries", max_lists=1)
    with pytest.raises(notes.ChecklistLimitError, match="1 checklists"):
        notes.create_list(5, 10, "Other", max_lists=1)

    with pytest.raises(ValueError, match="empty"):
        notes.add_list_item(5, 10, "Groceries", " ")
    with pytest.raises(ValueError, match="too long"):
        notes.add_list_item(
            5, 10, "Groceries", "x" * (notes.MAX_ITEM_LENGTH + 1)
        )
    with pytest.raises(notes.ChecklistNotFound):
        notes.add_list_item(5, 10, "Missing", "milk")
    notes.add_list_item(5, 10, "Groceries", "milk", max_items=1)
    with pytest.raises(notes.ChecklistItemLimitError, match="1 items"):
        notes.add_list_item(5, 10, "Groceries", "bread", max_items=1)


# ---------------------------------------------------------------------------
# Notes CRUD, pagination, isolation
# ---------------------------------------------------------------------------


def test_note_crud_search_pagination_and_isolation(notes_env):
    first = notes.add_note(5, 10, "Buy 100% milk\r\nand @everyone")
    assert first.text == "Buy 100% milk\nand @everyone"
    second = notes.add_note(5, 10, "Call mom")
    assert notes.get_note(first.id, 5, 10).text == first.text
    assert notes.show_note(999, 5, 10) is None
    assert notes.get_note(first.id, 6, 10) is None
    assert notes.get_note(first.id, 5, 20) is None
    assert notes.get_note(first.id, 5, None) is None

    listed = notes.list_notes(5, 10)
    assert [row.id for row in listed] == [second.id, first.id]
    assert notes.count_notes(5, 10) == 2

    # Search is scoped, case-insensitive, and escapes LIKE wildcards.
    assert [row.id for row in notes.search_notes(5, 10, "100%")] == [first.id]
    assert [row.id for row in notes.search_notes(5, 10, "%")] == [first.id]
    assert [row.id for row in notes.search_notes(5, 10, "MOM")] == [second.id]
    assert notes.search_notes(6, 10, "mom") == []
    assert notes.search_notes(5, 20, "mom") == []

    for index in range(12):
        notes.add_note(5, 10, f"note {index}")
    page1 = notes.list_notes(5, 10, limit=10, offset=0)
    page2 = notes.list_notes(5, 10, limit=10, offset=10)
    assert len(page1) == 10
    assert len(page2) == 4
    assert {row.id for row in page1}.isdisjoint({row.id for row in page2})

    # DM notes are separate from guild notes.
    dm_note = notes.add_note(5, None, "dm secret")
    assert notes.get_note(dm_note.id, 5, None).id == dm_note.id
    assert notes.get_note(dm_note.id, 5, 10) is None
    assert notes.get_note(first.id, 5, None) is None

    deleted = notes.delete_note(first.id, 5, 10)
    assert deleted.id == first.id
    assert notes.get_note(first.id, 5, 10) is None
    with pytest.raises(notes.NoteNotFound):
        notes.delete_note(first.id, 5, 10)


def test_display_text_neutralizes_mentions():
    assert notes.neutralize_mentions("@everyone @HERE hi") == "everyone here hi"
    preview = notes.bounded_text("line one\n@everyone " + "x" * 100, 40)
    assert "\n" not in preview
    assert "@everyone" not in preview
    assert len(preview) <= 40


# ---------------------------------------------------------------------------
# Checklist CRUD
# ---------------------------------------------------------------------------


def test_checklist_item_crud_and_scope(notes_env):
    groceries = notes.create_list(5, 10, "Groceries")
    assert notes.get_list(5, 10, "groceries").id == groceries.id
    assert notes.show_list(5, 10, "GROCERIES").name == "Groceries"
    assert notes.get_list(6, 10, "Groceries") is None
    assert notes.get_list(5, 20, "Groceries") is None
    # Same name is allowed in another scope.
    other_guild = notes.create_list(5, 20, "Groceries")
    assert other_guild.id != groceries.id
    assert [row.name for row in notes.list_lists(5, 10)] == ["Groceries"]

    milk = notes.add_list_item(5, 10, "groceries", "milk")
    bread = notes.add_list_item(5, 10, "Groceries", "bread")
    assert not milk.done and milk.position < bread.position
    assert [item.id for item in notes.list_list_items(5, 10, "Groceries")] == [
        milk.id,
        bread.id,
    ]
    assert [
        item.id
        for item in notes.list_list_items(
            5, 10, "Groceries", limit=1, offset=1
        )
    ] == [bread.id]
    assert notes.count_list_items(5, 10, "Groceries") == 2

    done = notes.complete_list_item(5, 10, "Groceries", milk.id)
    assert done.done is True and done.updated_at
    reopened = notes.uncomplete_list_item(5, 10, "Groceries", milk.id)
    assert reopened.done is False
    with pytest.raises(notes.ChecklistItemNotFound):
        notes.complete_list_item(5, 10, "Groceries", 999)
    with pytest.raises(notes.ChecklistNotFound):
        notes.complete_list_item(6, 10, "Groceries", milk.id)
    with pytest.raises(notes.ChecklistItemNotFound):
        notes.complete_list_item(5, 20, "Groceries", milk.id)

    removed = notes.remove_list_item(5, 10, "Groceries", bread.id)
    assert removed.id == bread.id
    assert [item.id for item in notes.list_list_items(5, 10, "Groceries")] == [
        milk.id
    ]
    with pytest.raises(notes.ChecklistItemNotFound):
        notes.remove_list_item(5, 10, "Groceries", bread.id)

    deleted = notes.delete_list(5, 10, "groceries")
    assert deleted.id == groceries.id
    assert notes.get_list(5, 10, "Groceries") is None
    with pytest.raises(notes.ChecklistNotFound):
        notes.delete_list(5, 10, "Groceries")
    # Items are cascaded with the checklist.
    with closing(sqlite3.connect(notes_env)) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM list_items WHERE list_id = ?",
            (groceries.id,),
        ).fetchone() == (0,)
    # Other guild's checklist is untouched.
    assert notes.get_list(5, 20, "Groceries") is not None


# ---------------------------------------------------------------------------
# Model tools
# ---------------------------------------------------------------------------


def test_notes_tools_use_tool_context_identity(notes_env):
    context = ToolContext(
        user_id=5, guild_id=10, channel_id=100, source="discord"
    )
    with use_tool_context(context):
        added = notes_tools.add_note("Buy milk @everyone")
        assert "Note #" in added and "saved" in added
        assert "@everyone" not in added
        listed = notes_tools.list_notes(limit=5)
        assert "Buy milk" in listed
        assert notes_tools.search_notes("milk").startswith("Matching notes")
        made = notes_tools.create_checklist("Groceries")
        assert "Groceries" in made
        item = notes_tools.add_checklist_item("Groceries", "Eggs")
        assert "added" in item
        item_id = int(item.split("#")[1].split()[0])
        shown = notes_tools.list_checklist("Groceries")
        assert "#" in shown and "Eggs" in shown
        marked = notes_tools.complete_checklist_item("Groceries", item_id)
        assert "marked done" in marked
        assert "[x] Eggs" in notes_tools.list_checklist("Groceries")
        listed_checklists = notes.list_lists(5, 10)
        assert [row.name for row in listed_checklists] == ["Groceries"]
        deleted_list = notes_tools.delete_checklist("groceries")
        assert "deleted" in deleted_list
        note_id = notes.list_notes(5, 10)[0].id
        deleted = notes_tools.delete_note(note_id)
        assert f"Note #{note_id} deleted" in deleted
        assert notes_tools.delete_note(note_id) == (
            f"No note with ID {note_id} here."
        )
        # Invalid arguments return explicit messages instead of raising.
        assert "cannot be empty" in notes_tools.add_note("   ")
        assert "Limit" in notes_tools.list_notes(limit="nope")
        assert "positive" in notes_tools.delete_note("abc")
        assert "No checklist" in notes_tools.list_checklist("missing")

    # Guild-scoped storage: the note was not written to a DM or other guild.
    assert notes.list_notes(5, 10) == []
    assert notes.list_notes(5, None) == []


@pytest.mark.parametrize(
    "context",
    [
        ToolContext(),
        ToolContext(guild_id=10),
        ToolContext(user_id=0),
        ToolContext(source="godot"),
    ],
)
def test_notes_tools_refuse_missing_identity(notes_env, context):
    with use_tool_context(context):
        outputs = [
            notes_tools.add_note("unowned"),
            notes_tools.list_notes(),
            notes_tools.search_notes("x"),
            notes_tools.delete_note(1),
            notes_tools.create_checklist("x"),
            notes_tools.add_checklist_item("x", "y"),
            notes_tools.list_checklist("x"),
            notes_tools.complete_checklist_item("x", 1),
            notes_tools.delete_checklist("x"),
        ]
    assert all("Discord" in output for output in outputs)
    with closing(sqlite3.connect(notes_env)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM notes").fetchone() == (0,)
        assert conn.execute("SELECT COUNT(*) FROM lists").fetchone() == (0,)


def test_notes_tools_support_user_only_dm_scope_and_bounds(notes_env):
    with use_tool_context(ToolContext(user_id=7, source="discord")):
        assert "saved" in notes_tools.add_note("dm note")
        assert "dm note" in notes_tools.list_notes()
    with use_tool_context(ToolContext(user_id=7, guild_id=10, source="discord")):
        assert notes_tools.list_notes() == "You have no notes here."
    # Output is bounded even when a checklist holds the maximum number of items.
    with use_tool_context(ToolContext(user_id=8, guild_id=10, source="discord")):
        notes_tools.create_checklist("big")
        for index in range(25):
            notes_tools.add_checklist_item("big", f"item {index} " + "y" * 100)
        output = notes_tools.list_checklist("big")
        assert len(output) <= 1500
        assert output.endswith("…")


# ---------------------------------------------------------------------------
# Intents
# ---------------------------------------------------------------------------


def test_notes_and_checklist_intents():
    for message in (
        "add note buy milk",
        "show my notes",
        "note buy milk",
        "search notes for milk",
        "what are my notes",
        "create checklist groceries",
        "add milk to my todo list",
        "what's on my shopping list",
        "lists",
    ):
        assert intents.uses_tools(message), message
    for message in (
        "thank you for your help",
        "write a poem about dwarves",
        "what's a good recipe for chili",
        "note that I like tea",
        "how do I make sourdough",
    ):
        assert not intents.uses_tools(message), message


# ---------------------------------------------------------------------------
# Adapter metadata
# ---------------------------------------------------------------------------


def test_notes_adapter_metadata_and_registry():
    adapter = adapters.ADAPTERS["notes"]
    assert adapter is adapters.NOTES_ADAPTER
    assert adapter.access == "public"
    assert adapter.timeout_s > 0
    assert adapter.cache_ttl_s >= 0
    assert adapter.permissions and adapter.capabilities
    assert adapter.parameter_notes and adapter.result_notes
    assert adapter.tools == adapters.NOTES_TOOLS
    assert set(adapter.tools) == {
        notes_tools.add_note,
        notes_tools.list_notes,
        notes_tools.search_notes,
        notes_tools.delete_note,
        notes_tools.create_checklist,
        notes_tools.add_checklist_item,
        notes_tools.list_checklist,
        notes_tools.complete_checklist_item,
        notes_tools.delete_checklist,
    }
    for tool in adapter.tools:
        assert tool in registry.PUBLIC_TOOLS
        assert tool in registry.DIAGNOSTIC_TOOLS
        assert tool in adapters.public_adapter_tools()


def test_adapter_validation_rejects_incomplete_metadata():
    base = dict(
        name="calendar",
        description="Read calendar events.",
        tools=(),
        access="public",
        timeout_s=5.0,
        cache_ttl_s=0.0,
        permissions=("discord:user_identity",),
        capabilities=("calendar.read",),
        parameter_notes="Dates are ISO-8601.",
        result_notes="Bounded plain text.",
    )
    assert adapters.ToolAdapter(**base).name == "calendar"
    invalid = [
        {"name": "Bad Name"},
        {"name": "1bad"},
        {"description": ""},
        {"access": "admin"},
        {"timeout_s": 0},
        {"timeout_s": float("inf")},
        {"cache_ttl_s": -1},
        {"permissions": ()},
        {"capabilities": ("",)},
        {"parameter_notes": ""},
        {"result_notes": ""},
        {"tools": ("not callable",)},
    ]
    for override in invalid:
        with pytest.raises(adapters.AdapterError):
            adapters.ToolAdapter(**{**base, **override})
    with pytest.raises(adapters.AdapterError):
        adapters.validate_adapter(object())  # type: ignore[arg-type]


def test_adapter_registry_public_filter_and_duplicates(monkeypatch):
    monkeypatch.setattr(adapters, "ADAPTERS", {})
    calls = []

    def public_tool():
        return "ok"

    def diagnostic_tool():
        return "diag"

    public_adapter = adapters.ToolAdapter(
        name="calendar",
        description="Read calendar events.",
        tools=(public_tool,),
        access="public",
        permissions=("calendar:read",),
        capabilities=("calendar.read",),
        parameter_notes="No parameters.",
        result_notes="Plain text.",
    )
    diagnostic_adapter = adapters.ToolAdapter(
        name="music",
        description="Control music playback.",
        tools=(diagnostic_tool,),
        access="diagnostic",
        permissions=("music:control",),
        capabilities=("music.playback",),
        parameter_notes="Track query string.",
        result_notes="Status text.",
    )
    adapters.register_adapter(public_adapter)
    adapters.register_adapter(diagnostic_adapter)
    assert adapters.get_adapter("calendar") is public_adapter
    assert adapters.get_adapter("missing") is None
    assert adapters.public_adapter_tools() == (public_tool,)
    assert set(adapters.all_adapter_tools()) == {public_tool, diagnostic_tool}
    with pytest.raises(adapters.AdapterError, match="already registered"):
        adapters.register_adapter(public_adapter)
    replacement = adapters.ToolAdapter(
        name="calendar",
        description="Read calendar events (updated).",
        tools=(public_tool,),
        access="public",
        permissions=("calendar:read",),
        capabilities=("calendar.read",),
        parameter_notes="No parameters.",
        result_notes="Plain text.",
    )
    adapters.register_adapter(replacement, replace=True)
    assert adapters.get_adapter("calendar") is replacement
    assert calls == []


# ---------------------------------------------------------------------------
# Discord commands
# ---------------------------------------------------------------------------


def _ctx(
    user_id=5,
    guild_id=10,
    channel_id=100,
    *,
    prefix="!",
):
    author = SimpleNamespace(id=user_id, display_name="Tester")
    guild = SimpleNamespace(id=guild_id) if guild_id is not None else None
    channel = SimpleNamespace(id=channel_id)
    sent = []

    async def send(message, **kwargs):
        sent.append((message, kwargs))

    ctx = SimpleNamespace(
        prefix=prefix,
        author=author,
        guild=guild,
        channel=channel,
        send=AsyncMock(side_effect=send),
        sent=sent,
    )
    return ctx


def _texts(ctx):
    return "\n".join(message for message, _kwargs in ctx.sent)


def test_notes_commands_crud_search_pagination_and_scope(notes_env):
    cog = notes_cog.NotesCog(SimpleNamespace())
    ctx = _ctx(prefix="!")
    assert "bot.notes_cog" in bots.EXTENTIONS
    assert "bot.notes_cog" in bots.NIC_EXTENTIONS

    asyncio.run(cog.notes.callback(cog, ctx, args=""))
    assert "Usage" in _texts(ctx) and "!notes" in _texts(ctx)
    # Docstring/help is refreshed with the active prefix after invocation.
    assert "!notes" in cog.notes.help

    ctx.sent.clear()
    asyncio.run(
        cog.notes.callback(cog, ctx, args="add Buy @everyone milk")
    )
    assert "Note #1 saved" in _texts(ctx)
    # Replies disable mentions and never contain raw @everyone.
    assert all(
        kwargs.get("allowed_mentions") is not None
        for _message, kwargs in ctx.sent
    )
    assert "@everyone" not in _texts(ctx)
    assert _texts(ctx).count("!notes") == 0

    ctx.sent.clear()
    asyncio.run(cog.notes.callback(cog, ctx, args="show 1"))
    assert "Note #1" in _texts(ctx)
    assert "everyone" in _texts(ctx)
    assert "@everyone" not in _texts(ctx)

    asyncio.run(cog.notes.callback(cog, ctx, args="show 99"))
    assert "No note with ID 99" in ctx.sent[-1][0]
    asyncio.run(cog.notes.callback(cog, ctx, args="add"))
    assert "Usage" in ctx.sent[-1][0]
    asyncio.run(cog.notes.callback(cog, ctx, args="bogus"))
    assert "Usage" in ctx.sent[-1][0]
    asyncio.run(cog.notes.callback(cog, ctx, args="delete nope"))
    assert "Usage" in ctx.sent[-1][0]

    other = _ctx(user_id=6)
    asyncio.run(cog.notes.callback(cog, other, args="show 1"))
    assert "No note with ID 1" in _texts(other)
    other_guild = _ctx(user_id=5, guild_id=20)
    asyncio.run(cog.notes.callback(cog, other_guild, args="show 1"))
    assert "No note with ID 1" in _texts(other_guild)
    dm = _ctx(user_id=5, guild_id=None, prefix="#")
    asyncio.run(cog.notes.callback(cog, dm, args="list"))
    assert "You have no notes." in _texts(dm)
    asyncio.run(cog.notes.callback(cog, dm, args="add dm note"))
    assert "Note #2 saved" in _texts(dm)

    for index in range(11):
        asyncio.run(
            cog.notes.callback(cog, ctx, args=f"add page note {index}")
        )
    ctx.sent.clear()
    asyncio.run(cog.notes.callback(cog, ctx, args="list"))
    listing = _texts(ctx)
    assert "Page 1/2" in listing
    ctx.sent.clear()
    asyncio.run(cog.notes.callback(cog, ctx, args="list 2"))
    assert "Page 2/2" in _texts(ctx)
    asyncio.run(cog.notes.callback(cog, ctx, args="list 99"))
    assert "out of range" in ctx.sent[-1][0]

    ctx.sent.clear()
    asyncio.run(cog.notes.callback(cog, ctx, args="search page"))
    assert "Search results" in _texts(ctx)
    asyncio.run(cog.notes.callback(cog, ctx, args="search nothingmatches"))
    assert "No notes matched" in ctx.sent[-1][0]


def test_note_delete_confirmation_requires_caller(notes_env):
    cog = notes_cog.NotesCog(SimpleNamespace())
    ctx = _ctx()
    note = notes.add_note(5, 10, "delete me")
    asyncio.run(cog.notes.callback(cog, ctx, args=f"delete {note.id}"))
    prompt_message, kwargs = ctx.sent[-1]
    view = kwargs["view"]
    assert isinstance(view, notes_cog.DeleteConfirmView)
    assert f"Delete note #{note.id}?" in prompt_message
    assert notes.get_note(note.id, 5, 10) is not None

    # Another user cannot delete someone else's note or confirm the prompt.
    other = _ctx(user_id=6)
    asyncio.run(cog.notes.callback(cog, other, args=f"delete {note.id}"))
    assert "No note with ID" in _texts(other)
    assert "view" not in other.sent[-1][1]

    interaction_other = SimpleNamespace(
        user=other.author,
        response=SimpleNamespace(
            edit_message=AsyncMock(), send_message=AsyncMock()
        ),
    )
    confirm = next(child for child in view.children if child.label == "Confirm")
    assert asyncio.run(view.interaction_check(interaction_other)) is False
    assert interaction_other.response.send_message.await_args.kwargs["ephemeral"] is True
    asyncio.run(confirm.callback(interaction_other))
    assert notes.get_note(note.id, 5, 10) is not None

    cancel = next(child for child in view.children if child.label == "Cancel")
    interaction = SimpleNamespace(
        user=ctx.author,
        response=SimpleNamespace(
            edit_message=AsyncMock(), send_message=AsyncMock()
        ),
    )
    asyncio.run(cancel.callback(interaction))
    assert "cancelled" in interaction.response.edit_message.await_args.kwargs["content"]
    assert notes.get_note(note.id, 5, 10) is not None

    ctx.sent.clear()
    asyncio.run(cog.notes.callback(cog, ctx, args=f"delete {note.id}"))
    view = ctx.sent[-1][1]["view"]
    confirm = next(child for child in view.children if child.label == "Confirm")
    interaction = SimpleNamespace(
        user=ctx.author,
        response=SimpleNamespace(
            edit_message=AsyncMock(), send_message=AsyncMock()
        ),
    )
    asyncio.run(confirm.callback(interaction))
    content = interaction.response.edit_message.await_args.kwargs["content"]
    assert f"Note #{note.id} deleted" in content
    assert notes.get_note(note.id, 5, 10) is None


def test_lists_commands_crud_pagination_and_confirmation(notes_env):
    cog = notes_cog.NotesCog(SimpleNamespace())
    ctx = _ctx(prefix="#")
    asyncio.run(cog.lists.callback(cog, ctx, args=""))
    assert "Usage" in _texts(ctx) and "#lists" in _texts(ctx)
    assert "#lists" in cog.lists.help
    assert "checklist" in cog.lists.aliases

    ctx.sent.clear()
    asyncio.run(cog.lists.callback(cog, ctx, args="list"))
    assert "You have no checklists." in _texts(ctx)

    ctx.sent.clear()
    asyncio.run(cog.lists.callback(cog, ctx, args="create Grocery List"))
    assert "Checklist 'Grocery List' created." in _texts(ctx)
    asyncio.run(cog.lists.callback(cog, ctx, args="create grocery list"))
    assert "already have" in ctx.sent[-1][0]

    ctx.sent.clear()
    asyncio.run(cog.lists.callback(cog, ctx, args="add grocery list milk"))
    assert "Added item #1" in _texts(ctx)
    asyncio.run(cog.lists.callback(cog, ctx, args="add Grocery List eggs"))
    assert "Added item #2" in _texts(ctx)
    asyncio.run(cog.lists.callback(cog, ctx, args="add missing item"))
    assert "No checklist named" in ctx.sent[-1][0]
    asyncio.run(cog.lists.callback(cog, ctx, args="add Grocery List"))
    assert "Usage" in ctx.sent[-1][0]

    ctx.sent.clear()
    asyncio.run(cog.lists.callback(cog, ctx, args="show grocery list"))
    shown = _texts(ctx)
    assert "Checklist: Grocery List" in shown
    assert "[ ] milk" in shown and "[ ] eggs" in shown

    ctx.sent.clear()
    asyncio.run(cog.lists.callback(cog, ctx, args="done grocery list 1"))
    assert "Item #1 marked done" in _texts(ctx)
    asyncio.run(cog.lists.callback(cog, ctx, args="show Grocery List"))
    assert "[x] milk" in _texts(ctx)
    asyncio.run(cog.lists.callback(cog, ctx, args="undo Grocery List 1"))
    assert "marked not done" in _texts(ctx)
    asyncio.run(cog.lists.callback(cog, ctx, args="show Grocery List"))
    assert "[ ] milk" in _texts(ctx)
    asyncio.run(cog.lists.callback(cog, ctx, args="done Grocery List 99"))
    assert "No item with ID 99" in _texts(ctx)
    asyncio.run(cog.lists.callback(cog, ctx, args="remove Grocery List 2"))
    assert "Removed item #2" in _texts(ctx)
    asyncio.run(cog.lists.callback(cog, ctx, args="done Grocery List"))
    assert "Usage" in ctx.sent[-1][0]

    # Pagination of checklist items (10 per page).
    for index in range(11):
        asyncio.run(
            cog.lists.callback(cog, ctx, args=f"add Grocery List extra {index}")
        )
    ctx.sent.clear()
    asyncio.run(cog.lists.callback(cog, ctx, args="show Grocery List 2"))
    assert "Page 2/2" in _texts(ctx)
    asyncio.run(cog.lists.callback(cog, ctx, args="show Grocery List 99"))
    assert "No checklist items on that page" in ctx.sent[-1][0]

    # Scope isolation: other user / guild / DM cannot see the list.
    other = _ctx(user_id=6, prefix="#")
    asyncio.run(cog.lists.callback(cog, other, args="show Grocery List"))
    assert "No checklist named" in _texts(other)
    asyncio.run(cog.lists.callback(cog, other, args="delete Grocery List"))
    assert "No checklist named" in _texts(other)
    assert "view" not in other.sent[-1][1]

    asyncio.run(cog.lists.callback(cog, ctx, args="list"))
    assert "Grocery List" in _texts(ctx)

    # Delete with confirmation.
    ctx.sent.clear()
    asyncio.run(cog.lists.callback(cog, ctx, args="delete Grocery List"))
    prompt_message, kwargs = ctx.sent[-1]
    view = kwargs["view"]
    assert "Delete checklist 'Grocery List'?" in prompt_message
    confirm = next(child for child in view.children if child.label == "Confirm")
    interaction = SimpleNamespace(
        user=ctx.author,
        response=SimpleNamespace(
            edit_message=AsyncMock(), send_message=AsyncMock()
        ),
    )
    asyncio.run(confirm.callback(interaction))
    assert "Checklist 'Grocery List' deleted" in (
        interaction.response.edit_message.await_args.kwargs["content"]
    )
    assert notes.get_list(5, 10, "Grocery List") is None


def test_notes_commands_do_not_log_content(notes_env, caplog):
    caplog.set_level("DEBUG")
    cog = notes_cog.NotesCog(SimpleNamespace())
    ctx = _ctx()
    marker = "PRIVATE-NOTE-MARKER-9182"
    asyncio.run(cog.notes.callback(cog, ctx, args=f"add {marker}"))
    asyncio.run(cog.notes.callback(cog, ctx, args="list"))
    asyncio.run(cog.notes.callback(cog, ctx, args="show 1"))
    asyncio.run(cog.notes.callback(cog, ctx, args=f"search {marker}"))
    asyncio.run(cog.notes.callback(cog, ctx, args="delete 1"))
    asyncio.run(cog.notes.callback(cog, ctx, args="add " + "x" * 1001))
    with use_tool_context(ToolContext(user_id=5, guild_id=10)):
        notes_tools.add_note(marker)
        notes_tools.list_notes()
        notes_tools.search_notes(marker)
    assert marker not in caplog.text
