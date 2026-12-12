import logging

import discord
from discord.ext import commands

from bot.db import open_db
from bot.utilities import split_message

logger = logging.getLogger(__name__)
QUOTE_DB = "quotes.db"


class QuoteCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.quote_emoji = "🏆"
        self.db = open_db(QUOTE_DB)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS quotes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    author TEXT,
                    quote_text TEXT NOT NULL,
                    added_by TEXT,
                    added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    source TEXT,
                    pinned BOOLEAN DEFAULT 0,
                    guild_id INTEGER,
                    channel_id INTEGER
                )
            """)
            # Older rows have no trustworthy audience. Preserve them with NULL scope.
            columns = {row[1] for row in self.db.execute("PRAGMA table_info(quotes)")}
            for column in ("guild_id", "channel_id"):
                if column not in columns:
                    self.db.execute(f"ALTER TABLE quotes ADD COLUMN {column} INTEGER")
            self.db.execute(
                "CREATE INDEX IF NOT EXISTS quote_audience ON quotes(guild_id, channel_id, id)"
            )

    def cog_unload(self):
        self.db.close()

    def cog_check(self, ctx):
        if ctx.guild is None:
            raise commands.NoPrivateMessage()
        return True

    @commands.Cog.listener()
    async def on_reaction_add(self, reaction: discord.Reaction, user: discord.User):
        if user.bot or str(reaction.emoji) != self.quote_emoji:
            return
        message = reaction.message
        if message.guild is None:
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

    @commands.command(name="quote", aliases=["q"])
    async def quote(self, ctx, arg=None):
        """Show a random quote from this channel or find one by ID or keyword."""
        query = "SELECT id, author, quote_text, source FROM quotes WHERE guild_id = ? AND channel_id = ?"
        params = (ctx.guild.id, ctx.channel.id)
        if arg is None:
            query += " ORDER BY RANDOM()"
        elif arg.isdigit():
            query += " AND id = ?"
            params += (arg,)
        else:
            query += " AND quote_text LIKE ?"
            params += (f"%{arg}%",)

        result = self.db.execute(query + " LIMIT 1", params).fetchone()
        if not result:
            await ctx.send("Quote not found!")
            return
        quote_id, author, text, source = result
        formatted = f"**#{quote_id}** {author + ': ' if author else ''}{text}"
        if source:
            formatted += f" - {source}"
        for chunk in split_message(formatted):
            await ctx.send(chunk)

    @commands.command(name="addquote", aliases=["aq"])
    async def addquote(self, ctx, *, text):
        """Add a quote for this channel. Optionally prefix it with author|."""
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

    @commands.command(name="listquotes", aliases=["lq"])
    async def listquotes(self, ctx, page: int = 1):
        """List this channel's quotes, five per page."""
        quotes = self.db.execute(
            """SELECT id, author, quote_text FROM quotes
               WHERE guild_id = ? AND channel_id = ? ORDER BY id LIMIT 5 OFFSET ?""",
            (ctx.guild.id, ctx.channel.id, (page - 1) * 5),
        ).fetchall()
        if not quotes:
            await ctx.send("No quotes found on that page.")
            return
        text = "\n".join(f"**#{i}** {a + ': ' if a else ''}{q}" for i, a, q in quotes)
        for chunk in split_message(f"**Quotes (Page {page}):**\n{text}"):
            await ctx.send(chunk)

    @commands.command(name="deletequote", aliases=["dq"])
    @commands.has_permissions(manage_messages=True)
    async def deletequote(self, ctx, id: int):
        """Delete a quote from this channel by ID."""
        with self.db:
            result = self.db.execute(
                "DELETE FROM quotes WHERE guild_id = ? AND channel_id = ? AND id = ?",
                (ctx.guild.id, ctx.channel.id, id),
            )
        await ctx.send(f"Quote #{id} deleted! 🗑️" if result.rowcount else "Quote not found!")

    @commands.command(name="searchquote", aliases=["sq"])
    async def searchquote(self, ctx, *, keyword):
        """Search this channel's quotes for a keyword."""
        results = self.db.execute(
            """SELECT id, author, quote_text FROM quotes
               WHERE guild_id = ? AND channel_id = ? AND quote_text LIKE ? LIMIT 100""",
            (ctx.guild.id, ctx.channel.id, f"%{keyword}%"),
        ).fetchall()
        if not results:
            await ctx.send("No quotes matching that keyword.")
            return
        text = "\n".join(f"**#{i}** {a + ': ' if a else ''}{q}" for i, a, q in results)
        await ctx.send(f"**Search Results:**\n{text}"[:2000])


async def setup(bot):
    await bot.add_cog(QuoteCog(bot))
    logger.info("REACTION Cog loaded successfully.")
