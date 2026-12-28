"""Discord commands for personal notes and checklists.

Both bots load this cog so ``!notes`` (Derf) and ``#notes`` (Nic) work
everywhere; ``note`` is an alias. ``lists`` (aliases ``checklist``,
``checklists``, ``todo``, ``todos``) manages simple per-user checklists.
Everything is scoped to the caller and the current guild (or DM) context, and
replies disable mentions so stored text can never ping ``@everyone``.
"""

from __future__ import annotations

import asyncio
import logging

import discord
from discord import app_commands
from discord.ext import commands

from bot import notes as note_store
from bot.slash import (
    LISTS_SUBCOMMANDS,
    NOTES_SUBCOMMANDS,
    filter_choices,
    interaction_guild_id,
    interaction_user_id,
    respond_autocomplete,
)
from bot.utilities import split_message

logger = logging.getLogger(__name__)

NOTES_PER_PAGE = 10
ITEMS_PER_PAGE = 10
SEARCH_RESULT_LIMIT = 20

_NOTE_SUBCOMMANDS = ("add", "list", "show", "search", "delete")
_LIST_SUBCOMMANDS = (
    "create",
    "show",
    "add",
    "done",
    "undo",
    "remove",
    "delete",
    "list",
)


def _prefix(ctx) -> str:
    return str(getattr(ctx, "prefix", None) or "!")


def _notes_help(prefix: str) -> str:
    return (
        "Manage your personal notes.\n"
        f"Usage: `{prefix}notes add <text>`, `{prefix}notes list [page]`, "
        f"`{prefix}notes show <id>`, `{prefix}notes search <query>`, "
        f"`{prefix}notes delete <id>`.\n"
        f"`{prefix}note` is a shortcut for `{prefix}notes`.\n"
        "Notes are private to you and scoped to this server or DM."
    )


def _lists_help(prefix: str) -> str:
    return (
        "Manage your personal checklists.\n"
        f"Usage: `{prefix}lists create <name>`, `{prefix}lists list`, "
        f"`{prefix}lists show <name> [page]`, `{prefix}lists add <name> <item>`, "
        f"`{prefix}lists done <name> <item_id>`, "
        f"`{prefix}lists undo <name> <item_id>`, "
        f"`{prefix}lists remove <name> <item_id>`, "
        f"`{prefix}lists delete <name>`.\n"
        f"Aliases: `{prefix}checklist`, `{prefix}checklists`, `{prefix}todo`.\n"
        "Checklists are private to you and scoped to this server or DM."
    )


def _scope(ctx) -> tuple[int | None, int | None]:
    author = getattr(ctx, "author", None)
    guild = getattr(ctx, "guild", None)
    raw_user = getattr(author, "id", None) if author is not None else None
    raw_guild = getattr(guild, "id", None) if guild is not None else None
    try:
        user_id = int(raw_user) if raw_user is not None else None
    except (TypeError, ValueError):
        user_id = None
    try:
        guild_id = int(raw_guild) if raw_guild is not None else None
    except (TypeError, ValueError):
        guild_id = None
    if user_id is not None and user_id <= 0:
        user_id = None
    if guild_id is not None and guild_id <= 0:
        guild_id = None
    return user_id, guild_id


def _parse_positive_int(raw, *, allow_hash: bool = False) -> int | None:
    text = str(raw or "").strip()
    if allow_hash:
        text = text.lstrip("#").strip()
    if not text.isdigit():
        return None
    value = int(text)
    return value if value > 0 else None


async def _send(ctx, text: str) -> None:
    for chunk in split_message(text):
        await ctx.send(chunk, allowed_mentions=discord.AllowedMentions.none())


async def _send_with_view(ctx, text: str, view: discord.ui.View):
    return await ctx.send(
        text, view=view, allowed_mentions=discord.AllowedMentions.none()
    )


def _note_line(note: note_store.Note) -> str:
    date = (note.created_at or "")[:10]
    preview = note_store.bounded_text(note.text, 80)
    return f"#{note.id} | {date} | {preview}"


