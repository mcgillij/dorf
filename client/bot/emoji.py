from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
import re
import logging

import emoji
import discord
from discord.ext import commands

from bot.constants import (
    EMOJI_DB,
)
from bot.db import EventWriter, open_db
from bot.migrations import EMOJI_MIGRATIONS, migrate_database
from bot.guild_scope import GuildCog, in_configured_guild
from bot.ui import PaginatedView

logger = logging.getLogger(__name__)
_writer = EventWriter("emoji")

CUSTOM_EMOJI_REGEX = re.compile(r"<a?:\w+:\d+>")
EMOJI_PAGE_SIZE = 10
MAX_EMOJI_LEADERS = 25


def record_usage(user_id, emojis):
    day = datetime.now(timezone.utc).date().isoformat()
    counts = Counter(emojis)
    with closing(open_db(EMOJI_DB)) as db, db:
        db.executemany("""
            INSERT INTO emoji_usage (user_id, emoji, usage_count) VALUES (?, ?, ?)
            ON CONFLICT(user_id, emoji) DO UPDATE SET
                usage_count = usage_count + excluded.usage_count, last_used = CURRENT_TIMESTAMP
        """, [(user_id, key, count) for key, count in counts.items()])
        db.executemany("""
            INSERT INTO emoji_daily (emoji, day, usage_count) VALUES (?, ?, ?)
            ON CONFLICT(emoji, day) DO UPDATE SET usage_count = usage_count + excluded.usage_count
        """, [(key, day, count) for key, count in counts.items()])


