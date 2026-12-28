from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import re
import logging

import emoji
import discord
from discord import app_commands
from discord.ext import commands

from bot import server_config
from bot.constants import (
    EMOJI_DB,
)
from bot.db import EventWriter, open_db
from bot.migrations import EMOJI_MIGRATIONS, migrate_database
from bot.guild_scope import GuildCog, in_configured_guild
from bot.slash import (
    EMOJI_DAY_CHOICES,
    EMOJI_TOP_CHOICES,
    filter_choices,
    maybe_defer,
    respond_autocomplete,
)
from bot.ui import PaginatedView

logger = logging.getLogger(__name__)
_writer = EventWriter("emoji")


def _hidden_user_ids(ctx):
    guild_id = getattr(getattr(ctx, "guild", None), "id", None)
    if guild_id is None:
        return frozenset()
    return server_config.hidden_user_ids(guild_id)

CUSTOM_EMOJI_REGEX = re.compile(r"<a?:\w+:\d+>")
EMOJI_PAGE_SIZE = 10
MAX_EMOJI_LEADERS = 25
MAX_EMOJI_RANGE_DAYS = 365
DEFAULT_EMOJI_DAYS = 7
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MENTION = re.compile(r"@(?:everyone|here)|<@[!&]?\d+>|<#\d+>")


def _defang_mention(match):
    token = match.group(0)
    if token.startswith("<@"):
        return "<@\u200b" + token[2:]
    if token.startswith("<#"):
        return "<#\u200b" + token[2:]
    return "@\u200b" + token[1:]


def _safe_text(value, limit=80):
    """Escape mentions, collapse whitespace, and bound text for display."""
    text = discord.utils.escape_mentions(str(value if value is not None else ""))
    text = _MENTION.sub(_defang_mention, text)
    text = " ".join(text.split())
    if len(text) > limit:
        text = text[: max(1, limit - 1)] + "…"
    return text


def _clamp_page(page, total_pages):
    try:
        page = int(page)
    except (TypeError, ValueError):
        page = 1
    return max(1, min(page, total_pages))


