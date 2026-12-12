import io
import asyncio
from contextlib import closing
from datetime import datetime, timedelta, timezone
import logging
from threading import Lock

import discord
from discord.ext import commands, tasks

from matplotlib import rc_context
from matplotlib.figure import Figure

import pandas as pd

from bot.constants import METRICS_DB, EMOJI_DB
from bot.db import EventWriter, open_db
from bot.guild_scope import GuildCog, in_configured_guild

logger = logging.getLogger(__name__)
_writer = EventWriter("metrics")
_PLOT_LOCK = Lock()


def _archive_usage(cutoff: str) -> None:
    """Merge expired events and remove exactly that slice in one transaction."""
    with closing(open_db(METRICS_DB)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        increments = conn.execute(
            """
            SELECT strftime('%Y-%W', timestamp) AS week, type, name, guild_id, COUNT(*)
            FROM bot_usage WHERE timestamp <= ?
            GROUP BY week, type, name, guild_id
            """,
            (cutoff,),
        ).fetchall()
        for week, typ, name, guild_id, count in increments:
            # Message rows have a NULL name. Add to just one row even if a
            # legacy database has multiple rows contributing to this total.
            updated = conn.execute(
                """
                UPDATE weekly_metrics SET count = count + ?
                WHERE id = (
                    SELECT id FROM weekly_metrics
                    WHERE week IS ? AND type IS ? AND name IS ? AND guild_id IS ? LIMIT 1
                )
                """,
                (count, week, typ, name, guild_id),
            )
            if not updated.rowcount:
                conn.execute(
                    "INSERT INTO weekly_metrics (week, type, name, guild_id, count) VALUES (?, ?, ?, ?, ?)",
                    (week, typ, name, guild_id, count),
                )
        conn.execute("DELETE FROM bot_usage WHERE timestamp <= ?", (cutoff,))


class Metrics(GuildCog):
    def __init__(self, bot):
        self.bot = bot
        self.ensure_tables()
        self.aggregate_metrics.start()
        self.user_cache = {}
        self.channel_cache = {}

    def ensure_tables(self):
        with closing(open_db(METRICS_DB)) as conn, conn:
            c = conn.cursor()
            c.execute("""
                CREATE TABLE IF NOT EXISTS bot_usage (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    type TEXT,
                    name TEXT,
                    user_id INTEGER,
                    channel_id INTEGER,
                    guild_id INTEGER,
                    timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            c.execute("""
                CREATE TABLE IF NOT EXISTS weekly_metrics (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    week TEXT,
                    guild_id INTEGER,
                    type TEXT,
                    name TEXT,
                    count INTEGER,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            if "guild_id" not in {row[1] for row in c.execute("PRAGMA table_info(weekly_metrics)")}:
                c.execute("ALTER TABLE weekly_metrics ADD COLUMN guild_id INTEGER")
            c.execute("""
                CREATE INDEX IF NOT EXISTS weekly_metrics_lookup
                ON weekly_metrics (week, type, name)
            """)

    @staticmethod
    def _record(kind, name, user, channel, guild):
        with closing(open_db(METRICS_DB)) as conn, conn:
            conn.execute(
                "INSERT INTO bot_usage (type, name, user_id, channel_id, guild_id) VALUES (?, ?, ?, ?, ?)",
                (kind, name, user, channel, guild),
            )

    @commands.Cog.listener()
    async def on_message(self, message):
        if not message.author.bot and in_configured_guild(message.guild):
            await _writer.run(self._record, "message", None, message.author.id, message.channel.id, message.guild.id)

    @commands.Cog.listener()
    async def on_command(self, ctx):
        if in_configured_guild(ctx.guild):
            await _writer.run(self._record, "command", ctx.command.name, ctx.author.id, ctx.channel.id, ctx.guild.id)

    @commands.Cog.listener()
    async def on_reaction_add(self, reaction, user):
        message = reaction.message
        if not user.bot and in_configured_guild(message.guild):
            await _writer.run(self._record, "reaction", str(reaction.emoji), user.id, message.channel.id, message.guild.id)

    @tasks.loop(hours=24)
    async def aggregate_metrics(self):
        one_week_ago = datetime.now(timezone.utc) - timedelta(days=7)
        # Compare like-for-like: the column stores SQLite CURRENT_TIMESTAMP
        # ("YYYY-MM-DD HH:MM:SS"); isoformat() only worked by accident of
        # ' ' < 'T' in lexical comparison.
        cutoff = one_week_ago.strftime("%Y-%m-%d %H:%M:%S")
        await _writer.run(_archive_usage, cutoff)

    @aggregate_metrics.before_loop
    async def before_aggregate_metrics(self):
        await self.bot.wait_until_ready()

    async def create_plot_and_send(self, ctx, df, title, xlabel, ylabel, kind=None):
        """Render the plot off the event loop: matplotlib + pandas block for
        hundreds of ms, and this loop drives both bots + the voice pipeline."""
        return await asyncio.to_thread(
            self._render_plot, df, title, xlabel, ylabel, kind
        )

    def _render_plot(self, df, title, xlabel, ylabel, kind=None):
        # Matplotlib has process-wide settings. Keep each render isolated
        # and use an unregistered figure so pyplot never retains it.
        buf = io.BytesIO()
        with _PLOT_LOCK, rc_context({"font.family": ["Symbola", "DejaVu Sans"]}):
            fig = Figure(figsize=(10, 6))
            ax = fig.subplots()
            df.plot(ax=ax, kind=kind or "line")
            ax.set(title=title, xlabel=xlabel, ylabel=ylabel)
            fig.tight_layout()
            fig.savefig(buf, format="png")
        buf.seek(0)
        return discord.File(buf, filename="plot.png")

    @commands.command(name="emoji_usage")
    async def emoji_usage(self, ctx):
        """Show overall emoji usage metrics."""
        with closing(open_db(EMOJI_DB)) as conn:
            df = pd.read_sql_query(
                """
                SELECT emoji, SUM(usage_count) as total_usage
                FROM emoji_usage
                GROUP BY emoji
                ORDER BY total_usage DESC
                LIMIT 10
                """,
                conn,
            )
        if df.empty:
            await ctx.send("No activity recorded for this report yet.")
            return
        df.set_index("emoji", inplace=True)
        file = await self.create_plot_and_send(ctx, df, "Top Emojis", "Emoji", "Usage Count")
        await ctx.send(file=file)

    @commands.command(name="emoji_trends")
    async def emoji_trends(self, ctx, emoji_char: str):
        """Show usage trends for a specific emoji. format: <emoji>:str"""
        with closing(open_db(EMOJI_DB)) as conn:
            df = pd.read_sql_query(
                """
                SELECT day, usage_count as count
                FROM emoji_daily
                WHERE emoji = ?
                ORDER BY day ASC
                """,
                conn,
                params=(emoji_char,),
            )
        if df.empty:
            await ctx.send("No daily usage recorded for that emoji yet.")
            return
        df.set_index("day", inplace=True)
        file = await self.create_plot_and_send(
            ctx, df, f"Usage Trend: {emoji_char}", "Date", "Usage Count"
        )
        await ctx.send(file=file)

    @commands.command(name="activity_over_time")
    async def activity_over_time(self, ctx):
        """Shows the activity over time"""
        with closing(open_db(METRICS_DB)) as conn:
            df = pd.read_sql_query(
                """
                SELECT date(timestamp) as day, type, COUNT(*) as count
                FROM bot_usage WHERE guild_id = ?
                GROUP BY day, type
                ORDER BY day ASC
            """,
                conn,
                params=(ctx.guild.id,),
            )
        if df.empty:
            await ctx.send("No activity recorded for this report yet.")
            return
        pivot = df.pivot(index="day", columns="type", values="count").fillna(0)
        file = await self.create_plot_and_send(
            ctx, pivot, "Bot Activity Over Time", "Date", "Count"
        )
        await ctx.send(file=file)

    @commands.command(name="top_users")
    async def top_users(self, ctx):
        """Show the top users"""
        with closing(open_db(METRICS_DB)) as conn:
            df = pd.read_sql_query(
                """
                SELECT user_id, type, COUNT(*) as count
                FROM bot_usage WHERE guild_id = ?
                GROUP BY user_id, type
            """,
                conn,
                params=(ctx.guild.id,),
            )
        if df.empty:
            await ctx.send("No activity recorded for this report yet.")
            return

        top = df.groupby("user_id")["count"].sum().sort_values(ascending=False).head(10)

        # Resolve user_ids to display names: cache-first, member cache before
        # the API, and a deleted user must not crash the command. Rendering
        # goes through create_plot_and_send like every sibling command.
        display_names = []
        for user_id in top.index:
            if user_id in self.user_cache:
                display_names.append(self.user_cache[user_id])
                continue
            member = ctx.guild.get_member(user_id) if ctx.guild else None
            if member is not None:
                name = member.display_name
            else:
                try:
                    user = await self.bot.fetch_user(user_id)
                    name = user.display_name if hasattr(user, "display_name") else user.name
                except (discord.NotFound, discord.HTTPException):
                    name = f"Unknown ({user_id})"
            display_names.append(name)

        if len(self.user_cache) > 500:
            self.user_cache.clear()
        self.user_cache.update(zip(top.index, display_names))
        top.index = display_names  # Replace user_id with display names

        file = await self.create_plot_and_send(
            ctx, top, "Top Users by Total Activity", "User", "Count", kind="bar"
        )
        await ctx.send(file=file)

    @commands.command(name="channel_breakdown")
    async def channel_breakdown(self, ctx):
        """Show the channel breakdown graph"""
        with closing(open_db(METRICS_DB)) as conn:
            df = pd.read_sql_query(
                """
                SELECT channel_id, type, COUNT(*) as count
                FROM bot_usage WHERE guild_id = ?
                GROUP BY channel_id, type
            """,
                conn,
                params=(ctx.guild.id,),
            )
        if df.empty:
            await ctx.send("No activity recorded for this report yet.")
            return

        # Get top 10 by total activity
        totals = (
            df.groupby("channel_id")["count"]
            .sum()
            .sort_values(ascending=False)
            .head(10)
        )
        top_ids = totals.index.tolist()
        df = df[df["channel_id"].isin(top_ids)]

        # Pivot for plotting
        pivot = df.pivot(index="channel_id", columns="type", values="count").fillna(0)

        # Replace IDs with names using cache
        display_names = []
        for cid in pivot.index:
            if cid in self.channel_cache:
                name = self.channel_cache[cid]
            else:
                channel = self.bot.get_channel(cid)
                if channel is None:
                    try:
                        channel = await self.bot.fetch_channel(cid)
                    except (discord.NotFound, discord.HTTPException):
                        channel = None
                name = channel.name if channel else f"Unknown ({cid})"
                if len(self.channel_cache) > 500:
                    self.channel_cache.clear()
                self.channel_cache[cid] = name
            display_names.append(name)

        pivot.index = display_names

        file = await self.create_plot_and_send(
            ctx, pivot, "Top Channels by Type", "Channel", "Count"
        )
        await ctx.send(file=file)

    @commands.command(name="command_usage")
    async def command_usage(self, ctx):
        """Shows the aggregate command usage"""
        with closing(open_db(METRICS_DB)) as conn:
            df = pd.read_sql_query(
                """
                SELECT name, COUNT(*) as count FROM bot_usage
                WHERE guild_id = ? AND type = 'command'
                GROUP BY name ORDER BY count DESC LIMIT 10
            """,
                conn,
                params=(ctx.guild.id,),
            )
        if df.empty:
            await ctx.send("No activity recorded for this report yet.")
            return
        df.set_index("name", inplace=True)
        file = await self.create_plot_and_send(ctx, df, "Top Commands", "Command", "Count")
        await ctx.send(file=file)

    @commands.command(name="weekly_summary")
    async def weekly_summary(self, ctx):
        """Show the weekly summary"""
        with closing(open_db(METRICS_DB)) as conn:
            df = pd.read_sql_query(
                """
                SELECT week, type, SUM(count) as total FROM weekly_metrics WHERE guild_id = ?
                GROUP BY week, type ORDER BY week ASC
            """,
                conn,
                params=(ctx.guild.id,),
            )
        if df.empty:
            await ctx.send("No activity recorded for this report yet.")
            return
        pivot = df.pivot(index="week", columns="type", values="total").fillna(0)
        file = await self.create_plot_and_send(
            ctx, pivot, "Weekly Bot Summary", "Week", "Total"
        )
        await ctx.send(file=file)

    @commands.command(name="command_trends")
    async def command_trends(self, ctx, command_name):
        """Show the command trends of a particular command, format: <command_name>:str"""
        with closing(open_db(METRICS_DB)) as conn:
            df = pd.read_sql_query(
                """
                SELECT date(timestamp) as day, COUNT(*) as count FROM bot_usage
                WHERE guild_id = ? AND type = 'command' AND name = ?
                GROUP BY day ORDER BY day ASC
            """,
                conn,
                params=(ctx.guild.id, command_name),
            )
        if df.empty:
            await ctx.send("No activity recorded for this report yet.")
            return
        df.set_index("day", inplace=True)
        file = await self.create_plot_and_send(
            ctx, df, f"Usage Trend: {command_name}", "Date", "Count"
        )
        await ctx.send(file=file)


async def setup(bot):
    await bot.add_cog(Metrics(bot))
    logger.info("Metrics cog loaded.")
