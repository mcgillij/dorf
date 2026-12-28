import logging

import discord
from discord import app_commands
from discord.ext import commands

from bot import server_config
from bot.db import open_db
from bot.migrations import QUOTES_MIGRATIONS, apply_migrations
from bot.slash import (
    filter_choices,
    filter_int_choices,
    interaction_channel_id,
    interaction_guild_id,
    respond_autocomplete,
)
from bot.ui import ConfirmView, PaginatedView, send_confirmation
from bot.utilities import split_message

logger = logging.getLogger(__name__)
QUOTE_DB = "quotes.db"
QUOTES_PER_PAGE = 5
SEARCH_PER_PAGE = 10
MAX_SEARCH_RESULTS = 100


def _format_quote(quote_id, author, text, *, source=None, pinned=False):
    line = f"**#{quote_id}**"
    if pinned:
        line += " 📌 pinned"
    line += " "
    if author:
        line += f"{author}: "
    line += text
    if source:
        line += f" - {source}"
    return line


class DeleteQuoteConfirmView(ConfirmView):
    """Two-button confirmation prompt for deletequote."""

    def __init__(self, cog, ctx, quote_id):
        self.cog = cog
        self.ctx = ctx
        self.quote_id = quote_id

        def delete(_interaction):
            deleted = cog._delete_quote(ctx, quote_id)
            return (
                f"Quote #{quote_id} deleted! 🗑️"
                if deleted
                else "Quote not found!"
            )

        super().__init__(
            ctx,
            on_confirm=delete,
            cancel_message=f"Deletion of quote #{quote_id} cancelled.",
            timeout=60,
        )


class QuoteCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.quote_emoji = "🏆"
        self.db = open_db(QUOTE_DB)
        # Older rows have no trustworthy audience. Migrations preserve them with NULL scope.
        apply_migrations(
            self.db,
            QUOTES_MIGRATIONS,
            "quotes.db",
            path=QUOTE_DB,
        )

    def cog_unload(self):
        self.db.close()

    def cog_check(self, ctx):
        if ctx.guild is None:
            raise commands.NoPrivateMessage()
        return True

    async def _disabled(self, ctx):
        if server_config.is_feature_enabled(ctx.guild.id, "quotes"):
            return False
        await ctx.send("Quotes are disabled in this server. Ask an admin to enable `features.quotes`.")
        return True

    @commands.Cog.listener()
    async def on_reaction_add(self, reaction: discord.Reaction, user: discord.User):
        if user.bot or str(reaction.emoji) != self.quote_emoji:
            return
        message = reaction.message
        if message.guild is None:
            return
        if not server_config.is_feature_enabled(message.guild.id, "quotes"):
            return
        scope = (message.guild.id, message.channel.id)
        with self.db:
            result = self.db.execute(
                """
                INSERT INTO quotes (guild_id, channel_id, author, quote_text, added_by, source)
                SELECT ?, ?, ?, ?, ?, ?
                WHERE NOT EXISTS (
                    SELECT 1 FROM quotes WHERE guild_id = ? AND channel_id = ?
                    AND author = ? AND quote_text = ?
                )
                """,
                (*scope, str(message.author), message.content, str(user), message.jump_url,
                 *scope, str(message.author), message.content),
            )
        if result.rowcount:
            await message.channel.send(f"🏆 Quote saved from {message.author.display_name}!")

    def _quote_scope(self, interaction):
        return interaction_guild_id(interaction), interaction_channel_id(interaction)

    def _quote_id_rows(self, interaction, limit=100):
        guild_id, channel_id = self._quote_scope(interaction)
        if not guild_id or not channel_id:
            return []
        try:
            return self.db.execute(
                "SELECT id, quote_text FROM quotes WHERE guild_id = ? AND channel_id = ? "
                "ORDER BY id DESC LIMIT ?",
                (guild_id, channel_id, max(1, min(int(limit), 100))),
            ).fetchall()
        except Exception:
            return []

    @commands.hybrid_command(
        name="quote",
        aliases=["q"],
        description="Show a random quote, or find one by ID, keyword, or pinned.",
    )
    @app_commands.describe(arg="quote ID, keyword, pinned, or pinned <keyword>")
    async def quote(self, ctx, arg: str = None):
        """Show a random quote from this channel or find one by ID or keyword.
        Use `quote pinned` for a random pinned quote, or `quote pinned <keyword>`."""
        if await self._disabled(ctx):
            return
        arg = str(arg).strip() if arg is not None else None
        query = (
            "SELECT id, author, quote_text, source, pinned FROM quotes "
            "WHERE guild_id = ? AND channel_id = ?"
        )
        params = [ctx.guild.id, ctx.channel.id]
        pinned_only = False
        keyword = None
        by_id = False
        if arg is None or arg == "":
            pass
        elif arg.lower() == "pinned":
            pinned_only = True
        elif arg.lower().startswith("pinned "):
            pinned_only = True
            keyword = arg[len("pinned ") :].strip()
        elif arg.isdigit():
            by_id = True
            query += " AND id = ?"
            params.append(arg)
        else:
            keyword = arg

        if pinned_only:
            query += " AND pinned = 1"
        if keyword:
            if keyword.isdigit():
                by_id = True
                query += " AND id = ?"
                params.append(keyword)
            else:
                query += " AND quote_text LIKE ?"
                params.append(f"%{keyword}%")
        if not by_id and keyword is None:
            query += " ORDER BY RANDOM()"

        result = self.db.execute(query + " LIMIT 1", params).fetchone()
        if not result:
            await ctx.send("Quote not found!")
            return
        quote_id, author, text, source, pinned = result
        formatted = _format_quote(
            quote_id, author, text, source=source, pinned=bool(pinned)
        )
        for chunk in split_message(formatted):
            await ctx.send(chunk)

    @commands.hybrid_command(
        name="addquote",
        aliases=["aq"],
        description="Add a quote for this channel (optionally author|quote).",
    )
    @app_commands.describe(text="quote text, optionally prefixed with author|")
    async def addquote(self, ctx, *, text):
        """Add a quote for this channel. Optionally prefix it with author|."""
        if await self._disabled(ctx):
            return
        author, separator, quote = text.partition("|")
        if not separator:
            author, quote = None, text
        else:
            author = author.strip()
        with self.db:
            self.db.execute(
                """INSERT INTO quotes (guild_id, channel_id, author, quote_text, added_by)
                   VALUES (?, ?, ?, ?, ?)""",
                (ctx.guild.id, ctx.channel.id, author, quote.strip(), str(ctx.author)),
            )
        await ctx.send("Quote added! ✅")

    @commands.hybrid_command(
        name="listquotes",
        aliases=["lq"],
        description="List this channel's quotes, five per page (or pinned only).",
    )
    @app_commands.describe(page="page number, or 'pinned [page]'")
    async def listquotes(self, ctx, *, page: str = "1"):
        """List this channel's quotes, five per page.
        Use `listquotes pinned [page]` to list only pinned quotes."""
        if await self._disabled(ctx):
            return
        pinned_only = False
        parts = str(page).split()
        if parts and parts[0].lower() in ("pinned", "pins", "pin"):
            pinned_only = True
            parts = parts[1:]
        try:
            page_number = int(parts[0]) if parts else 1
        except ValueError:
            page_number = 1
        if page_number < 1:
            page_number = 1

        where = "guild_id = ? AND channel_id = ?"
        params = [ctx.guild.id, ctx.channel.id]
        if pinned_only:
            where += " AND pinned = 1"
        total = self.db.execute(
            f"SELECT COUNT(*) FROM quotes WHERE {where}", params
        ).fetchone()[0]
        if not total:
            await ctx.send("No quotes found on that page.")
            return
        total_pages = max(1, (total + QUOTES_PER_PAGE - 1) // QUOTES_PER_PAGE)
        if page_number > total_pages:
            await ctx.send(
                f"No quotes found on that page. (Page {page_number} of {total_pages})"
            )
            return

        def render_list(index):
            current = index + 1
            quotes = self.db.execute(
                f"""SELECT id, author, quote_text, pinned FROM quotes
                    WHERE {where} ORDER BY id LIMIT ? OFFSET ?""",
                (*params, QUOTES_PER_PAGE, (current - 1) * QUOTES_PER_PAGE),
            ).fetchall()
            if not quotes:
                return "No quotes found on that page."
            text = "\n".join(
                _format_quote(quote_id, author, quote_text, pinned=bool(pinned))
                for quote_id, author, quote_text, pinned in quotes
            )
            header = f"**Quotes (Page {current}/{total_pages})** - {total} total"
            if pinned_only:
                header += " [pinned only]"
            return f"{header}\n{text}"

        view = PaginatedView(
            ctx,
            render_page=render_list,
            total_pages=total_pages,
            initial_page=page_number - 1,
            timeout=120,
        )
        await view.send(ctx)

    def _delete_quote(self, ctx, quote_id):
        with self.db:
            result = self.db.execute(
                "DELETE FROM quotes WHERE guild_id = ? AND channel_id = ? AND id = ?",
                (ctx.guild.id, ctx.channel.id, quote_id),
            )
        return result.rowcount > 0

    @commands.hybrid_command(
        name="deletequote",
        aliases=["dq"],
        description="Delete a quote from this channel by ID (asks for confirmation).",
    )
    @commands.has_permissions(manage_messages=True)
    async def deletequote(self, ctx, id: int):
        """Delete a quote from this channel by ID (asks for confirmation)."""
        if await self._disabled(ctx):
            return
        exists = self.db.execute(
            "SELECT 1 FROM quotes WHERE guild_id = ? AND channel_id = ? AND id = ?",
            (ctx.guild.id, ctx.channel.id, id),
        ).fetchone()
        if not exists:
            await ctx.send("Quote not found!")
            return
        view = DeleteQuoteConfirmView(self, ctx, id)
        await send_confirmation(
            ctx, f"Delete quote #{id}? This cannot be undone.", view
        )

    @commands.hybrid_command(
        name="pinquote",
        aliases=["pin"],
        description="Pin a quote from this channel by ID.",
    )
    @commands.has_permissions(manage_messages=True)
    async def pinquote(self, ctx, id: int):
        """Pin a quote from this channel by ID."""
        if await self._disabled(ctx):
            return
        with self.db:
            result = self.db.execute(
                "UPDATE quotes SET pinned = 1 WHERE guild_id = ? AND channel_id = ? AND id = ?",
                (ctx.guild.id, ctx.channel.id, id),
            )
        if result.rowcount:
            await ctx.send(f"Quote #{id} pinned! 📌")
        else:
            await ctx.send("Quote not found!")

    @commands.hybrid_command(
        name="unpinquote",
        aliases=["unpin"],
        description="Unpin a quote from this channel by ID.",
    )
    @commands.has_permissions(manage_messages=True)
    async def unpinquote(self, ctx, id: int):
        """Unpin a quote from this channel by ID."""
        if await self._disabled(ctx):
            return
        with self.db:
            result = self.db.execute(
                "UPDATE quotes SET pinned = 0 WHERE guild_id = ? AND channel_id = ? AND id = ?",
                (ctx.guild.id, ctx.channel.id, id),
            )
        if result.rowcount:
            await ctx.send(f"Quote #{id} unpinned!")
        else:
            await ctx.send("Quote not found!")

    @commands.hybrid_command(
        name="searchquote",
        aliases=["sq"],
        description="Search this channel's quotes for a keyword.",
    )
    async def searchquote(self, ctx, *, keyword):
        """Search this channel's quotes for a keyword."""
        if await self._disabled(ctx):
            return
        where = "guild_id = ? AND channel_id = ? AND quote_text LIKE ?"
        params = (ctx.guild.id, ctx.channel.id, f"%{keyword}%")
        total = self.db.execute(
            f"SELECT COUNT(*) FROM quotes WHERE {where}", params
        ).fetchone()[0]
        if not total:
            await ctx.send("No quotes matching that keyword.")
            return
        limited = min(total, MAX_SEARCH_RESULTS)
        total_pages = max(1, (limited + SEARCH_PER_PAGE - 1) // SEARCH_PER_PAGE)

        def render_search(index):
            page_no = index + 1
            offset = index * SEARCH_PER_PAGE
            limit = min(SEARCH_PER_PAGE, limited - offset)
            results = self.db.execute(
                f"""SELECT id, author, quote_text, pinned FROM quotes
                    WHERE {where} ORDER BY id LIMIT ? OFFSET ?""",
                (*params, limit, offset),
            ).fetchall()
            text = "\n".join(
                _format_quote(quote_id, author, quote_text, pinned=bool(pinned))
                for quote_id, author, quote_text, pinned in results
            )
            if total > limited:
                footer = f"Showing {limited} of {total} matching quotes."
            else:
                footer = f"{total} matching quote(s)."
            header = "**Search Results:**"
            if total_pages > 1:
                header = f"**Search Results (Page {page_no}/{total_pages}):**"
                footer = f"{footer} Page {page_no}/{total_pages}"
            return f"{header}\n{text}\n{footer}"

        view = PaginatedView(
            ctx,
            render_page=render_search,
            total_pages=total_pages,
            timeout=120,
        )
        await view.send(ctx)

    @quote.autocomplete("arg")
    async def quote_arg_autocomplete(self, interaction, current):
        choices = [("pinned — random pinned quote", "pinned")]
        for quote_id, quote_text in self._quote_id_rows(interaction):
            preview = " ".join(str(quote_text or "").split())[:60]
            choices.append((f"#{quote_id} — {preview}", str(quote_id)))
        await respond_autocomplete(interaction, filter_choices(choices, current))

    @deletequote.autocomplete("id")
    @pinquote.autocomplete("id")
    @unpinquote.autocomplete("id")
    async def quote_id_autocomplete(self, interaction, current):
        choices = [
            (
                f"#{quote_id} — {' '.join(str(text or '').split())[:60]}",
                quote_id,
            )
            for quote_id, text in self._quote_id_rows(interaction)
        ]
        await respond_autocomplete(
            interaction, filter_int_choices(choices, current)
        )

    @listquotes.autocomplete("page")
    async def listquotes_page_autocomplete(self, interaction, current):
        choices = [("pinned", "pinned"), ("pinned 1", "pinned 1")]
        guild_id, channel_id = self._quote_scope(interaction)
        if guild_id and channel_id:
            try:
                total = self.db.execute(
                    "SELECT COUNT(*) FROM quotes WHERE guild_id = ? AND channel_id = ?",
                    (guild_id, channel_id),
                ).fetchone()[0]
            except Exception:
                total = 0
            pages = max(1, (int(total or 0) + QUOTES_PER_PAGE - 1) // QUOTES_PER_PAGE)
            for page in range(1, min(pages, 23) + 1):
                choices.append((f"Page {page}", str(page)))
        await respond_autocomplete(interaction, filter_choices(choices, current))


async def setup(bot):
    await bot.add_cog(QuoteCog(bot))
    logger.info("REACTION Cog loaded successfully.")