class EmojiUsageCog(GuildCog):
    def __init__(self, bot):
        self.bot = bot
        migrate_database(EMOJI_DB, EMOJI_MIGRATIONS, "emojis.db")

    @commands.Cog.listener()
    async def on_message(self, message):
        if message.author.bot or not in_configured_guild(message.guild):
            return

        emojis = extract_emojis(message.content)
        if emojis:
            await _writer.run(record_usage, message.author.id, emojis)

    @commands.Cog.listener()
    async def on_reaction_add(self, reaction, user):
        if user.bot or not in_configured_guild(reaction.message.guild):
            return
        await _writer.run(record_usage, user.id, [str(reaction.emoji)])

    @commands.command(name="emojistats", aliases=["es"])
    async def emojistats(self, ctx, user: discord.User = None, page: int = 1):
        """Show a paginated emoji usage breakdown for a user (or yourself)."""
        user = user or ctx.author
        with open_db(EMOJI_DB) as conn:
            results = conn.execute(
                """
                SELECT emoji, usage_count FROM emoji_usage
                WHERE user_id = ?
                ORDER BY usage_count DESC, emoji ASC
                """,
                (user.id,),
            ).fetchall()

        if not results:
            await ctx.send(f"{user.display_name} hasn't used any emojis yet!")
            return

        total_usage = sum(count for _, count in results)
        total_pages = max(
            1, (len(results) + EMOJI_PAGE_SIZE - 1) // EMOJI_PAGE_SIZE
        )
        page = max(1, min(int(page), total_pages))

        def render(index):
            current = index + 1
            entries = results[
                index * EMOJI_PAGE_SIZE : (index + 1) * EMOJI_PAGE_SIZE
            ]
            lines = []
            for emoji_used, count in entries:
                percentage = (
                    (count / total_usage * 100) if total_usage else 0.0
                )
                lines.append(
                    f"{emoji_used} — {count} times "
                    f"({percentage:.1f}% of your usage)"
                )
            header = (
                f"**Top emojis for {user.display_name}:** "
                f"(Page {current}/{total_pages}) - {total_usage} total uses"
            )
            return header + "\n" + "\n".join(lines)

        view = PaginatedView(
            ctx,
            render_page=render,
            total_pages=total_pages,
            initial_page=page - 1,
            timeout=120,
        )
        await view.send(ctx)

    @commands.command(name="emojileaderboard", aliases=["el"])
    async def emoji_leaderboard(self, ctx, top_n: int = 25):
        # Bound the work: top_n is user-provided and drives the SQL LIMIT
        # plus per-row user lookups.
        top_n = max(1, min(top_n, MAX_EMOJI_LEADERS))
        with closing(open_db(EMOJI_DB)) as conn:
            server_total = conn.execute(
                "SELECT COALESCE(SUM(usage_count), 0) FROM emoji_usage"
            ).fetchone()[0]
            rows = conn.execute(
                """
                WITH leaders AS (
                    SELECT user_id, SUM(usage_count) AS total
                    FROM emoji_usage GROUP BY user_id
                    ORDER BY total DESC, user_id LIMIT ?
                ), ranked AS (
                    SELECT u.user_id, l.total, u.emoji, u.usage_count,
                           ROW_NUMBER() OVER (
                               PARTITION BY u.user_id ORDER BY u.usage_count DESC, u.emoji
                           ) AS position
                    FROM leaders l JOIN emoji_usage u ON u.user_id = l.user_id
                )
                SELECT user_id, total, emoji, usage_count FROM ranked
                WHERE position <= 3 ORDER BY total DESC, user_id, position
                """,
                (top_n,),
            ).fetchall()

        if not rows:
            await ctx.send("No emoji data yet! 😢")
            return

        # Build user stats
        user_emoji_stats = defaultdict(list)
        for user_id, total, emoji_used, count in rows:
            user_emoji_stats[user_id, total].append((emoji_used, count))

        # Resolve only the bounded top_n users before paginating the display.
        leaderboard_entries = []
        for (user_id, total_user_usage), top_emojis in user_emoji_stats.items():
            member = ctx.guild.get_member(user_id) if ctx.guild else None
            if member is not None:
                username = member.display_name
            else:
                username = "Unknown user"
                fetch_user = getattr(getattr(ctx, "bot", None), "fetch_user", None)
                if callable(fetch_user):
                    try:
                        user = await fetch_user(user_id)
                        username = user.display_name
                    except (discord.NotFound, discord.HTTPException):
                        username = "Unknown user"

            emojis_display = " ".join(f"{emj}({cnt})" for emj, cnt in top_emojis)
            leaderboard_entries.append(
                (username, total_user_usage, emojis_display)
            )

        total_pages = max(
            1,
            (len(leaderboard_entries) + EMOJI_PAGE_SIZE - 1) // EMOJI_PAGE_SIZE,
        )
        medal_emojis = ["🥇", "🥈", "🥉"]

        def render(index):
            current = index + 1
            start = index * EMOJI_PAGE_SIZE
            entries = leaderboard_entries[start : start + EMOJI_PAGE_SIZE]
            lines = []
            for local_idx, (username, total_usage, emojis_display) in enumerate(
                entries
            ):
                rank = start + local_idx + 1
                medal = medal_emojis[rank - 1] if rank <= 3 else f"`#{rank}`"
                percentage = (
                    (total_usage / server_total * 100) if server_total else 0.0
                )
                bars = "█" * int(percentage // 5)
                lines.append(
                    f"{medal} **{username}** - {total_usage} uses | "
                    f"{bars} {percentage:.1f}%\nTop: {emojis_display}"
                )
            embed = discord.Embed(
                title="🏆 Emoji Leaderboard",
                description="\n\n".join(lines),
                color=discord.Color.gold(),
            )
            embed.set_footer(
                text=(
                    "Tracking all emoji usage across chat and reactions! "
                    f"• Page {current}/{total_pages}"
                )
            )
            return embed

        view = PaginatedView(
            ctx,
            render_page=render,
            total_pages=total_pages,
            timeout=120,
        )
        await view.send(ctx)


async def setup(bot):
    await bot.add_cog(EmojiUsageCog(bot))
    logger.info("EMOJI Cog loaded successfully.")


def extract_emojis(text):
    found = [item["emoji"] for item in emoji.emoji_list(text)]
    found.extend(CUSTOM_EMOJI_REGEX.findall(text))
    return found
