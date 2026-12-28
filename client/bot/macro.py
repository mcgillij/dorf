import logging
import re
import sqlite3
from datetime import datetime, timezone

import discord
from discord import app_commands
from discord.ext import commands

from bot import server_config
from bot.constants import MACRO_DB
from bot.db import open_db
from bot.migrations import MACROS_MIGRATIONS, apply_migrations
from bot.slash import (
    filter_choices,
    interaction_guild_id,
    respond_autocomplete,
)
from bot.ui import ConfirmView, PaginatedView, send_confirmation
from bot.utilities import split_message

logger = logging.getLogger(__name__)

NAME_MAX = 50
RESPONSE_MAX = 2000
DESCRIPTION_MAX = 200
ALIAS_MAX = 100
USAGE_MAX = 300
MACROS_PER_PAGE = 10

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_EDITABLE_FIELDS = ("response", "description", "alias", "usage")
_OPTIONAL_FIELDS = {"description", "alias", "usage"}


def _validate_name(name):
    """Return a lowercase macro name or raise ValueError with a friendly reason."""
    normalized = name.lower()
    if not normalized:
        raise ValueError("Macro name cannot be empty.")
    if len(normalized) > NAME_MAX:
        raise ValueError(f"Macro name must be at most {NAME_MAX} characters.")
    if not _NAME_RE.fullmatch(normalized):
        raise ValueError(
            "Macro names may only use lowercase letters, numbers, `_` and `-` "
            "(no spaces or punctuation)."
        )
    return normalized


def _parse_aliases(raw, macro_name):
    """Normalize a comma-separated alias string into a list of trigger names."""
    aliases = []
    for part in raw.split(","):
        token = part.strip().lower()
        if not token:
            continue
        if token == macro_name:
            raise ValueError("An alias cannot be the same as the macro name.")
        if len(token) > NAME_MAX:
            raise ValueError(
                f"Each alias must be at most {NAME_MAX} characters."
            )
        if not _NAME_RE.fullmatch(token):
            raise ValueError(
                f"Alias `{token}` is invalid: use lowercase letters, numbers, "
                "`_` and `-` only."
            )
        if token not in aliases:
            aliases.append(token)
    canonical = ",".join(aliases)
    if len(canonical) > ALIAS_MAX:
        raise ValueError(
            f"Aliases must be at most {ALIAS_MAX} characters in total."
        )
    return aliases, canonical or None


def _stored_aliases(raw):
    return [part.strip().lower() for part in (raw or "").split(",") if part.strip()]


class MacroCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.db = open_db(MACRO_DB)
        self._create_table()

    def _create_table(self):
        # Names are mutable. Only moderators may manage legacy rows.
        apply_migrations(
            self.db,
            MACROS_MIGRATIONS,
            "macros.db",
            path=MACRO_DB,
        )

    def cog_unload(self):
        self.db.close()

    def _is_bot_command(self, name):
        if self.bot is None:
            return False
        get_command = getattr(self.bot, "get_command", None)
        return callable(get_command) and get_command(name) is not None

    def _is_mod(self, ctx):
        permissions = getattr(ctx.author, "guild_permissions", None)
        return bool(permissions and permissions.manage_messages)

    def _can_manage(self, ctx, row):
        return row[7] == ctx.author.id or self._is_mod(ctx)

    def _fetch_by_name(self, guild_id, name):
        cur = self.db.execute(
            "SELECT id, name, response, description, alias, usage, created_by, "
            "creator_id FROM macros WHERE guild_id = ? AND name = ?",
            (guild_id, name.lower()),
        )
        return cur.fetchone()

    def _fetch_by_alias(self, guild_id, token):
        """Return matching macro rows for an alias token, deterministically."""
        cur = self.db.execute(
            "SELECT id, name, response, description, alias, usage, created_by, "
            "creator_id FROM macros WHERE guild_id = ? AND alias IS NOT NULL "
            "ORDER BY name, id",
            (guild_id,),
        )
        matches = []
        for row in cur.fetchall():
            if token.lower() in _stored_aliases(row[4]):
                matches.append(row)
        return matches

    async def _send_text(self, target, text):
        for chunk in split_message(text):
            await target.send(chunk, allowed_mentions=discord.AllowedMentions.none())

    async def _disabled(self, ctx):
        if server_config.is_feature_enabled(ctx.guild.id, "macros"):
            return False
        await ctx.send("Macros are disabled in this server. Ask an admin to enable `features.macros`.")
        return True

    def _format_detail(self, row):
        description = row[3] or "(none)"
        aliases = _stored_aliases(row[4])
        alias_text = ", ".join(f"`{alias}`" for alias in aliases) if aliases else "(none)"
        usage = row[5] or "(none)"
        if row[6]:
            creator = row[6]
        elif row[7] is not None:
            creator = f"User {row[7]}"
        else:
            creator = "Unknown"
        response = row[2] if row[2] is not None else ""
        return (
            f"**Macro `{row[1]}`**\n"
            f"Creator: {creator}\n"
            f"Description: {description}\n"
            f"Aliases: {alias_text}\n"
            f"Usage: {usage}\n"
            f"Response:\n{response}"
        )

    @commands.hybrid_command(
        description="Add a macro: addmacro <name> <response>. Response max 2000 chars.",
    )
    @app_commands.describe(name="macro trigger name", response="macro response text")
    async def addmacro(self, ctx, name: str, *, response: str):
        """Add a macro: addmacro <name> <response>. Response max 2000 chars."""
        if ctx.guild is None:
            await ctx.send("This command can only be used in a server.")
            return
        if await self._disabled(ctx):
            return
        try:
            normalized = _validate_name(name)
        except ValueError as exc:
            await ctx.send(str(exc))
            return
        if self._is_bot_command(normalized):
            await ctx.send(
                f"`{normalized}` is a bot command, so it cannot be used as a macro name."
            )
            return
        if not response.strip():
            await ctx.send("The macro response cannot be empty.")
            return
        if len(response) > RESPONSE_MAX:
            await ctx.send(
                f"Macro response must be at most {RESPONSE_MAX} characters "
                f"(got {len(response)})."
            )
            return
        try:
            with self.db:
                self.db.execute(
                    "INSERT INTO macros (guild_id, name, response, created_by, "
                    "creator_id) VALUES (?, ?, ?, ?, ?)",
                    (
                        ctx.guild.id,
                        normalized,
                        response,
                        str(ctx.author),
                        ctx.author.id,
                    ),
                )
            await ctx.send(f"Macro `{normalized}` added! ✅")
        except sqlite3.IntegrityError:
            await ctx.send("A macro with that name already exists.")

    @commands.hybrid_command(description="Delete a macro by its exact name.")
    @app_commands.describe(name="macro name to delete")
    async def delmacro(self, ctx, name: str):
        """Delete a macro by its exact name."""
        if ctx.guild is None:
            await ctx.send("This command can only be used in a server.")
            return
        if await self._disabled(ctx):
            return
        row = self._fetch_by_name(ctx.guild.id, name)
        if not row:
            await ctx.send("No such macro found.")
            return
        if not self._can_manage(ctx, row):
            await ctx.send(
                "You can only delete macros you created (or have Manage Messages)."
            )
            return
        macro_name = row[1]

        def delete(_interaction):
            fresh = self._fetch_by_name(ctx.guild.id, macro_name)
            if not fresh:
                return "No such macro found."
            if not self._can_manage(ctx, fresh):
                return (
                    "You can only delete macros you created "
                    "(or have Manage Messages)."
                )
            with self.db:
                self.db.execute(
                    "DELETE FROM macros WHERE guild_id = ? AND id = ?",
                    (ctx.guild.id, fresh[0]),
                )
            return f"Macro `{fresh[1]}` deleted."

        view = ConfirmView(
            ctx,
            on_confirm=delete,
            cancel_message=f"Deletion of macro `{macro_name}` cancelled.",
            timeout=60,
        )
        await send_confirmation(
            ctx, f"Delete macro `{macro_name}`? This cannot be undone.", view
        )

    @commands.hybrid_command(description="Show a macro's response, description, aliases, usage and creator.")
    @app_commands.describe(name="macro name or alias")
    async def showmacro(self, ctx, name: str):
        """Show a macro's response, description, aliases, usage and creator."""
        if ctx.guild is None:
            await ctx.send("This command can only be used in a server.")
            return
        if await self._disabled(ctx):
            return
        row = self._fetch_by_name(ctx.guild.id, name)
        if not row:
            matches = self._fetch_by_alias(ctx.guild.id, name)
            if len(matches) > 1:
                await ctx.send(
                    f"Alias `{name.lower()}` matches multiple macros; "
                    "use the exact macro name."
                )
                return
            row = matches[0] if matches else None
        if not row:
            await ctx.send("No such macro found.")
            return
        await self._send_text(ctx, self._format_detail(row))

    @commands.hybrid_command(
        description="Edit or inspect a macro: editmacro <name> <field> <value>.",
    )
    @app_commands.describe(
        name="macro name",
        field="response, description, alias, or usage",
        value="new value (- or empty clears optional fields)",
    )
    async def editmacro(
        self,
        ctx,
        name: str,
        field: str = None,
        *,
        value: str = None,
    ):
        """Edit a macro field: editmacro <name> <response|description|alias|usage> <value>.

        Response is required (max 2000 chars). Optional fields description
        (200), alias (100 total, comma-separated trigger names) and usage (300)
        can be cleared with `-` or an empty value. Only the creator or a member
        with Manage Messages may edit. Without a field, shows the current macro.
        """
        if ctx.guild is None:
            await ctx.send("This command can only be used in a server.")
            return
        if await self._disabled(ctx):
            return
        row = self._fetch_by_name(ctx.guild.id, name)
        if not row:
            await ctx.send("No such macro found.")
            return
        if field is None:
            await self._send_text(ctx, self._format_detail(row))
            return
        if not self._can_manage(ctx, row):
            await ctx.send(
                "You can only edit macros you created (or have Manage Messages)."
            )
            return
        field_name = field.strip().lower()
        if field_name not in _EDITABLE_FIELDS:
            await ctx.send(
                "Unknown field. Valid fields: response, description, alias, usage."
            )
            return
        if value is None:
            await ctx.send(
                f"Missing value. Usage: `editmacro {row[1]} {field_name} <value>`"
            )
            return

        if field_name == "response":
            if not value.strip():
                await ctx.send("The macro response cannot be empty.")
                return
            if len(value) > RESPONSE_MAX:
                await ctx.send(
                    f"Macro response must be at most {RESPONSE_MAX} characters "
                    f"(got {len(value)})."
                )
                return
            stored = value
        elif field_name in _OPTIONAL_FIELDS and value.strip() in ("", "-"):
            stored = None
        elif field_name == "description":
            if len(value) > DESCRIPTION_MAX:
                await ctx.send(
                    f"Description must be at most {DESCRIPTION_MAX} characters "
                    f"(got {len(value)})."
                )
                return
            stored = value
        elif field_name == "usage":
            if len(value) > USAGE_MAX:
                await ctx.send(
                    f"Usage must be at most {USAGE_MAX} characters "
                    f"(got {len(value)})."
                )
                return
            stored = value
        else:  # alias
            try:
                aliases, stored = _parse_aliases(value, row[1])
            except ValueError as exc:
                await ctx.send(str(exc))
                return
            for alias in aliases:
                if self._is_bot_command(alias):
                    await ctx.send(
                        f"Alias `{alias}` is a bot command, so it cannot be used."
                    )
                    return
            if stored is not None:
                cur = self.db.execute(
                    "SELECT id, name, alias FROM macros WHERE guild_id = ? AND id != ?",
                    (ctx.guild.id, row[0]),
                )
                for other_id, other_name, other_alias in cur.fetchall():
                    for alias in aliases:
                        if alias == other_name:
                            await ctx.send(
                                f"Alias `{alias}` is already the name of macro "
                                f"`{other_name}`."
                            )
                            return
                        if alias in _stored_aliases(other_alias):
                            await ctx.send(
                                f"Alias `{alias}` is already used by macro "
                                f"`{other_name}`."
                            )
                            return
        updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self.db:
            self.db.execute(
                f"UPDATE macros SET {field_name} = ?, updated_at = ? "
                "WHERE guild_id = ? AND id = ?",
                (stored, updated_at, ctx.guild.id, row[0]),
            )
        if stored is None:
            await ctx.send(f"Cleared `{field_name}` for macro `{row[1]}`.")
        else:
            await ctx.send(f"Updated `{field_name}` for macro `{row[1]}`.")

    @commands.hybrid_command(description="Show a concise, paginated list of macros in this server.")
    async def listmacros(self, ctx, page: int = 1):
        """Show a concise, paginated list of macros in this server."""
        if ctx.guild is None:
            await ctx.send("This command can only be used in a server.")
            return
        if await self._disabled(ctx):
            return
        total = self.db.execute(
            "SELECT COUNT(*) FROM macros WHERE guild_id = ?",
            (ctx.guild.id,),
        ).fetchone()[0]
        if not total:
            await ctx.send("No macros set up in this server.")
            return
        total_pages = max(1, (total + MACROS_PER_PAGE - 1) // MACROS_PER_PAGE)
        page = max(1, min(int(page), total_pages))

        def render(index):
            current = index + 1
            rows = self.db.execute(
                "SELECT name, description, alias FROM macros WHERE guild_id = ? "
                "ORDER BY name LIMIT ? OFFSET ?",
                (ctx.guild.id, MACROS_PER_PAGE, index * MACROS_PER_PAGE),
            ).fetchall()
            lines = []
            for name, description, alias in rows:
                entry = f"`{name}`"
                if description:
                    short = " ".join(description.split())
                    if len(short) > 60:
                        short = short[:57] + "..."
                    entry += f" — {short}"
                aliases = _stored_aliases(alias)
                if aliases:
                    entry += (
                        " (aliases: " + ", ".join(f"`{a}`" for a in aliases) + ")"
                    )
                lines.append(entry)
            header = (
                f"Available macros: (Page {current}/{total_pages}) - {total} total"
            )
            return {
                "content": header + "\n" + "\n".join(lines),
                "allowed_mentions": discord.AllowedMentions.none(),
            }

        view = PaginatedView(
            ctx,
            render_page=render,
            total_pages=total_pages,
            initial_page=page - 1,
            timeout=120,
        )
        await view.send(ctx)

    def _macro_name_rows(self, interaction, limit=100):
        guild_id = interaction_guild_id(interaction)
        if not guild_id:
            return []
        try:
            return self.db.execute(
                "SELECT name, description FROM macros WHERE guild_id = ? "
                "ORDER BY name LIMIT ?",
                (guild_id, max(1, min(int(limit), 100))),
            ).fetchall()
        except Exception:
            return []

    @delmacro.autocomplete("name")
    @showmacro.autocomplete("name")
    @editmacro.autocomplete("name")
    async def macro_name_autocomplete(self, interaction, current):
        choices = []
        for name, description in self._macro_name_rows(interaction):
            label = str(name)
            if description:
                label += f" — {' '.join(str(description).split())[:50]}"
            choices.append((label, str(name)))
        await respond_autocomplete(interaction, filter_choices(choices, current))

    @editmacro.autocomplete("field")
    async def macro_field_autocomplete(self, interaction, current):
        await respond_autocomplete(
            interaction,
            filter_choices(
                [(field, field) for field in _EDITABLE_FIELDS], current
            ),
        )

    @commands.Cog.listener()
    async def on_message(self, message):
        if message.guild is None:
            return  # Ignore DMs
        if message.author.bot:
            return
        if not server_config.is_feature_enabled(message.guild.id, "macros"):
            return

        if not message.content.startswith("!"):
            return

        parts = message.content[1:].split()
        if not parts:
            return
        command_name = parts[0].lower()

        # Real commands take precedence over macros (prevents double responses)
        if self._is_bot_command(command_name):
            return

        # Exact macro name wins over any alias.
        cur = self.db.execute(
            "SELECT response FROM macros WHERE guild_id = ? AND name = ?",
            (message.guild.id, command_name),
        )
        result = cur.fetchone()
        if result:
            if result[0]:
                await self._send_text(message.channel, result[0])
            return

        # Fall back to guild aliases only when unambiguous.
        matches = self._fetch_by_alias(message.guild.id, command_name)
        if len(matches) > 1:
            logger.warning(
                "macro.alias.ambiguous guild_id=%s alias=%s macros=%s",
                message.guild.id,
                command_name,
                [row[1] for row in matches],
            )
            return
        if len(matches) == 1 and matches[0][2]:
            await self._send_text(message.channel, matches[0][2])


async def setup(bot):
    logger.info("Loading MacroCog...")
    await bot.add_cog(MacroCog(bot))