def _parse_iso_date(value):
    if not isinstance(value, str) or not _ISO_DATE.match(value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _lifetime_total(conn, user_id):
    row = conn.execute(
        "SELECT COALESCE(SUM(usage_count), 0) FROM emoji_usage WHERE user_id = ?",
        (user_id,),
    ).fetchone()
    return int(row[0] or 0)


def _no_daily_message(conn, user_id, display_name, start_day, end_day):
    """Explain missing per-user daily rows without inventing legacy history."""
    has_any = conn.execute(
        "SELECT 1 FROM emoji_daily_user WHERE user_id = ? LIMIT 1",
        (user_id,),
    ).fetchone()
    if has_any:
        return (
            f"No emoji usage for {display_name} between "
            f"{start_day} and {end_day}."
        )
    lifetime = _lifetime_total(conn, user_id)
    return (
        f"No per-user daily emoji history for {display_name} yet. "
        "Daily stats start with new emoji events; "
        f"lifetime total is {lifetime} uses — try `emojistats`."
    )


def record_usage(user_id, emojis):
    day = datetime.now(timezone.utc).date().isoformat()
    counts = Counter(emojis)
    if not counts:
        return
    # All three tables are updated in the same transaction so a failure cannot
    # leave the server-wide and per-user daily counters out of sync.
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
        db.executemany("""
            INSERT INTO emoji_daily_user (user_id, emoji, day, usage_count) VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id, emoji, day) DO UPDATE SET
                usage_count = usage_count + excluded.usage_count
        """, [(user_id, key, day, count) for key, count in counts.items()])


class EmojiUsageCog(GuildCog):
    def __init__(self, bot):
        self.bot = bot
        migrate_database(EMOJI_DB, EMOJI_MIGRATIONS, "emojis.db")

    @commands.Cog.listener()
    async def on_message(self, message):
        if message.author.bot or not in_configured_guild(message.guild):
            return
        guild_id = message.guild.id
        if not server_config.is_feature_enabled(guild_id, "emoji"):
            return
        channel = getattr(message, "channel", None)
        if server_config.is_feature_ignored(guild_id, channel, "emoji"):
            return
        if server_config.is_user_opted_out(message.author.id, guild_id, "emoji"):
            return

        emojis = extract_emojis(message.content)
        if emojis:
            await _writer.run(record_usage, message.author.id, emojis)

    @commands.Cog.listener()
    async def on_reaction_add(self, reaction, user):
        if user.bot or not in_configured_guild(reaction.message.guild):
            return
        guild_id = reaction.message.guild.id
        if not server_config.is_feature_enabled(guild_id, "emoji"):
            return
        channel = getattr(reaction.message, "channel", None)
        if server_config.is_feature_ignored(guild_id, channel, "emoji"):
            return
        if server_config.is_user_opted_out(user.id, guild_id, "emoji"):
            return
        await _writer.run(record_usage, user.id, [str(reaction.emoji)])

    @commands.hybrid_command(
        name="emojistats",
        aliases=["es"],
        description="Show a paginated lifetime emoji breakdown for a user (or yourself).",
    )
    @app_commands.describe(user="optional user", page="page number")
    async def emojistats(self, ctx, user: discord.User = None, page: int = 1):
        """Show a paginated lifetime emoji breakdown for a user (or yourself)."""
        user = user or ctx.author
        display_name = _safe_text(getattr(user, "display_name", "Unknown user"))
        with closing(open_db(EMOJI_DB)) as conn:
            results = conn.execute(
                """
                SELECT emoji, usage_count FROM emoji_usage
                WHERE user_id = ?
                ORDER BY usage_count DESC, emoji ASC
                """,
                (user.id,),
            ).fetchall()

        if not results:
            await ctx.send(f"{display_name} hasn't used any emojis yet!")
            return

        total_usage = sum(count for _, count in results)
        total_pages = max(
            1, (len(results) + EMOJI_PAGE_SIZE - 1) // EMOJI_PAGE_SIZE
        )
        page = _clamp_page(page, total_pages)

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
                    f"{_safe_text(emoji_used, 64)} — {count} times "
                    f"({percentage:.1f}% of your usage)"
                )
            header = (
                f"**Top emojis for {display_name}:** "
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

    @commands.hybrid_command(
        name="emojitop",
        aliases=["et"],
        description="Show the most-used emojis server-wide with pagination.",
    )
    async def emojitop(self, ctx, page: int = 1):
        """Show the most-used emojis server-wide with pagination."""
        with closing(open_db(EMOJI_DB)) as conn:
            results = conn.execute(
                """
                SELECT emoji, SUM(usage_count) AS total
                FROM emoji_usage
                GROUP BY emoji
                ORDER BY total DESC, emoji ASC
                """
            ).fetchall()
            server_total = conn.execute(
                "SELECT COALESCE(SUM(usage_count), 0) FROM emoji_usage"
            ).fetchone()[0]

        if not results:
            await ctx.send("No emoji data yet! 😢")
            return

        total_pages = max(
            1, (len(results) + EMOJI_PAGE_SIZE - 1) // EMOJI_PAGE_SIZE
        )
        page = _clamp_page(page, total_pages)

        def render(index):
            current = index + 1
            start = index * EMOJI_PAGE_SIZE
            entries = results[start : start + EMOJI_PAGE_SIZE]
            lines = []
            for offset, (emoji_used, count) in enumerate(entries):
                rank = start + offset + 1
                percentage = (
                    (count / server_total * 100) if server_total else 0.0
                )
                lines.append(
                    f"{rank}. {_safe_text(emoji_used, 64)} — {count} times "
                    f"({percentage:.1f}% of server total)"
                )
            header = (
                f"**Server-wide top emojis** (Page {current}/{total_pages}) - "
                f"{server_total} total uses across all users"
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

    @commands.hybrid_command(
        name="emojidaily",
        aliases=["ed"],
        description="Show per-user daily emoji totals for the last N UTC days.",
    )
    @app_commands.describe(user="optional user", days="number of days (1-365)", page="page number")
    async def emojidaily(
        self,
        ctx,
        user: discord.User = None,
        days: int = DEFAULT_EMOJI_DAYS,
        page: int = 1,
    ):
        """Show per-user daily emoji totals for the last N UTC days."""
        user = user or ctx.author
        display_name = _safe_text(getattr(user, "display_name", "Unknown user"))
        try:
            days = int(days)
        except (TypeError, ValueError):
            days = DEFAULT_EMOJI_DAYS
        if days < 1 or days > MAX_EMOJI_RANGE_DAYS:
            await ctx.send(
                f"Days must be between 1 and {MAX_EMOJI_RANGE_DAYS}."
            )
            return

        today = datetime.now(timezone.utc).date()
        start_day = today - timedelta(days=days - 1)
        start_text = start_day.isoformat()
        end_text = today.isoformat()

        with closing(open_db(EMOJI_DB)) as conn:
            results = conn.execute(
                """
                SELECT day, emoji, usage_count FROM emoji_daily_user
                WHERE user_id = ? AND day >= ? AND day <= ?
                ORDER BY day DESC, usage_count DESC, emoji ASC
                """,
                (user.id, start_text, end_text),
            ).fetchall()
            period_total = conn.execute(
                """
                SELECT COALESCE(SUM(usage_count), 0) FROM emoji_daily_user
                WHERE user_id = ? AND day >= ? AND day <= ?
                """,
                (user.id, start_text, end_text),
            ).fetchone()[0]
            if not results:
                await ctx.send(
                    _no_daily_message(
                        conn, user.id, display_name, start_text, end_text
                    )
                )
                return

        total_pages = max(
            1, (len(results) + EMOJI_PAGE_SIZE - 1) // EMOJI_PAGE_SIZE
        )
        page = _clamp_page(page, total_pages)

        def render(index):
            current = index + 1
            entries = results[
                index * EMOJI_PAGE_SIZE : (index + 1) * EMOJI_PAGE_SIZE
            ]
            lines = []
            for day, emoji_used, count in entries:
                percentage = (
                    (count / period_total * 100) if period_total else 0.0
                )
                lines.append(
                    f"{day} {_safe_text(emoji_used, 64)} — {count} times "
                    f"({percentage:.1f}% of period)"
                )
            header = (
                f"**Daily emojis for {display_name}** "
                f"({start_text} to {end_text}, last {days} days) "
                f"(Page {current}/{total_pages}) - "
                f"{period_total} total uses in period"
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

    @commands.hybrid_command(
        name="emojirange",
        aliases=["er"],
        description="Show per-user emoji totals for an inclusive ISO date range.",
    )
    @app_commands.describe(
        user="optional user",
        start="start date YYYY-MM-DD",
        end="end date YYYY-MM-DD",
        page="page number",
    )
    async def emojirange(
        self,
        ctx,
        user: discord.User = None,
        start: str = None,
        end: str = None,
        page: int = 1,
    ):
        """Show per-user emoji totals for an inclusive ISO date range."""
        user = user or ctx.author
        display_name = _safe_text(getattr(user, "display_name", "Unknown user"))
        if start is None or end is None:
            await ctx.send(
                "Usage: `emojirange [user] <start YYYY-MM-DD> "
                "<end YYYY-MM-DD> [page]`"
            )
            return

        start_date = _parse_iso_date(start)
        end_date = _parse_iso_date(end)
        if start_date is None or end_date is None:
            await ctx.send(
                "Dates must be valid ISO dates in YYYY-MM-DD format."
            )
            return
        if start_date > end_date:
            await ctx.send("Start date must be on or before the end date.")
            return
        if (end_date - start_date).days + 1 > MAX_EMOJI_RANGE_DAYS:
            await ctx.send(
                f"Date range must be {MAX_EMOJI_RANGE_DAYS} days or fewer."
            )
            return

        start_text = start_date.isoformat()
        end_text = end_date.isoformat()
        with closing(open_db(EMOJI_DB)) as conn:
            results = conn.execute(
                """
                SELECT emoji, SUM(usage_count) AS total
                FROM emoji_daily_user
                WHERE user_id = ? AND day >= ? AND day <= ?
                GROUP BY emoji
                ORDER BY total DESC, emoji ASC
                """,
                (user.id, start_text, end_text),
            ).fetchall()
            period_total = conn.execute(
                """
                SELECT COALESCE(SUM(usage_count), 0) FROM emoji_daily_user
                WHERE user_id = ? AND day >= ? AND day <= ?
                """,
                (user.id, start_text, end_text),
            ).fetchone()[0]
            if not results:
                await ctx.send(
                    _no_daily_message(
                        conn, user.id, display_name, start_text, end_text
                    )
                )
                return

        total_pages = max(
            1, (len(results) + EMOJI_PAGE_SIZE - 1) // EMOJI_PAGE_SIZE
        )
        page = _clamp_page(page, total_pages)

        def render(index):
            current = index + 1
            entries = results[
                index * EMOJI_PAGE_SIZE : (index + 1) * EMOJI_PAGE_SIZE
            ]
            lines = []
            for emoji_used, count in entries:
                percentage = (
                    (count / period_total * 100) if period_total else 0.0
                )
                lines.append(
                    f"{_safe_text(emoji_used, 64)} — {count} times "
                    f"({percentage:.1f}% of range)"
                )
            header = (
                f"**Emojis for {display_name}** "
                f"({start_text} to {end_text}) "
                f"(Page {current}/{total_pages}) - "
                f"{period_total} total uses in range"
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

    @commands.hybrid_command(
        name="emojileaderboard",
        aliases=["el"],
        description="Show the server emoji leaderboard with pagination.",
    )
    @app_commands.describe(top_n="number of leaders to include (1-25)")
    async def emoji_leaderboard(self, ctx, top_n: int = 25):
        await maybe_defer(ctx)
        # Bound the work: top_n is user-provided and drives the SQL LIMIT
        # plus per-row user lookups.
        top_n = max(1, min(top_n, MAX_EMOJI_LEADERS))
        hidden = _hidden_user_ids(ctx)
        params = tuple(sorted(hidden))
        where = ""
        if hidden:
            placeholders = ", ".join("?" for _ in params)
            where = f" WHERE user_id NOT IN ({placeholders})"
        with closing(open_db(EMOJI_DB)) as conn:
            server_total = conn.execute(
                f"SELECT COALESCE(SUM(usage_count), 0) FROM emoji_usage{where}",
                params,
            ).fetchone()[0]
            rows = conn.execute(
                f"""
                WITH leaders AS (
                    SELECT user_id, SUM(usage_count) AS total
                    FROM emoji_usage{where} GROUP BY user_id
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
                (*params, top_n),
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
                username = _safe_text(member.display_name)
            else:
                username = "Unknown user"
                fetch_user = getattr(getattr(ctx, "bot", None), "fetch_user", None)
                if callable(fetch_user):
                    try:
                        user = await fetch_user(user_id)
                        username = _safe_text(user.display_name)
                    except (discord.NotFound, discord.HTTPException):
                        username = "Unknown user"

            emojis_display = " ".join(
                f"{_safe_text(emj, 64)}({cnt})" for emj, cnt in top_emojis
            )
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

    @emojidaily.autocomplete("days")
    async def emojidaily_days_autocomplete(self, interaction, current):
        choices = [(str(day), str(day)) for day in EMOJI_DAY_CHOICES]
        await respond_autocomplete(interaction, filter_choices(choices, current))

    @emoji_leaderboard.autocomplete("top_n")
    async def emoji_leaderboard_top_autocomplete(self, interaction, current):
        choices = [(str(count), str(count)) for count in EMOJI_TOP_CHOICES]
        await respond_autocomplete(interaction, filter_choices(choices, current))

    @emojirange.autocomplete("start")
    @emojirange.autocomplete("end")
    async def emojirange_date_autocomplete(self, interaction, current):
        today = datetime.now(timezone.utc).date()
        choices = [
            ((today - timedelta(days=offset)).isoformat(),
             (today - timedelta(days=offset)).isoformat())
            for offset in range(0, 8)
        ]
        await respond_autocomplete(interaction, filter_choices(choices, current))


async def setup(bot):
    await bot.add_cog(EmojiUsageCog(bot))
    logger.info("EMOJI Cog loaded successfully.")


def extract_emojis(text):
    found = [item["emoji"] for item in emoji.emoji_list(text)]
    found.extend(CUSTOM_EMOJI_REGEX.findall(text))
    return found