class DeleteConfirmView(discord.ui.View):
    """Two-button confirmation prompt for note/checklist deletion."""

    def __init__(
        self,
        cog: "NotesCog",
        ctx,
        *,
        kind: str,
        note_id: int | None = None,
        list_name: str | None = None,
    ):
        super().__init__(timeout=60)
        self.cog = cog
        self.ctx = ctx
        self.kind = kind
        self.note_id = note_id
        self.list_name = list_name
        self.message = None

    async def interaction_check(self, interaction) -> bool:
        theirs = getattr(getattr(interaction, "user", None), "id", None)
        mine = getattr(getattr(self.ctx, "author", None), "id", None)
        if theirs is not None and mine is not None and theirs != mine:
            await interaction.response.send_message(
                "Only the person who requested this can confirm deletion.",
                ephemeral=True,
            )
            return False
        return True

    def _disable_buttons(self) -> None:
        for child in self.children:
            child.disabled = True

    async def on_timeout(self) -> None:
        self._disable_buttons()
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        if not await self.interaction_check(interaction):
            return
        content = await self.cog._perform_delete(
            self.ctx, self.kind, self.note_id, self.list_name
        )
        self._disable_buttons()
        await interaction.response.edit_message(content=content, view=self)
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        if not await self.interaction_check(interaction):
            return
        self._disable_buttons()
        if self.kind == "note":
            label = f"note #{self.note_id}"
        else:
            label = f"checklist '{note_store.bounded_text(self.list_name or '', 100)}'"
        await interaction.response.edit_message(
            content=f"Deletion of {label} cancelled.", view=self
        )
        self.stop()


