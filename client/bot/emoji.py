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
from bot.guild_scope import GuildCog, in_configured_guild

logger = logging.getLogger(__name__)
_writer = EventWriter("emoji")

CUSTOM_EMOJI_REGEX = re.compile(r"<a?:\w+:\d+>")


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
        with closing(open_db(EMOJI_DB)) as conn, conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS emoji_usage (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    emoji TEXT NOT NULL,
                    usage_count INTEGER DEFAULT 1,
                    last_used TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(user_id, emoji)
                )
            """)

            conn.execute("""
                CREATE TABLE IF NOT EXISTS emoji_daily (
                    emoji TEXT NOT NULL, day TEXT NOT NULL, usage_count INTEGER NOT NULL,
                    PRIMARY KEY(emoji, day)
                )
            """)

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
    async def emojistats(self, ctx, user: discord.User = None):
        """Show emoji usage stats for a user (or yourself)."""
        user = user or ctx.author
        with open_db(EMOJI_DB) as conn:
            c = conn.cursor()
            c.execute(
                """
                SELECT emoji, usage_count FROM emoji_usage
                WHERE user_id = ?
                ORDER BY usage_count DESC
                LIMIT 10
            """,
                (user.id,),
            )
            results = c.fetchall()

        if not results:
            await ctx.send(f"{user.display_name} hasn't used any emojis yet!")
            return

        stats = "\n".join([f"{emoji} — {count} times" for emoji, count in results])
        await ctx.send(f"**Top emojis for {user.display_name}:**\n{stats}")

    @commands.command(name="emojileaderboard", aliases=["el"])
    async def emoji_leaderboard(self, ctx, top_n: int = 10):
        # Bound the work: top_n is user-provided and drives the SQL LIMIT
        # plus per-row user lookups.
        top_n = max(1, min(top_n, 25))
        with closing(open_db(EMOJI_DB)) as conn:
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

        # Fetch usernames: prefer the guild member cache and only hit the
        # API on a miss; deleted users raise NotFound and must not crash.
        leaderboard_entries = []
        for (user_id, total_user_usage), top_emojis in user_emoji_stats.items():
            member = ctx.guild.get_member(user_id) if ctx.guild else None
            if member is not None:
                username = member.display_name
            else:
                try:
                    user = await ctx.bot.fetch_user(user_id)
                    username = user.display_name
                except (discord.NotFound, discord.HTTPException):
                    username = "Unknown user"

            emojis_display = " ".join(f"{emj}({cnt})" for emj, cnt in top_emojis)

            leaderboard_entries.append((username, total_user_usage, emojis_display))

        # Build fancy text
        medal_emojis = ["🥇", "🥈", "🥉"]
        response_lines = []
        total_all_usage = sum(entry[1] for entry in leaderboard_entries)

        for idx, (username, total_usage, emojis_display) in enumerate(
            leaderboard_entries
        ):
            medal = medal_emojis[idx] if idx < 3 else f"`#{idx+1}`"

            # Bar graph
            percentage = (total_usage / total_all_usage) * 100 if total_all_usage else 0
            bars = "█" * int(percentage // 5)

            line = f"{medal} **{username}** - {total_usage} uses | {bars} {percentage:.1f}%\nTop: {emojis_display}"
            response_lines.append(line)

        for start in range(0, len(response_lines), 10):
            embed = discord.Embed(
                title="🏆 Emoji Leaderboard",
                description="\n\n".join(response_lines[start:start + 10]),
                color=discord.Color.gold(),
            )
            embed.set_footer(text="Tracking all emoji usage across chat and reactions!")
            await ctx.send(embed=embed)


async def setup(bot):
    await bot.add_cog(EmojiUsageCog(bot))
    logger.info("EMOJI Cog loaded successfully.")


def extract_emojis(text):
    found = [item["emoji"] for item in emoji.emoji_list(text)]
    found.extend(CUSTOM_EMOJI_REGEX.findall(text))
    return found