class NotesCog(commands.Cog):
    def __init__(self, bot, db_path=None):
        self.bot = bot
        self.db_path = db_path
        prefix = getattr(bot, "command_prefix", None)
        if not isinstance(prefix, str) or not prefix:
            prefix = "!"
        self.notes.help = _notes_help(prefix)
        self.lists.help = _lists_help(prefix)

    async def _perform_delete(self, ctx, kind, note_id=None, list_name=None) -> str:
        user_id, guild_id = _scope(ctx)
        if user_id is None:
            return "Could not identify your Discord user."
        try:
            if kind == "note":
                deleted = await asyncio.to_thread(
                    note_store.delete_note,
                    note_id,
                    user_id,
                    guild_id,
                    db_path=self.db_path,
                )
                return f"Note #{deleted.id} deleted."
            deleted_list = await asyncio.to_thread(
                note_store.delete_list,
                user_id,
                guild_id,
                list_name,
                db_path=self.db_path,
            )
            name = note_store.bounded_text(deleted_list.name, 100)
            return f"Checklist '{name}' deleted."
        except note_store.NoteNotFound:
            return f"Note #{note_id} was not found."
        except note_store.ChecklistNotFound:
            return (
                f"Checklist '{note_store.bounded_text(list_name or '', 100)}' "
                "was not found."
            )
        except ValueError as exc:
            return note_store.display_text(str(exc), 300)
        except Exception as exc:
            logger.warning(
                "notes.delete_failed kind=%s error=%s", kind, type(exc).__name__
            )
            return "Could not delete that right now."

    # ------------------------------------------------------------------
    # Notes
    # ------------------------------------------------------------------

    @commands.hybrid_command(
        name="notes",
        aliases=["note"],
        description="Manage your personal notes: add, list, show, search, delete.",
    )
    @app_commands.describe(args="add <text> | list [page] | show <id> | search <query> | delete <id>")
    async def notes(self, ctx, *, args: str = ""):
        """Manage your personal notes.

        Usage: add <text>, list [page], show <id>, search <query>, delete <id>.
        Examples: `notes add buy milk`, `notes list 2`, `notes show 4`,
        `notes search milk`, `notes delete 4`.
        """
        prefix = _prefix(ctx)
        self.notes.help = _notes_help(prefix)
        raw = str(args or "").strip()
        if not raw:
            await _send(ctx, _notes_help(prefix))
            return
        parts = raw.split(None, 1)
        sub = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""
        aliases = {
            "new": "add",
            "save": "add",
            "create": "add",
            "ls": "list",
            "view": "show",
            "get": "show",
            "find": "search",
            "remove": "delete",
            "del": "delete",
            "rm": "delete",
        }
        sub = aliases.get(sub, sub)
        if sub not in _NOTE_SUBCOMMANDS:
            await _send(ctx, _notes_help(prefix))
            return

        user_id, guild_id = _scope(ctx)
        if user_id is None:
            await _send(ctx, "Could not identify your Discord user.")
            return

        if sub == "add":
            if not rest:
                await _send(ctx, f"Usage: `{prefix}notes add <text>`")
                return
            try:
                note = await asyncio.to_thread(
                    note_store.add_note,
                    user_id,
                    guild_id,
                    rest,
                    db_path=self.db_path,
                )
            except ValueError as exc:
                await _send(ctx, note_store.display_text(str(exc), 300))
                return
            except Exception as exc:
                logger.warning(
                    "notes.add_failed error=%s", type(exc).__name__
                )
                await _send(ctx, "Could not save that note right now.")
                return
            await _send(ctx, f"Note #{note.id} saved.")
            return

        if sub == "list":
            page = 1
            if rest:
                parsed = _parse_positive_int(rest)
                if parsed is None:
                    await _send(ctx, f"Usage: `{prefix}notes list [page]`")
                    return
                page = parsed
            try:
                total = await asyncio.to_thread(
                    note_store.count_notes,
                    user_id,
                    guild_id,
                    db_path=self.db_path,
                )
                if total == 0:
                    await _send(ctx, "You have no notes.")
                    return
                total_pages = max(
                    1, (total + NOTES_PER_PAGE - 1) // NOTES_PER_PAGE
                )
                if page > total_pages:
                    await _send(
                        ctx,
                        f"Page {page} is out of range (1-{total_pages}).",
                    )
                    return
                rows = await asyncio.to_thread(
                    note_store.list_notes,
                    user_id,
                    guild_id,
                    limit=NOTES_PER_PAGE,
                    offset=(page - 1) * NOTES_PER_PAGE,
                    db_path=self.db_path,
                )
            except Exception as exc:
                logger.warning(
                    "notes.list_failed error=%s", type(exc).__name__
                )
                await _send(ctx, "Could not load your notes right now.")
                return
            lines = [
                f"**Your notes (Page {page}/{total_pages})** - {total} total"
            ]
            lines.extend(_note_line(note) for note in rows)
            await _send(ctx, "\n".join(lines))
            return

        if sub == "show":
            note_id = _parse_positive_int(rest, allow_hash=True)
            if note_id is None:
                await _send(ctx, f"Usage: `{prefix}notes show <id>`")
                return
            try:
                note = await asyncio.to_thread(
                    note_store.get_note,
                    note_id,
                    user_id,
                    guild_id,
                    db_path=self.db_path,
                )
            except Exception as exc:
                logger.warning(
                    "notes.show_failed error=%s", type(exc).__name__
                )
                await _send(ctx, "Could not load that note right now.")
                return
            if note is None:
                await _send(ctx, f"No note with ID {note_id} here.")
                return
            date = (note.created_at or "")[:10]
            header = f"**Note #{note.id}**"
            if date:
                header += f" — {date}"
            body = note_store.display_text(note.text)
            await _send(ctx, f"{header}\n{body}")
            return

        if sub == "search":
            if not rest:
                await _send(ctx, f"Usage: `{prefix}notes search <query>`")
                return
            try:
                rows = await asyncio.to_thread(
                    note_store.search_notes,
                    user_id,
                    guild_id,
                    rest,
                    limit=SEARCH_RESULT_LIMIT,
                    db_path=self.db_path,
                )
            except ValueError as exc:
                await _send(ctx, note_store.display_text(str(exc), 300))
                return
            except Exception as exc:
                logger.warning(
                    "notes.search_failed error=%s", type(exc).__name__
                )
                await _send(ctx, "Could not search your notes right now.")
                return
            if not rows:
                await _send(ctx, "No notes matched that search.")
                return
            lines = [f"**Search results ({len(rows)})**"]
            lines.extend(_note_line(note) for note in rows)
            await _send(ctx, "\n".join(lines))
            return

        # sub == "delete"
        note_id = _parse_positive_int(rest, allow_hash=True)
        if note_id is None:
            await _send(ctx, f"Usage: `{prefix}notes delete <id>`")
            return
        try:
            note = await asyncio.to_thread(
                note_store.get_note,
                note_id,
                user_id,
                guild_id,
                db_path=self.db_path,
            )
        except Exception as exc:
            logger.warning("notes.delete_lookup_failed error=%s", type(exc).__name__)
            await _send(ctx, "Could not load that note right now.")
            return
        if note is None:
            await _send(ctx, f"No note with ID {note_id} here.")
            return
        view = DeleteConfirmView(self, ctx, kind="note", note_id=note_id)
        view.message = await _send_with_view(
            ctx, f"Delete note #{note_id}? This cannot be undone.", view
        )

    # ------------------------------------------------------------------
    # Lists / checklists
    # ------------------------------------------------------------------

    async def _resolve_add_target(self, user_id, guild_id, raw):
        """Split ``<name> <item>`` using the longest known checklist prefix."""
        text = raw.strip()
        if not text:
            return None, None
        if text[:1] in ("'", '"'):
            quote = text[0]
            end = text.find(quote, 1)
            if end > 1:
                name = text[1:end].strip()
                rest = text[end + 1 :].strip()
                if name and rest:
                    return name, rest
        try:
            existing = await asyncio.to_thread(
                note_store.list_lists, user_id, guild_id, db_path=self.db_path
            )
        except Exception:
            existing = []
        lowered = text.casefold()
        if any(checklist.name.casefold() == lowered for checklist in existing):
            return None, None
        for checklist in sorted(existing, key=lambda row: len(row.name), reverse=True):
            name = checklist.name
            if lowered.startswith(name.casefold()):
                remainder = text[len(name) :]
                if remainder[:1].isspace() and remainder.strip():
                    return name, remainder.strip()
        parts = text.split(None, 1)
        if len(parts) == 2:
            return parts[0], parts[1].strip()
        return None, None

    @commands.hybrid_command(
        name="lists",
        aliases=["checklist", "checklists", "todo", "todos"],
        description="Manage your personal checklists.",
    )
    @app_commands.describe(args="create <name> | list | show <name> | add <name> <item> | done/undo/remove <name> <id> | delete <name>")
    async def lists(self, ctx, *, args: str = ""):
        """Manage your personal checklists.

        Usage: create <name>, list, show <name> [page], add <name> <item>,
        done <name> <item_id>, undo <name> <item_id>, remove <name> <item_id>,
        delete <name>.
        Examples: `lists create groceries`, `lists add groceries milk`,
        `lists show groceries`, `lists done groceries 3`, `lists delete groceries`.
        """
        prefix = _prefix(ctx)
        self.lists.help = _lists_help(prefix)
        raw = str(args or "").strip()
        if not raw:
            await _send(ctx, _lists_help(prefix))
            return
        parts = raw.split(None, 1)
        sub = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""
        aliases = {
            "new": "create",
            "make": "create",
            "ls": "list",
            "view": "show",
            "get": "show",
            "check": "done",
            "complete": "done",
            "uncheck": "undo",
            "uncomplete": "undo",
            "reopen": "undo",
            "del": "delete",
            "rm": "delete",
            "remove_list": "delete",
        }
        sub = aliases.get(sub, sub)
        if sub not in _LIST_SUBCOMMANDS:
            await _send(ctx, _lists_help(prefix))
            return

        user_id, guild_id = _scope(ctx)
        if user_id is None:
            await _send(ctx, "Could not identify your Discord user.")
            return

        if sub == "create":
            if not rest:
                await _send(ctx, f"Usage: `{prefix}lists create <name>`")
                return
            try:
                checklist = await asyncio.to_thread(
                    note_store.create_list,
                    user_id,
                    guild_id,
                    rest,
                    db_path=self.db_path,
                )
            except ValueError as exc:
                await _send(ctx, note_store.display_text(str(exc), 300))
                return
            except Exception as exc:
                logger.warning(
                    "lists.create_failed error=%s", type(exc).__name__
                )
                await _send(ctx, "Could not create that checklist right now.")
                return
            name = note_store.bounded_text(checklist.name, 100)
            await _send(ctx, f"Checklist '{name}' created.")
            return

        if sub == "list":
            try:
                rows = await asyncio.to_thread(
                    note_store.list_lists,
                    user_id,
                    guild_id,
                    db_path=self.db_path,
                )
            except Exception as exc:
                logger.warning("lists.list_failed error=%s", type(exc).__name__)
                await _send(ctx, "Could not load your checklists right now.")
                return
            if not rows:
                await _send(ctx, "You have no checklists.")
                return
            lines = ["**Your checklists**"]
            for checklist in rows:
                name = note_store.bounded_text(checklist.name, 100)
                lines.append(f"- {name} (#{checklist.id})")
            await _send(ctx, "\n".join(lines))
            return

        if sub == "add":
            name, item_text = await self._resolve_add_target(
                user_id, guild_id, rest
            )
            if not name or not item_text:
                await _send(ctx, f"Usage: `{prefix}lists add <name> <item>`")
                return
            try:
                item = await asyncio.to_thread(
                    note_store.add_list_item,
                    user_id,
                    guild_id,
                    name,
                    item_text,
                    db_path=self.db_path,
                )
                checklist = await asyncio.to_thread(
                    note_store.get_list,
                    user_id,
                    guild_id,
                    name,
                    db_path=self.db_path,
                )
            except note_store.ChecklistNotFound as exc:
                await _send(ctx, note_store.display_text(str(exc), 300))
                return
            except ValueError as exc:
                await _send(ctx, note_store.display_text(str(exc), 300))
                return
            except Exception as exc:
                logger.warning(
                    "lists.add_item_failed error=%s", type(exc).__name__
                )
                await _send(ctx, "Could not add that item right now.")
                return
            label = checklist.name if checklist is not None else name
            label = note_store.bounded_text(label, 100)
            await _send(
                ctx,
                f"Added item #{item.id} to checklist '{label}'.",
            )
            return

        if sub in ("done", "undo", "remove"):
            name, sep, item_part = rest.rpartition(" ")
            name = name.strip()
            item_id = _parse_positive_int(item_part, allow_hash=True) if sep else None
            usage = (
                f"Usage: `{prefix}lists {sub} <name> <item_id>`"
            )
            if not name or item_id is None:
                await _send(ctx, usage)
                return
            try:
                if sub == "done":
                    await asyncio.to_thread(
                        note_store.complete_list_item,
                        user_id,
                        guild_id,
                        name,
                        item_id,
                        db_path=self.db_path,
                    )
                elif sub == "undo":
                    await asyncio.to_thread(
                        note_store.uncomplete_list_item,
                        user_id,
                        guild_id,
                        name,
                        item_id,
                        db_path=self.db_path,
                    )
                else:
                    await asyncio.to_thread(
                        note_store.remove_list_item,
                        user_id,
                        guild_id,
                        name,
                        item_id,
                        db_path=self.db_path,
                    )
                checklist = await asyncio.to_thread(
                    note_store.get_list,
                    user_id,
                    guild_id,
                    name,
                    db_path=self.db_path,
                )
            except (
                note_store.ChecklistNotFound,
                note_store.ChecklistItemNotFound,
            ) as exc:
                await _send(ctx, note_store.display_text(str(exc), 300))
                return
            except ValueError as exc:
                await _send(ctx, note_store.display_text(str(exc), 300))
                return
            except Exception as exc:
                logger.warning(
                    "lists.%s_failed error=%s", sub, type(exc).__name__
                )
                await _send(ctx, "Could not update that checklist right now.")
                return
            label = checklist.name if checklist is not None else name
            label = note_store.bounded_text(label, 100)
            if sub == "done":
                message = f"Item #{item_id} marked done in checklist '{label}'."
            elif sub == "undo":
                message = (
                    f"Item #{item_id} marked not done in checklist '{label}'."
                )
            else:
                message = f"Removed item #{item_id} from checklist '{label}'."
            await _send(ctx, message)
            return

        if sub == "show":
            if not rest:
                await _send(ctx, f"Usage: `{prefix}lists show <name> [page]`")
                return
            page = 1
            try:
                checklist = await asyncio.to_thread(
                    note_store.get_list,
                    user_id,
                    guild_id,
                    rest,
                    db_path=self.db_path,
                )
                if checklist is None:
                    before, sep, maybe_page = rest.rpartition(" ")
                    if sep and maybe_page.isdigit() and before.strip():
                        candidate = await asyncio.to_thread(
                            note_store.get_list,
                            user_id,
                            guild_id,
                            before.strip(),
                            db_path=self.db_path,
                        )
                        if candidate is not None:
                            checklist = candidate
                            page = int(maybe_page)
                if checklist is None:
                    name = note_store.bounded_text(rest, 100)
                    await _send(ctx, f"No checklist named '{name}'.")
                    return
                if page < 1:
                    await _send(ctx, "Page must be a positive number.")
                    return
                items = await asyncio.to_thread(
                    note_store.list_list_items,
                    user_id,
                    guild_id,
                    checklist.name,
                    db_path=self.db_path,
                )
            except ValueError as exc:
                await _send(ctx, note_store.display_text(str(exc), 300))
                return
            except note_store.ChecklistNotFound as exc:
                await _send(ctx, note_store.display_text(str(exc), 300))
                return
            except Exception as exc:
                logger.warning("lists.show_failed error=%s", type(exc).__name__)
                await _send(ctx, "Could not load that checklist right now.")
                return
            total = len(items)
            if total == 0:
                name = note_store.bounded_text(checklist.name, 100)
                await _send(ctx, f"Checklist '{name}' has no items yet.")
                return
            total_pages = max(1, (total + ITEMS_PER_PAGE - 1) // ITEMS_PER_PAGE)
            if page > total_pages:
                await _send(
                    ctx,
                    f"No checklist items on that page. "
                    f"(Page {page} of {total_pages})",
                )
                return
            done = sum(1 for item in items if item.done)
            name = note_store.bounded_text(checklist.name, 100)
            lines = [
                f"**Checklist: {name} (Page {page}/{total_pages})** - "
                f"{done}/{total} done"
            ]
            start = (page - 1) * ITEMS_PER_PAGE
            for item in items[start : start + ITEMS_PER_PAGE]:
                mark = "x" if item.done else " "
                text = note_store.bounded_text(item.text, 100)
                lines.append(f"#{item.id} [{mark}] {text}")
            await _send(ctx, "\n".join(lines))
            return

        # sub == "delete"
        if not rest:
            await _send(ctx, f"Usage: `{prefix}lists delete <name>`")
            return
        try:
            checklist = await asyncio.to_thread(
                note_store.get_list,
                user_id,
                guild_id,
                rest,
                db_path=self.db_path,
            )
        except ValueError as exc:
            await _send(ctx, note_store.display_text(str(exc), 300))
            return
        except Exception as exc:
            logger.warning("lists.delete_lookup_failed error=%s", type(exc).__name__)
            await _send(ctx, "Could not load that checklist right now.")
            return
        if checklist is None:
            name = note_store.bounded_text(rest, 100)
            await _send(ctx, f"No checklist named '{name}'.")
            return
        name = note_store.bounded_text(checklist.name, 100)
        view = DeleteConfirmView(
            self, ctx, kind="list", list_name=checklist.name
        )
        view.message = await _send_with_view(
            ctx,
            f"Delete checklist '{name}'? This cannot be undone.",
            view,
        )

    async def _user_notes(self, interaction, limit=25):
        user_id = interaction_user_id(interaction)
        guild_id = interaction_guild_id(interaction)
        if not user_id:
            return []
        try:
            return await asyncio.to_thread(
                note_store.list_notes,
                user_id,
                guild_id,
                limit=limit,
                db_path=self.db_path,
            )
        except Exception:
            return []

    async def _user_lists(self, interaction):
        user_id = interaction_user_id(interaction)
        guild_id = interaction_guild_id(interaction)
        if not user_id:
            return []
        try:
            return await asyncio.to_thread(
                note_store.list_lists,
                user_id,
                guild_id,
                db_path=self.db_path,
            )
        except Exception:
            return []

    @notes.autocomplete("args")
    async def notes_autocomplete(self, interaction, current):
        text = str(current or "").strip()
        parts = text.split(None, 1)
        sub = parts[0].lower() if parts else ""
        if sub in ("show", "view", "get", "delete", "del", "rm"):
            command = "show" if sub in ("show", "view", "get") else "delete"
            notes = await self._user_notes(interaction)
            choices = [
                (f"{command} {note.id} — {note_store.bounded_text(note.text, 50)}",
                 f"{command} {note.id}")
                for note in notes
            ]
            await respond_autocomplete(interaction, filter_choices(choices, text))
            return
        await respond_autocomplete(
            interaction,
            filter_choices([(item, item) for item in NOTES_SUBCOMMANDS], text),
        )

    @lists.autocomplete("args")
    async def lists_autocomplete(self, interaction, current):
        text = str(current or "").strip()
        parts = text.split(None, 1)
        sub = parts[0].lower() if parts else ""
        if sub in ("show", "view", "get", "delete", "del", "rm", "done", "undo", "remove", "add"):
            command = {
                "view": "show",
                "get": "show",
                "del": "delete",
                "rm": "delete",
            }.get(sub, sub)
            lists = await self._user_lists(interaction)
            choices = [
                (f"{command} {note_store.bounded_text(checklist.name, 60)}",
                 f"{command} {checklist.name}")
                for checklist in lists
            ]
            await respond_autocomplete(interaction, filter_choices(choices, text))
            return
        await respond_autocomplete(
            interaction,
            filter_choices([(item, item) for item in LISTS_SUBCOMMANDS], text),
        )


async def setup(bot):
    await bot.add_cog(NotesCog(bot))
    logger.info("NotesCog loaded.")
