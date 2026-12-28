import asyncio
import json
import random
import re
import logging
from contextlib import closing
from datetime import datetime, timedelta, timezone

import discord
from discord import app_commands
from discord.ext import commands, tasks
from bot import server_config
from bot.constants import FACTION_DB, DEFAULT_FACTIONS
from bot.db import EventWriter, open_db
from bot.migrations import FACTION_MIGRATIONS, Migration, migrate_database
from bot.guild_scope import (
    GuildCog,
    configured_channel,
    configured_guild_id,
    in_configured_guild,
)
from bot.emoji import extract_emojis
from bot.redis_client import redis_client
from bot.slash import (
    WAR_DURATIONS,
    filter_choices,
    respond_autocomplete,
)
from bot.ui import PaginatedView

logger = logging.getLogger(__name__)
_writer = EventWriter("faction")
FACTION_MEMBER_PAGE_SIZE = 20
WAR_HISTORY_PAGE_SIZE = 3
WAR_DURATION = timedelta(days=7)
MAX_WAR_EXTENSION_DAYS = 365
MAX_ADMIN_SCORE_AMOUNT = 1_000_000_000
ADMIN_ADJUSTMENT_EMOJI = "__admin_adjustment__"

WARNING_THRESHOLDS = (
    ("warning_24h_sent", 86400),
    ("warning_12h_sent", 43200),
    ("warning_1h_sent", 3600),
)

# D11 additions local to faction.py so the shared migrations.py owner can
# evolve the base schema independently. Versions continue after
# FACTION_MIGRATIONS (which ends at 7).
FACTION_CONTROL_MIGRATIONS = (
    Migration(
        8,
        "add_faction_controls_and_war_matches",
        sql="""
            ALTER TABLE war_state ADD COLUMN ends_at TEXT;
            ALTER TABLE war_history ADD COLUMN war_match_id INTEGER;
            CREATE TABLE IF NOT EXISTS war_matches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                started_at TEXT NOT NULL,
                ended_at TEXT NOT NULL,
                end_reason TEXT NOT NULL DEFAULT 'expired',
                winner_faction_id INTEGER,
                winner_name TEXT,
                winner_symbol TEXT,
                scores_json TEXT NOT NULL DEFAULT '[]'
            );
            CREATE INDEX IF NOT EXISTS idx_war_matches_ended
                ON war_matches(ended_at);
            CREATE INDEX IF NOT EXISTS idx_war_history_match
                ON war_history(war_match_id);
            CREATE TABLE IF NOT EXISTS faction_optouts (
                user_id INTEGER PRIMARY KEY,
                opted_out_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """,
    ),
)
FACTION_ALL_MIGRATIONS = FACTION_MIGRATIONS + FACTION_CONTROL_MIGRATIONS


def _parse_utc(value):
    """Parse a stored timestamp as timezone-aware UTC."""
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _effective_war_end(started, ends_at):
    """Return the effective end of a war, defaulting legacy rows to 7 days."""
    if ends_at:
        try:
            return _parse_utc(ends_at)
        except (TypeError, ValueError):
            logger.warning("Invalid war ends_at value %r; using 7-day default", ends_at)
    return started + WAR_DURATION


def _format_utc(value, fmt="%Y-%m-%d %H:%M UTC"):
    try:
        return _parse_utc(value).strftime(fmt)
    except (TypeError, ValueError):
        return str(value)


def _format_duration(seconds):
    seconds = max(0, int(seconds))
    days, remainder = divmod(seconds, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, secs = divmod(remainder, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if not parts:
        parts.append(f"{secs}s")
    return " ".join(parts)


def parse_war_extension(value):
    """Parse a bare number of days or a compact duration like 2d, 12h, 1h30m."""
    text = str(value or "").strip().lower()
    if not text:
        raise ValueError("Give a duration like `2d`, `12h`, `1h30m`, or a number of days.")
    if text.isdigit():
        seconds = int(text) * 86400
    else:
        compact = text.replace(" ", "")
        matches = list(re.finditer(r"(\d+)([wdhms])", compact))
        if not matches or "".join(match.group(0) for match in matches) != compact:
            raise ValueError(
                "Use a duration like `2d`, `12h`, `1h30m`, or a number of days."
            )
        units = {"w": 604800, "d": 86400, "h": 3600, "m": 60, "s": 1}
        seconds = sum(int(match.group(1)) * units[match.group(2)] for match in matches)
    if seconds <= 0:
        raise ValueError("Extension must be positive.")
    if seconds > MAX_WAR_EXTENSION_DAYS * 86400:
        raise ValueError(f"Extension cannot exceed {MAX_WAR_EXTENSION_DAYS} days.")
    return seconds


def _hidden_user_ids(ctx):
    guild_id = getattr(getattr(ctx, "guild", None), "id", None)
    if guild_id is None:
        return frozenset()
    return server_config.hidden_user_ids(guild_id)


def _actor_label(ctx):
    author = getattr(ctx, "author", None)
    return (
        getattr(author, "display_name", None)
        or getattr(author, "name", None)
        or str(author)
    )


def _member_label(member):
    return (
        getattr(member, "display_name", None)
        or getattr(member, "name", None)
        or f"User ID {getattr(member, 'id', '?')}"
    )


def _resolve_faction(cursor, query):
    """Resolve a faction by case-insensitive name, symbol, or unique prefix."""
    text = str(query or "").strip()
    if not text:
        return None
    rows = cursor.execute(
        "SELECT id, name, symbol, color FROM factions ORDER BY id"
    ).fetchall()
    for row in rows:
        if row[1].casefold() == text.casefold() or row[2] == text:
            return row
    prefix_matches = [
        row for row in rows if row[1].casefold().startswith(text.casefold())
    ]
    if len(prefix_matches) == 1:
        return prefix_matches[0]
    return None


def _available_factions(cursor):
    rows = cursor.execute(
        "SELECT name, symbol FROM factions ORDER BY id"
    ).fetchall()
    return ", ".join(f"{symbol} **{name}**" for name, symbol in rows)


class FactionCog(GuildCog):
    def __init__(self, bot):
        self.bot = bot
        self._announcement_lock = asyncio.Lock()
        self.init_db()
        self.check_war_end.start()
        self.check_war_warnings.start()

    def init_db(self):
        migrate_database(FACTION_DB, FACTION_ALL_MIGRATIONS, "faction_data.db")
        with closing(open_db(FACTION_DB)) as conn, conn:
            c = conn.cursor()

            # Seed factions if empty
            c.execute("SELECT COUNT(*) FROM factions")
            if c.fetchone()[0] == 0:
                for faction in DEFAULT_FACTIONS:
                    c.execute(
                        "INSERT INTO factions (name, symbol, color) VALUES (?, ?, ?)",
                        (faction["name"], faction["symbol"], faction["color"]),
                    )

            # Ensure war_state exists
            c.execute(
                "INSERT OR IGNORE INTO war_state (id, started_at) VALUES (1, NULL)"
            )

            # Self-heal orphaned rows: past reseeds advanced the factions
            # autoincrement (1..3 -> 4..6 -> ...) while user_factions/
            # faction_scores kept the old ids — scores went invisible and
            # factioninfo crashed. Prune rows whose faction no longer
            # exists; users re-assign naturally on their next emoji.
            c.execute(
                "DELETE FROM user_factions WHERE faction_id NOT IN "
                "(SELECT id FROM factions)"
            )
            c.execute(
                "DELETE FROM faction_scores WHERE faction_id NOT IN "
                "(SELECT id FROM factions)"
            )

            # war_history attribution is recoverable: every seeding path
            # (init_db seed + reset_factions) assigns ids in DEFAULT_FACTIONS
            # order, so id N's name is DEFAULT_FACTIONS[(N-1) % len]. Remap
            # instead of pruning — these rows are past-war scores.
            _case = " ".join(
                f"WHEN {i} THEN (SELECT id FROM factions WHERE name = ?)"
                for i in range(len(DEFAULT_FACTIONS))
            )
            c.execute(
                "UPDATE war_history SET faction_id = CASE (faction_id - 1) % "
                f"{len(DEFAULT_FACTIONS)} {_case} END WHERE faction_id IS NOT NULL "
                "AND faction_id NOT IN (SELECT id FROM factions)",
                [f["name"] for f in DEFAULT_FACTIONS],
            )

            conn.commit()

    async def cog_unload(self):
        self.check_war_warnings.cancel()
        self.check_war_end.cancel()

    @tasks.loop(minutes=5)
    async def check_war_warnings(self):
        try:
            await self._send_war_warnings()
        except Exception:
            logger.exception("War warning failed, retrying on the next tick")

    async def _send_war_warnings(self):
        guild_id = configured_guild_id()
        if guild_id is not None and not server_config.is_feature_enabled(
            guild_id, "faction"
        ):
            return
        with open_db(FACTION_DB) as conn:
            c = conn.cursor()
            c.execute(
                "SELECT started_at, ends_at, warning_24h_sent, warning_12h_sent, "
                "warning_1h_sent FROM war_state WHERE id = 1"
            )
            row = c.fetchone()

            if not row or not row[0]:
                return  # No war active

            war_start = _parse_utc(row[0])
            war_end = _effective_war_end(war_start, row[1])
            now = datetime.now(timezone.utc)
            time_left = war_end - now

            warning_24h_sent, warning_12h_sent, warning_1h_sent = row[2:]

            if time_left.total_seconds() <= 0:
                return
            channel = configured_channel(self.bot)
            if channel is None:
                return  # channel doesn't exist, fail silently

            updates = {}

            if time_left.total_seconds() <= 86400 and not warning_24h_sent:
                await channel.send(
                    "⚔️ **24 hours remaining in the War!** Rally your forces and make every emoji count!"
                )
                updates["warning_24h_sent"] = 1

            if time_left.total_seconds() <= 43200 and not warning_12h_sent:
                await channel.send(
                    "⏳ **12 hours left!** The final stretch is here — unleash your emoji power!"
                )
                updates["warning_12h_sent"] = 1

            if time_left.total_seconds() <= 3600 and not warning_1h_sent:
                await channel.send(
                    "🔥 **Only 1 hour left!!** Everything you do now could change the outcome!"
                )
                updates["warning_1h_sent"] = 1

            if updates:
                # Save which warnings fired
                set_clause = ", ".join([f"{key} = ?" for key in updates])
                params = list(updates.values())
                params.append(row[0])
                c.execute(
                    f"UPDATE war_state SET {set_clause} WHERE id = 1 AND started_at = ?",
                    params,
                )
                conn.commit()

    @staticmethod
    def _score(user_id, emojis, event_time=None, guild_id=None):
        # Assignment, validation after a reset and all increments must
        # observe the same war, even when a rollover starts concurrently.
        effective_guild = guild_id if guild_id is not None else configured_guild_id()
        generic_opted_out = (
            effective_guild is not None
            and server_config.is_user_opted_out(user_id, effective_guild, "faction")
        )
        with closing(open_db(FACTION_DB)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            c = conn.cursor()
            opted_out = generic_opted_out or c.execute(
                "SELECT 1 FROM faction_optouts WHERE user_id = ?", (user_id,)
            ).fetchone()
            if opted_out:
                # Opted-out users keep any existing assignment but never get
                # auto-assigned and never add emoji scores.
                row = c.execute(
                    "SELECT faction_id FROM user_factions WHERE user_id = ?",
                    (user_id,),
                ).fetchone()
                return row[0] if row else None

            c.execute(
                """
                SELECT uf.faction_id
                FROM user_factions uf
                JOIN factions f ON f.id = uf.faction_id
                WHERE uf.user_id = ?
                """,
                (user_id,),
            )
            result = c.fetchone()
            if result:
                chosen_faction = result[0]
            else:
                c.execute("""
                    SELECT factions.id, COUNT(user_factions.user_id) as count
                    FROM factions
                    LEFT JOIN user_factions ON factions.id = user_factions.faction_id
                    GROUP BY factions.id
                """)
                faction_counts = c.fetchall()
                min_count = min(fc[1] for fc in faction_counts)
                least_filled = [fc[0] for fc in faction_counts if fc[1] == min_count]
                chosen_faction = random.choice(least_filled)

                c.execute(
                    "INSERT INTO user_factions (user_id, faction_id) VALUES (?, ?) "
                    # Upsert heals a stale row (dead faction id) instead of
                    # dying on the user_id PRIMARY KEY.
                    "ON CONFLICT(user_id) DO UPDATE SET faction_id = excluded.faction_id",
                    (user_id, chosen_faction),
                )
            if not emojis:
                return chosen_faction
            war = c.execute(
                "SELECT started_at, ends_at FROM war_state WHERE id = 1"
            ).fetchone()
            if not war or not war[0]:
                return chosen_faction
            started = _parse_utc(war[0])
            deadline = _effective_war_end(started, war[1])
            event_time = event_time or datetime.now(timezone.utc)
            if event_time.tzinfo is None:
                event_time = event_time.replace(tzinfo=timezone.utc)
            else:
                event_time = event_time.astimezone(timezone.utc)
            if not started <= event_time < deadline:
                return chosen_faction
            c.executemany("""
                INSERT INTO faction_scores (faction_id, emoji, usage_count)
                VALUES (?, ?, 1)
                ON CONFLICT(faction_id, emoji) DO UPDATE SET
                    usage_count = usage_count + 1,
                    last_used = CURRENT_TIMESTAMP
            """, [(chosen_faction, emoji) for emoji in emojis])
            return chosen_faction

    @commands.Cog.listener()
    async def on_reaction_add(self, reaction, user):
        if user.bot or not in_configured_guild(reaction.message.guild):
            return
        guild_id = reaction.message.guild.id
        if not server_config.is_feature_enabled(guild_id, "faction"):
            return
        channel = getattr(reaction.message, "channel", None)
        if server_config.is_feature_ignored(guild_id, channel, "faction"):
            return
        if server_config.is_user_opted_out(user.id, guild_id, "faction"):
            return

        # Get the emoji as a string
        event_time = datetime.now(timezone.utc)
        emoji = str(reaction.emoji)
        user_id = user.id
        if not emoji:
            return

        # Dedup per reaction identity: Discord re-fires this listener on every
        # remove-and-re-add of the same reaction, so without this a user can
        # loop one reaction and farm war score infinitely (docs/improvement.md P2-28).
        dedup_key = f"faction_rxn:{reaction.message.id}:{user_id}:{emoji}"
        first_time = await asyncio.to_thread(
            redis_client.set, dedup_key, "1", nx=True, ex=600
        )
        if not first_time:
            logger.debug(
                "Skipping duplicate reaction: msg=%s user=%s emoji=%s",
                reaction.message.id,
                user_id,
                emoji,
            )
            return

        await _writer.run(self._score, user_id, [emoji], event_time, guild_id)

    @commands.Cog.listener()
    async def on_message(self, message):
        if message.author.bot or not in_configured_guild(message.guild):
            return
        guild_id = message.guild.id
        if not server_config.is_feature_enabled(guild_id, "faction"):
            return
        channel = getattr(message, "channel", None)
        if server_config.is_feature_ignored(guild_id, channel, "faction"):
            return
        if server_config.is_user_opted_out(message.author.id, guild_id, "faction"):
            return

        user_id = message.author.id
        emojis = extract_emojis(message.content)
        if not emojis:
            return

        await _writer.run(self._score, user_id, emojis, message.created_at, guild_id)

    def _faction_status(self, user_id):
        with open_db(FACTION_DB) as conn:
            row = conn.execute(
                """
                SELECT f.id, f.name, f.symbol, uf.joined_at
                FROM user_factions uf
                JOIN factions f ON f.id = uf.faction_id
                WHERE uf.user_id = ?
                """,
                (user_id,),
            ).fetchone()
            opted_out = conn.execute(
                "SELECT 1 FROM faction_optouts WHERE user_id = ?", (user_id,)
            ).fetchone() is not None
            available = _available_factions(conn.cursor())
        if row:
            return {
                "faction_id": row[0],
                "name": row[1],
                "symbol": row[2],
                "joined_at": row[3],
                "opted_out": opted_out,
                "available": available,
            }
        return {
            "faction_id": None,
            "name": None,
            "symbol": None,
            "joined_at": None,
            "opted_out": opted_out,
            "available": available,
        }

    def _choose_faction(self, user_id, query):
        with closing(open_db(FACTION_DB)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            c = conn.cursor()
            available = _available_factions(c)
            faction = _resolve_faction(c, query)
            if faction is None:
                return {
                    "status": "invalid",
                    "query": str(query or ""),
                    "available": available,
                }
            faction_id, name, symbol, _color = faction
            old = c.execute(
                """
                SELECT f.id, f.name, f.symbol
                FROM user_factions uf
                JOIN factions f ON f.id = uf.faction_id
                WHERE uf.user_id = ?
                """,
                (user_id,),
            ).fetchone()
            was_opted_out = c.execute(
                "SELECT 1 FROM faction_optouts WHERE user_id = ?", (user_id,)
            ).fetchone() is not None
            same = old is not None and old[0] == faction_id
            if same and not was_opted_out:
                return {
                    "status": "same",
                    "name": name,
                    "symbol": symbol,
                }
            if not same:
                c.execute(
                    """
                    INSERT INTO user_factions (user_id, faction_id, joined_at)
                    VALUES (?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(user_id) DO UPDATE SET
                        faction_id = excluded.faction_id,
                        joined_at = CURRENT_TIMESTAMP
                    """,
                    (user_id, faction_id),
                )
            if was_opted_out:
                c.execute(
                    "DELETE FROM faction_optouts WHERE user_id = ?", (user_id,)
                )
            if same:
                status = "rejoined"
            elif old is not None:
                status = "changed"
            else:
                status = "joined"
            return {
                "status": status,
                "name": name,
                "symbol": symbol,
                "old_name": old[1] if old else None,
                "old_symbol": old[2] if old else None,
                "was_opted_out": was_opted_out,
            }

    def _leave_faction(self, user_id):
        with closing(open_db(FACTION_DB)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            c = conn.cursor()
            old = c.execute(
                """
                SELECT f.name, f.symbol
                FROM user_factions uf
                JOIN factions f ON f.id = uf.faction_id
                WHERE uf.user_id = ?
                """,
                (user_id,),
            ).fetchone()
            c.execute("DELETE FROM user_factions WHERE user_id = ?", (user_id,))
            c.execute(
                """
                INSERT INTO faction_optouts (user_id, opted_out_at)
                VALUES (?, CURRENT_TIMESTAMP)
                ON CONFLICT(user_id) DO UPDATE SET
                    opted_out_at = CURRENT_TIMESTAMP
                """,
                (user_id,),
            )
            return {
                "left": old is not None,
                "name": old[0] if old else None,
                "symbol": old[1] if old else None,
            }

    def _set_optout(self, user_id, opted_out):
        with closing(open_db(FACTION_DB)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            c = conn.cursor()
            if opted_out:
                c.execute(
                    """
                    INSERT INTO faction_optouts (user_id, opted_out_at)
                    VALUES (?, CURRENT_TIMESTAMP)
                    ON CONFLICT(user_id) DO UPDATE SET
                        opted_out_at = CURRENT_TIMESTAMP
                    """,
                    (user_id,),
                )
            else:
                c.execute("DELETE FROM faction_optouts WHERE user_id = ?", (user_id,))
            row = c.execute(
                """
                SELECT f.name, f.symbol
                FROM user_factions uf
                JOIN factions f ON f.id = uf.faction_id
                WHERE uf.user_id = ?
                """,
                (user_id,),
            ).fetchone()
            return {
                "opted_out": opted_out,
                "name": row[0] if row else None,
                "symbol": row[1] if row else None,
            }

    @commands.hybrid_command(
        name="factioninfo",
        aliases=["fi"],
        description="Show your faction's information and paginated member list.",
    )
    async def factioninfo(self, ctx, page: int = 1):
        """Gives the faction information for the user, paginating its members."""
        user_id = ctx.author.id
        faction_id = await _writer.run(self._score, user_id, [])

        if faction_id is None:
            status = self._faction_status(user_id)
            await ctx.send(
                "You are opted out of faction auto-assignment and scoring. "
                f"Available factions: {status['available']}. "
                "Use `!joinfaction <name>` to join or `!optoutfaction off` to opt back in."
            )
            return

        with open_db(FACTION_DB) as conn:
            c = conn.cursor()

            # Faction details
            c.execute(
                "SELECT name, symbol, color FROM factions WHERE id = ?", (faction_id,)
            )
            row = c.fetchone()
            if not row:
                # A reset can race the lookup.
                await ctx.send("Your faction data was stale — try again.")
                return
            name, symbol, color = row

            # Join date
            c.execute(
                "SELECT joined_at FROM user_factions WHERE user_id = ?", (user_id,)
            )
            joined_at_row = c.fetchone()
            joined_at = _parse_utc(joined_at_row[0]) if joined_at_row else None
            opted_out = c.execute(
                "SELECT 1 FROM faction_optouts WHERE user_id = ?", (user_id,)
            ).fetchone() is not None

            # Faction members (all ids; only one page is resolved per render)
            c.execute(
                "SELECT user_id FROM user_factions WHERE faction_id = ? "
                "ORDER BY user_id",
                (faction_id,),
            )
            hidden = _hidden_user_ids(ctx)
            user_ids = [row[0] for row in c.fetchall() if row[0] not in hidden]

            # Faction score and full-table total for the share denominator
            score = c.execute(
                "SELECT COALESCE(SUM(usage_count), 0) FROM faction_scores "
                "WHERE faction_id = ?",
                (faction_id,),
            ).fetchone()[0]
            total_score = c.execute(
                "SELECT COALESCE(SUM(usage_count), 0) FROM faction_scores"
            ).fetchone()[0]

        total_pages = max(
            1,
            (len(user_ids) + FACTION_MEMBER_PAGE_SIZE - 1)
            // FACTION_MEMBER_PAGE_SIZE,
        )
        page = max(1, min(int(page), total_pages))
        share = (score / total_score * 100) if total_score else 0.0

        # Optional: Custom flavor/lore for each faction
        faction_flavor = {
            "Atiyas": "🌙 Graceful and wise, shadows are their shield.",
            "Rosies": "🔥 The radiant blaze that never dims.",
            "Booms": "✨ From the void they rise, elusive and fierce.",
        }

        def render(index):
            current = index + 1
            start = index * FACTION_MEMBER_PAGE_SIZE
            page_ids = user_ids[start : start + FACTION_MEMBER_PAGE_SIZE]
            members = []
            for uid in page_ids:
                member = ctx.guild.get_member(uid) if ctx.guild else None
                if member:
                    members.append(member.display_name)
                else:
                    members.append(f"User ID {uid}")

            embed = discord.Embed(
                title=f"{symbol} Welcome to **{name}**!",
                description=faction_flavor.get(name, ""),
                color=int(color.replace("#", "0x"), 16),
            )
            embed.add_field(
                name="📅 Joined",
                value=joined_at.strftime("%Y-%m-%d") if joined_at else "Unknown",
                inline=True,
            )
            embed.add_field(
                name="🧑‍🤝‍🧑 Members", value=str(len(user_ids)), inline=True
            )
            embed.add_field(name="💥 Faction Score", value=str(score), inline=True)
            embed.add_field(
                name="📊 Share of Total",
                value=f"{share:.1f}%",
                inline=True,
            )
            if opted_out:
                embed.add_field(
                    name="🚫 Participation",
                    value=(
                        "Opted out — your emoji activity is not counted toward "
                        "the faction score."
                    ),
                    inline=False,
                )

            field_name = "👥 Member List"
            if total_pages > 1:
                field_name = f"👥 Member List (Page {current}/{total_pages})"
            member_list = ", ".join(members) if members else "No members on this page"
            if len(member_list) > 1024:
                member_list = member_list[:1020] + "..."
            embed.add_field(name=field_name, value=member_list, inline=False)

            embed.set_thumbnail(
                url="https://cdn-icons-png.flaticon.com/512/616/616408.png"
            )
            embed.set_footer(
                text=(
                    "Fight for your faction with emoji power! "
                    f"• Page {current}/{total_pages}"
                )
            )
            return embed

        view = PaginatedView(
            ctx,
            render_page=render,
            total_pages=total_pages,
            initial_page=page - 1,
            timeout=120,
        )
        await view.send(ctx)

    @commands.hybrid_command(
        name="factionleaderboard",
        aliases=["fl"],
        description="Show the faction leaderboard with pagination.",
    )
    async def factionleaderboard(self, ctx, page: int = 1):
        """Show standings and a page of up to 20 members per faction."""
        page_size = FACTION_MEMBER_PAGE_SIZE
        hidden = _hidden_user_ids(ctx)
        with open_db(FACTION_DB) as conn:
            c = conn.cursor()

            # Fetch war start date
            c.execute("SELECT started_at FROM war_state WHERE id = 1")
            war_row = c.fetchone()
            war_start = (
                _parse_utc(war_row[0])
                if war_row and war_row[0]
                else None
            )

            # Get faction scores
            c.execute("""
                SELECT factions.id, factions.name, factions.symbol, factions.color,
                    SUM(faction_scores.usage_count) as score
                FROM factions
                LEFT JOIN faction_scores ON factions.id = faction_scores.faction_id
                GROUP BY factions.id
                ORDER BY score DESC
            """)
            rows = c.fetchall()

            member_ids_by_faction = {}
            for faction_id, member_id in c.execute(
                "SELECT faction_id, user_id FROM user_factions ORDER BY user_id"
            ):
                if member_id in hidden:
                    continue
                member_ids_by_faction.setdefault(faction_id, []).append(member_id)
            member_counts = {
                faction_id: len(member_ids)
                for faction_id, member_ids in member_ids_by_faction.items()
            }

        if not rows:
            await ctx.send("No faction scores yet!")
            return

        total_score = sum((row[4] or 0) for row in rows)
        max_member_pages = max(
            (
                max(1, (count + page_size - 1) // page_size)
                for count in member_counts.values()
            ),
            default=1,
        )
        total_pages = max(1, max_member_pages)
        page = max(1, min(int(page), total_pages))

        async def render(index):
            current = index + 1
            medals = ["🥇", "🥈", "🥉"]
            embed_color = int(rows[0][3].replace("#", "0x"), 16)
            embed = discord.Embed(
                title="🌟 Faction Leaderboard", color=embed_color
            )

            for idx, (fid, name, symbol, color, score) in enumerate(rows):
                medal = medals[idx] if idx < len(medals) else "🏅"
                count = member_counts.get(fid, 0)
                pages = max(1, (count + page_size - 1) // page_size)
                faction_page = current if current <= pages else pages
                member_ids = []
                if current <= pages:
                    offset = (faction_page - 1) * page_size
                    member_ids = member_ids_by_faction.get(fid, [])[
                        offset : offset + page_size
                    ]

                members = []
                for member_id in member_ids:
                    member = self.bot.get_user(member_id)
                    if member is None:
                        # Deleted users raise NotFound; don't let one corpse
                        # kill the whole leaderboard.
                        fetch_user = getattr(self.bot, "fetch_user", None)
                        if callable(fetch_user):
                            try:
                                member = await fetch_user(member_id)
                            except (discord.NotFound, discord.HTTPException):
                                member = None
                        else:
                            member = None
                    members.append(
                        member.display_name
                        if member
                        else f"User ID {member_id}"
                    )

                score_value = score or 0
                share = (
                    (score_value / total_score * 100) if total_score else 0.0
                )
                prefix = (
                    f"**Score:** `{score_value}` ({share:.1f}% of total)\n"
                    f"**Members ({count}), page {current}/{pages}:** "
                )
                value = prefix + (
                    ", ".join(members)
                    if members
                    else "No members on this page"
                )
                embed.add_field(
                    name=f"{medal} {symbol} {name}",
                    value=value if len(value) <= 1024 else value[:1021] + "...",
                    inline=False,
                )

            footer = f"Page {current}/{total_pages}"
            if war_start:
                footer = (
                    f"Emoji War started on "
                    f"{war_start.strftime('%Y-%m-%d')} • {footer}"
                )
                embed.timestamp = war_start
            embed.set_footer(text=footer)
            return embed

        view = PaginatedView(
            ctx,
            render_page=render,
            total_pages=total_pages,
            initial_page=page - 1,
            timeout=120,
        )
        await view.send(ctx)

    @commands.hybrid_command(
        name="warstatus",
        aliases=["ws", "war_status"],
        description="Show the current emoji war status and standings.",
    )
    async def war_status(self, ctx):
        """Outputs the current war status"""
        with open_db(FACTION_DB) as conn:
            c = conn.cursor()

            # War start and effective end dates
            c.execute("SELECT started_at, ends_at FROM war_state WHERE id = 1")
            war_row = c.fetchone()
            if not war_row or not war_row[0]:
                await ctx.send("No war is currently active!")
                return
            war_start = _parse_utc(war_row[0])
            war_end = _effective_war_end(war_start, war_row[1])
            time_remaining = war_end - datetime.now(timezone.utc)

            # Total emoji usages
            c.execute("SELECT SUM(usage_count) FROM faction_scores")
            total_usage = c.fetchone()[0] or 0

            # Faction scores
            c.execute("""
                SELECT factions.name, factions.symbol, SUM(faction_scores.usage_count) as score
                FROM factions
                LEFT JOIN faction_scores ON factions.id = faction_scores.faction_id
                GROUP BY factions.id
                ORDER BY score DESC
            """)
            faction_rows = c.fetchall()

        if not faction_rows:
            await ctx.send("No faction scores yet!")
            return

        # A fresh war has an empty faction_scores table; the LEFT JOIN then
        # SUMs to NULL (not 0) and f"{None:,}" killed the whole command.
        leader_name, leader_symbol, leader_score = faction_rows[0]
        leader_score = leader_score or 0

        embed = discord.Embed(
            title="⚔️ War Status",
            description="The battle rages on! Here's the current situation:",
            color=0xFF5555,
        )

        embed.add_field(
            name="📅 War Started", value=war_start.strftime("%Y-%m-%d"), inline=True
        )
        embed.add_field(
            name="🧮 Total Emoji Uses", value=f"{total_usage:,}", inline=True
        )
        embed.add_field(
            name="🏁 War Ends",
            value=war_end.strftime("%Y-%m-%d %H:%M UTC"),
            inline=True,
        )
        embed.add_field(
            name="🏆 Leading Faction",
            value=f"{leader_symbol} **{leader_name}** with **{leader_score:,}** points",
            inline=False,
        )

        # Top 3 factions
        top_factions = ""
        medals = ["🥇", "🥈", "🥉"]
        for idx, (name, symbol, score) in enumerate(faction_rows[:3]):
            medal = medals[idx] if idx < len(medals) else ""
            top_factions += f"{medal} {symbol} **{name}** - {score or 0:,} points\n"
        embed.add_field(name="🏅 Top Factions", value=top_factions, inline=False)

        # Time remaining
        if time_remaining.total_seconds() > 0:
            days, remainder = divmod(int(time_remaining.total_seconds()), 86400)
            hours, remainder = divmod(remainder, 3600)
            minutes, _ = divmod(remainder, 60)
            time_left_str = f"{days}d {hours}h {minutes}m"
        else:
            time_left_str = "The war has ended!"

        embed.add_field(name="⏳ Time Remaining", value=time_left_str, inline=False)

        embed.set_footer(text="Fight for your faction with emoji power!")
        embed.timestamp = datetime.now(timezone.utc)

        await ctx.send(embed=embed)

    @commands.hybrid_command(
        name="startwar",
        aliases=["start_war"],
        description="Start an emoji war (Manage Server).",
    )
    @commands.has_permissions(manage_guild=True)
    async def startwar(self, ctx):
        """Start an emoji war after archiving any expired war."""
        active = await _writer.run(self._advance_war, True)
        if active is not None:
            await ctx.send(
                f":warning: An emoji war is already ongoing! It started on `{active.date()}`."
            )
            return
        logger.info("startwar actor=%s guild=%s", _actor_label(ctx), getattr(getattr(ctx, "guild", None), "id", None))
        await ctx.send(
            ":crossed_swords: A new emoji war has begun! Use emojis to represent your faction!"
        )
        await self._deliver_announcements()

    @commands.hybrid_command(
        name="endwar",
        aliases=["stopwar", "war_end"],
        description="End the active war, archive scores and announce the result (Manage Server).",
    )
    @commands.has_permissions(manage_guild=True)
    async def endwar(self, ctx):
        """End the active war now, archive its scores, and announce the result."""
        result = await _writer.run(self._end_war)
        if result["status"] == "inactive":
            await ctx.send("No war is currently active.")
            return
        await self._deliver_announcements()
        winner = result.get("winner")
        if winner:
            winner_text = (
                f"{winner['symbol']} **{winner['name']}** "
                f"({winner['score']:,} points)"
            )
        else:
            winner_text = "no scores were recorded"
        logger.info(
            "endwar actor=%s started_at=%s ended_at=%s",
            _actor_label(ctx),
            result["started_at"],
            result["ended_at"],
        )
        await ctx.send(
            f"🏁 {_actor_label(ctx)} ended the war. Winner: {winner_text}. "
            "The final standings were archived to war history."
        )

    @commands.hybrid_command(
        name="cancelwar",
        aliases=["war_cancel", "cancel_war"],
        description="Cancel the active war without archiving it (Manage Server).",
    )
    @commands.has_permissions(manage_guild=True)
    async def cancelwar(self, ctx):
        """Cancel the active war and discard its current scores without history."""
        result = await _writer.run(self._cancel_war)
        if result["status"] == "inactive":
            await ctx.send("No war is currently active.")
            return
        logger.info(
            "cancelwar actor=%s started_at=%s discarded=%s",
            _actor_label(ctx),
            result["started_at"],
            result["discarded"],
        )
        await ctx.send(
            f"🛑 {_actor_label(ctx)} cancelled the active war that started on "
            f"`{_format_utc(result['started_at'], '%Y-%m-%d')}`. "
            f"Discarded {result['discarded']:,} current point(s); no history entry was created."
        )

    @commands.hybrid_command(
        name="extendwar",
        aliases=["war_extend"],
        description="Extend the active war by a duration like 2d, 12h, or a number of days.",
    )
    @app_commands.describe(duration="duration like 2d, 12h, 1h30m, or days")
    @commands.has_permissions(manage_guild=True)
    async def extendwar(self, ctx, duration: str):
        """Extend the active war by a duration like 2d, 12h, or a number of days."""
        try:
            seconds = parse_war_extension(duration)
        except ValueError as exc:
            await ctx.send(str(exc))
            return
        result = await _writer.run(self._extend_war, seconds)
        if result["status"] == "inactive":
            await ctx.send("No war is currently active.")
            return
        if result["status"] == "expired":
            await ctx.send(
                "The war has already reached its end time; it cannot be extended."
            )
            return
        if result["status"] == "too_long":
            await ctx.send(
                f"The war cannot be extended past {MAX_WAR_EXTENSION_DAYS} days from now."
            )
            return
        logger.info(
            "extendwar actor=%s delta=%s old_end=%s new_end=%s",
            _actor_label(ctx),
            seconds,
            result["old_end"],
            result["new_end"],
        )
        await ctx.send(
            f"⏳ {_actor_label(ctx)} extended the war by "
            f"{_format_duration(seconds)}. It now ends "
            f"{_format_utc(result['new_end'])}."
        )

    @commands.hybrid_command(
        name="joinfaction",
        aliases=["choosefaction", "pickfaction"],
        description="Join or change your faction by name or symbol.",
    )
    @app_commands.describe(faction_name="faction name or symbol")
    async def joinfaction(self, ctx, *, faction_name: str = ""):
        """Join or change your faction by name or symbol."""
        result = await _writer.run(self._choose_faction, ctx.author.id, faction_name)
        if result["status"] == "invalid":
            if result["query"].strip():
                await ctx.send(
                    f"Unknown faction `{result['query']}`. Available: {result['available']}."
                )
            else:
                await ctx.send(
                    f"Choose a faction by name or symbol: {result['available']}."
                )
            return
        if result["status"] == "same":
            await ctx.send(
                f"You are already in {result['symbol']} **{result['name']}**."
            )
            return
        if result["status"] == "changed":
            message = (
                f"🔄 You changed faction from {result['old_symbol']} "
                f"**{result['old_name']}** to {result['symbol']} **{result['name']}**."
            )
        else:
            message = f"✅ You joined {result['symbol']} **{result['name']}**!"
        if result.get("was_opted_out"):
            message += " Your opt-out was cleared, so your emoji activity counts again."
        await ctx.send(message)
        logger.info(
            "joinfaction user=%s status=%s faction=%s",
            ctx.author.id,
            result["status"],
            result["name"],
        )

    @commands.hybrid_command(
        name="leavefaction",
        aliases=["leave_faction"],
        description="Leave your faction and opt out of auto-assignment and scoring.",
    )
    async def leavefaction(self, ctx):
        """Leave your faction and opt out of future auto-assignment and scoring."""
        result = await _writer.run(self._leave_faction, ctx.author.id)
        if result["left"]:
            message = (
                f"👋 You left {result['symbol']} **{result['name']}** and opted out "
                "of faction auto-assignment and scoring."
            )
        else:
            message = (
                "You were not in a faction. You are now opted out of faction "
                "auto-assignment and scoring."
            )
        await ctx.send(
            message + " Use `!joinfaction <name>` to rejoin or `!optoutfaction off` to opt back in."
        )

    @commands.hybrid_command(
        name="optoutfaction",
        aliases=["optout_faction"],
        description="Opt out of or back into faction auto-assignment and scoring.",
    )
    @app_commands.describe(state="on or off (omit for status)")
    async def optoutfaction(self, ctx, state: str = None):
        """Opt out of or back into faction auto-assignment and scoring."""
        if state is None:
            status = self._faction_status(ctx.author.id)
            current = (
                f"{status['symbol']} **{status['name']}**"
                if status["name"]
                else "no faction"
            )
            await ctx.send(
                f"Faction opt-out is **{'on' if status['opted_out'] else 'off'}** "
                f"(current faction: {current}). Use `!optoutfaction on` or `!optoutfaction off`."
            )
            return
        normalized = state.strip().lower()
        on_values = {"on", "true", "yes", "1", "enable", "enabled", "optout", "out"}
        off_values = {"off", "false", "no", "0", "disable", "disabled", "optin", "in"}
        if normalized in on_values:
            opted_out = True
        elif normalized in off_values:
            opted_out = False
        else:
            await ctx.send("Use `!optoutfaction on` or `!optoutfaction off`.")
            return
        result = await _writer.run(self._set_optout, ctx.author.id, opted_out)
        if opted_out:
            if result["name"]:
                message = (
                    f"🚫 You opted out. Your current faction {result['symbol']} "
                    f"**{result['name']}** is preserved, but your emoji activity is not scored."
                )
            else:
                message = (
                    "🚫 You opted out of faction auto-assignment and scoring."
                )
        else:
            if result["name"]:
                message = (
                    f"✅ You opted back in to {result['symbol']} **{result['name']}**. "
                    "Your emoji activity counts again."
                )
            else:
                message = (
                    "✅ You opted back in. You have no faction yet; post or react "
                    "with an emoji to be auto-assigned, or use `!joinfaction`."
                )
        await ctx.send(message)

    @commands.hybrid_command(
        name="myfaction",
        aliases=["factionme"],
        description="Show your faction and opt-out status.",
    )
    async def myfaction(self, ctx):
        """Show your faction and opt-out status."""
        status = self._faction_status(ctx.author.id)
        if not status["name"]:
            if status["opted_out"]:
                await ctx.send(
                    "You have no faction and are opted out of auto-assignment. "
                    f"Available: {status['available']}."
                )
            else:
                await ctx.send(
                    "You have not joined a faction yet. Use `!joinfaction <name>` "
                    "or post/react with an emoji to be auto-assigned."
                )
            return
        prefix = "🚫 Opted out — scores are not counted" if status["opted_out"] else "✅ Active"
        joined = (
            f" Joined: {_format_utc(status['joined_at'], '%Y-%m-%d')}."
            if status["joined_at"]
            else ""
        )
        await ctx.send(
            f"Your faction is {status['symbol']} **{status['name']}**.{joined} {prefix}."
        )

    @commands.hybrid_command(
        name="faction_assign",
        aliases=["assignfaction", "factionassign"],
        description="Assign a member to a faction by name or symbol (Manage Server).",
    )
    @app_commands.describe(member="member to assign", faction_name="faction name or symbol")
    @commands.has_permissions(manage_guild=True)
    async def faction_assign(self, ctx, member: discord.Member, *, faction_name: str = ""):
        """Assign a member to a faction by name or symbol (Manage Server)."""
        member_guild = getattr(member, "guild", None)
        ctx_guild = getattr(ctx, "guild", None)
        if (
            member_guild is not None
            and ctx_guild is not None
            and getattr(member_guild, "id", None) != getattr(ctx_guild, "id", None)
        ):
            await ctx.send("That member is not in this server.")
            return
        result = await _writer.run(self._choose_faction, member.id, faction_name)
        if result["status"] == "invalid":
            await ctx.send(
                f"Unknown faction `{result['query']}`. Available: {result['available']}."
            )
            return
        logger.info(
            "faction_assign actor=%s target=%s faction=%s status=%s",
            _actor_label(ctx),
            getattr(member, "id", None),
            result["name"],
            result["status"],
        )
        if result["status"] == "same":
            await ctx.send(
                f"{_member_label(member)} is already in {result['symbol']} **{result['name']}**."
            )
        else:
            await ctx.send(
                f"⚙️ {_actor_label(ctx)} assigned {_member_label(member)} to "
                f"{result['symbol']} **{result['name']}**."
            )

    @commands.hybrid_command(
        name="factionscore",
        aliases=["faction_adjust", "faction_score", "factionadjust"],
        description="Adjust an active faction's score with add, remove, or set (Manage Server).",
    )
    @app_commands.describe(
        action="add, remove, or set",
        faction="faction name or symbol",
        amount="score amount",
    )
    @commands.has_permissions(manage_guild=True)
    async def factionscore(self, ctx, action: str, faction: str, amount: int):
        """Adjust an active faction's score: add, remove, or set (Manage Server)."""
        mode = str(action or "").strip().lower()
        if mode not in ("add", "remove", "set"):
            await ctx.send("Use `!factionscore add|remove|set <faction> <amount>`.")
            return
        try:
            amount = int(amount)
        except (TypeError, ValueError):
            await ctx.send("Amount must be a whole number.")
            return
        if amount < 0:
            await ctx.send("Amount cannot be negative.")
            return
        if mode in ("add", "remove") and amount <= 0:
            await ctx.send("Amount must be greater than zero.")
            return
        amount = min(int(amount), MAX_ADMIN_SCORE_AMOUNT)
        result = await _writer.run(self._adjust_faction_score, mode, faction, amount)
        if result["status"] == "inactive":
            await ctx.send("No war is currently active; faction scores can only be adjusted during a war.")
            return
        if result["status"] == "invalid":
            await ctx.send(
                f"Unknown faction `{result['query']}`. Available: {result['available']}."
            )
            return
        delta = result["new_score"] - result["old_score"]
        clamped = " (clamped to available score)" if result.get("clamped") else ""
        logger.info(
            "factionscore actor=%s action=%s faction=%s amount=%s old=%s new=%s",
            _actor_label(ctx),
            mode,
            result["name"],
            amount,
            result["old_score"],
            result["new_score"],
        )
        await ctx.send(
            f"⚙️ {_actor_label(ctx)} used `{mode}` on {result['symbol']} "
            f"**{result['name']}**: score {result['old_score']:,} → "
            f"{result['new_score']:,} ({delta:+,}){clamped}."
        )

    def _archive_war(self, db, started_at, ended_at, reason):
        scores = db.execute("""
            SELECT f.id, f.name, f.symbol, COALESCE(SUM(s.usage_count), 0) AS score
            FROM factions f LEFT JOIN faction_scores s ON f.id = s.faction_id
            GROUP BY f.id ORDER BY score DESC, f.id
        """).fetchall()
        ended_iso = ended_at.astimezone(timezone.utc).isoformat()
        winner = scores[0] if scores and (scores[0][3] or 0) > 0 else None
        payload = json.dumps(
            [
                {
                    "faction_id": fid,
                    "name": name,
                    "symbol": symbol,
                    "score": score or 0,
                }
                for fid, name, symbol, score in scores
            ]
        )
        cursor = db.execute(
            """
            INSERT INTO war_matches (
                started_at, ended_at, end_reason, winner_faction_id,
                winner_name, winner_symbol, scores_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                started_at,
                ended_iso,
                reason,
                winner[0] if winner else None,
                winner[1] if winner else None,
                winner[2] if winner else None,
                payload,
            ),
        )
        match_id = cursor.lastrowid
        db.executemany(
            """
            INSERT INTO war_history (
                ended_at, faction_id, emoji, usage_count, war_match_id
            ) VALUES (?, ?, NULL, ?, ?)
            """,
            [
                (ended_iso, fid, score or 0, match_id)
                for fid, _name, _symbol, score in scores
            ],
        )
        db.execute(
            "INSERT INTO war_announcements (started_at, message) VALUES (?, ?)",
            (started_at, self._war_result(scores)),
        )
        return {
            "winner": (
                {
                    "faction_id": winner[0],
                    "name": winner[1],
                    "symbol": winner[2],
                    "score": winner[3] or 0,
                }
                if winner
                else None
            ),
            "scores": [
                {
                    "faction_id": fid,
                    "name": name,
                    "symbol": symbol,
                    "score": score or 0,
                }
                for fid, name, symbol, score in scores
            ],
        }

    def _advance_war(self, start=False):
        """Serialize timer and manual rollover, committing before any Discord I/O."""
        with closing(open_db(FACTION_DB)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT started_at, ends_at FROM war_state WHERE id = 1"
            ).fetchone()
            started_at, ends_at = row if row else (None, None)
            now = datetime.now(timezone.utc)
            if started_at:
                active = _parse_utc(started_at)
                deadline = _effective_war_end(active, ends_at)
                if now < deadline:
                    return active

                # The war ended at its effective deadline (which may be a
                # legacy start+7d or an admin-extended end time).
                self._archive_war(db, started_at, deadline, "expired")
                db.execute("DELETE FROM user_factions")

            if started_at or start:
                db.execute("DELETE FROM faction_scores")
                if start:
                    new_start = now.isoformat()
                    new_end = (now + WAR_DURATION).isoformat()
                    db.execute(
                        """UPDATE war_state SET started_at = ?, ends_at = ?,
                           warning_24h_sent = 0, warning_12h_sent = 0,
                           warning_1h_sent = 0
                           WHERE id = 1 AND started_at IS ?""",
                        (new_start, new_end, started_at),
                    )
                else:
                    db.execute(
                        """UPDATE war_state SET started_at = NULL, ends_at = NULL,
                           warning_24h_sent = 0, warning_12h_sent = 0,
                           warning_1h_sent = 0
                           WHERE id = 1 AND started_at IS ?""",
                        (started_at,),
                    )
        return None

    def _end_war(self):
        with closing(open_db(FACTION_DB)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT started_at, ends_at FROM war_state WHERE id = 1"
            ).fetchone()
            if not row or not row[0]:
                return {"status": "inactive"}
            started_at, ends_at = row
            start_dt = _parse_utc(started_at)
            deadline = _effective_war_end(start_dt, ends_at)
            now = datetime.now(timezone.utc)
            if now >= deadline:
                ended_at = deadline
                reason = "expired"
            else:
                ended_at = now
                reason = "ended"
            archived = self._archive_war(db, started_at, ended_at, reason)
            db.execute("DELETE FROM user_factions")
            db.execute("DELETE FROM faction_scores")
            db.execute(
                """UPDATE war_state SET started_at = NULL, ends_at = NULL,
                   warning_24h_sent = 0, warning_12h_sent = 0,
                   warning_1h_sent = 0
                   WHERE id = 1 AND started_at = ?""",
                (started_at,),
            )
            return {
                "status": "ended",
                "started_at": started_at,
                "ended_at": ended_at.astimezone(timezone.utc).isoformat(),
                "reason": reason,
                **archived,
            }

    def _cancel_war(self):
        with closing(open_db(FACTION_DB)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT started_at FROM war_state WHERE id = 1"
            ).fetchone()
            if not row or not row[0]:
                return {"status": "inactive"}
            started_at = row[0]
            discarded = db.execute(
                "SELECT COALESCE(SUM(usage_count), 0) FROM faction_scores"
            ).fetchone()[0] or 0
            db.execute("DELETE FROM user_factions")
            db.execute("DELETE FROM faction_scores")
            db.execute(
                """UPDATE war_state SET started_at = NULL, ends_at = NULL,
                   warning_24h_sent = 0, warning_12h_sent = 0,
                   warning_1h_sent = 0
                   WHERE id = 1 AND started_at = ?""",
                (started_at,),
            )
            return {
                "status": "cancelled",
                "started_at": started_at,
                "discarded": discarded,
            }

    def _extend_war(self, delta_seconds):
        with closing(open_db(FACTION_DB)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """SELECT started_at, ends_at, warning_24h_sent,
                   warning_12h_sent, warning_1h_sent
                   FROM war_state WHERE id = 1"""
            ).fetchone()
            if not row or not row[0]:
                return {"status": "inactive"}
            started_at, ends_at = row[0], row[1]
            flags = dict(zip(
                ("warning_24h_sent", "warning_12h_sent", "warning_1h_sent"),
                row[2:],
            ))
            now = datetime.now(timezone.utc)
            start_dt = _parse_utc(started_at)
            current_end = _effective_war_end(start_dt, ends_at)
            if current_end <= now:
                return {"status": "expired"}
            new_end = current_end + timedelta(seconds=delta_seconds)
            if new_end > now + timedelta(days=MAX_WAR_EXTENSION_DAYS):
                return {"status": "too_long"}
            new_time_left = (new_end - now).total_seconds()
            reset = {}
            for column, threshold in WARNING_THRESHOLDS:
                if flags.get(column) and new_time_left > threshold:
                    reset[column] = 0
            assignments = ["ends_at = ?"] + [f"{key} = ?" for key in reset]
            params = [new_end.isoformat()] + list(reset.values()) + [started_at]
            db.execute(
                f"UPDATE war_state SET {', '.join(assignments)} "
                "WHERE id = 1 AND started_at = ?",
                params,
            )
            return {
                "status": "extended",
                "started_at": started_at,
                "old_end": current_end.isoformat(),
                "new_end": new_end.isoformat(),
                "reset_warnings": list(reset),
            }

    def _adjust_faction_score(self, mode, query, amount):
        with closing(open_db(FACTION_DB)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            c = db.cursor()
            active = c.execute(
                "SELECT started_at FROM war_state WHERE id = 1"
            ).fetchone()
            if not active or not active[0]:
                return {"status": "inactive"}
            faction = _resolve_faction(c, query)
            if faction is None:
                return {
                    "status": "invalid",
                    "query": str(query or ""),
                    "available": _available_factions(c),
                }
            faction_id, name, symbol, _color = faction
            old_score = c.execute(
                "SELECT COALESCE(SUM(usage_count), 0) FROM faction_scores "
                "WHERE faction_id = ?",
                (faction_id,),
            ).fetchone()[0] or 0
            clamped = False
            if mode == "add":
                c.execute(
                    """
                    INSERT INTO faction_scores (faction_id, emoji, usage_count)
                    VALUES (?, ?, ?)
                    ON CONFLICT(faction_id, emoji) DO UPDATE SET
                        usage_count = usage_count + excluded.usage_count,
                        last_used = CURRENT_TIMESTAMP
                    """,
                    (faction_id, ADMIN_ADJUSTMENT_EMOJI, amount),
                )
                new_score = old_score + amount
            elif mode == "remove":
                remaining = min(amount, old_score)
                clamped = amount > old_score
                to_remove = remaining
                if remaining:
                    rows = c.execute(
                        """
                        SELECT emoji, usage_count FROM faction_scores
                        WHERE faction_id = ? AND usage_count > 0
                        ORDER BY CASE WHEN emoji = ? THEN 0 ELSE 1 END,
                                 usage_count DESC, emoji
                        """,
                        (faction_id, ADMIN_ADJUSTMENT_EMOJI),
                    ).fetchall()
                    for emoji, count in rows:
                        if remaining <= 0:
                            break
                        count = count or 0
                        if count <= 0:
                            continue
                        take = min(count, remaining)
                        if take >= count:
                            c.execute(
                                "DELETE FROM faction_scores WHERE faction_id = ? AND emoji = ?",
                                (faction_id, emoji),
                            )
                        else:
                            c.execute(
                                """UPDATE faction_scores
                                   SET usage_count = ?, last_used = CURRENT_TIMESTAMP
                                   WHERE faction_id = ? AND emoji = ?""",
                                (count - take, faction_id, emoji),
                            )
                        remaining -= take
                new_score = old_score - to_remove
            else:  # set
                c.execute(
                    "DELETE FROM faction_scores WHERE faction_id = ?",
                    (faction_id,),
                )
                if amount > 0:
                    c.execute(
                        """INSERT INTO faction_scores (faction_id, emoji, usage_count)
                           VALUES (?, ?, ?)""",
                        (faction_id, ADMIN_ADJUSTMENT_EMOJI, amount),
                    )
                new_score = amount
            return {
                "status": "adjusted",
                "name": name,
                "symbol": symbol,
                "old_score": old_score,
                "new_score": new_score,
                "clamped": clamped,
            }

    @staticmethod
    def _war_result(scores):
        if not scores or not scores[0][3]:
            return ":trophy: The emoji war has ended, but no scores were recorded!"
        _, winner, symbol, score = scores[0]
        lines = [
            ":trophy: The emoji war has ended!",
            f"🏆 **Winner:** {symbol} **{winner}** with **{score:,}** points!",
            "📊 **Final Standings:**",
        ]
        for medal, (_, name, symbol, score) in zip(("🥇", "🥈", "🥉"), scores):
            lines.append(f"{medal} {symbol} **{name}** - {score:,} points")
        return "\n".join(lines)

    async def _deliver_announcements(self):
        # A manual start must not wait for a previous send to finish.
        if self._announcement_lock.locked():
            return
        async with self._announcement_lock:
            channel = configured_channel(self.bot)
            if channel is None:
                return
            with closing(open_db(FACTION_DB)) as db:
                pending = db.execute(
                    "SELECT started_at, message FROM war_announcements ORDER BY started_at"
                ).fetchall()
            for started_at, message in pending:
                try:
                    await channel.send(message)
                except Exception:
                    logger.exception("War announcement failed, retrying on the next tick")
                    return
                with closing(open_db(FACTION_DB)) as db, db:
                    db.execute("DELETE FROM war_announcements WHERE started_at = ?", (started_at,))

    @tasks.loop(minutes=5)
    async def check_war_end(self):
        try:
            await _writer.run(self._advance_war)
            await self._deliver_announcements()
        except Exception:
            logger.exception("War rollover failed, retrying on the next tick")

    @staticmethod
    def _load_war_history(conn):
        records = []
        matches = conn.execute(
            """
            SELECT id, started_at, ended_at, end_reason, winner_faction_id,
                   winner_name, winner_symbol, scores_json
            FROM war_matches
            ORDER BY ended_at DESC, id DESC
            """
        ).fetchall()
        for (
            match_id,
            started_at,
            ended_at,
            reason,
            winner_id,
            winner_name,
            winner_symbol,
            scores_json,
        ) in matches:
            try:
                scores = json.loads(scores_json or "[]")
            except (TypeError, ValueError):
                scores = []
            if not isinstance(scores, list):
                scores = []
            records.append(
                {
                    "id": match_id,
                    "started_at": started_at,
                    "ended_at": ended_at,
                    "reason": reason,
                    "winner": (
                        {
                            "faction_id": winner_id,
                            "name": winner_name,
                            "symbol": winner_symbol,
                            "score": scores[0].get("score", 0) if scores else 0,
                        }
                        if winner_name
                        else None
                    ),
                    "scores": scores,
                    "legacy": False,
                }
            )

        # Old war_history rows have no match row. Group them by ended_at so
        # each historical finalization stays visible after the upgrade.
        legacy = conn.execute(
            """
            SELECT h.ended_at, h.faction_id, f.name, f.symbol,
                   COALESCE(SUM(h.usage_count), 0) AS score
            FROM war_history h
            LEFT JOIN factions f ON f.id = h.faction_id
            WHERE h.war_match_id IS NULL
            GROUP BY h.ended_at, h.faction_id
            ORDER BY h.ended_at, h.faction_id
            """
        ).fetchall()
        legacy_groups = {}
        for ended_at, faction_id, name, symbol, score in legacy:
            key = str(ended_at)
            group = legacy_groups.setdefault(key, {})
            group[faction_id] = {
                "faction_id": faction_id,
                "name": name or "Unknown faction",
                "symbol": symbol or "❔",
                "score": score or 0,
            }
        for ended_at, group in legacy_groups.items():
            scores = sorted(
                group.values(),
                key=lambda item: (-item["score"], item["faction_id"] or 0),
            )
            winner = scores[0] if scores and scores[0]["score"] > 0 else None
            records.append(
                {
                    "id": None,
                    "started_at": None,
                    "ended_at": ended_at,
                    "reason": "legacy",
                    "winner": winner,
                    "scores": scores,
                    "legacy": True,
                }
            )
        def sort_time(record):
            try:
                return _parse_utc(record["ended_at"])
            except (TypeError, ValueError):
                return datetime.min.replace(tzinfo=timezone.utc)

        records.sort(key=sort_time, reverse=True)
        return records

    @commands.hybrid_command(
        name="war_history",
        aliases=["warhistory"],
        description="Show past wars with start/end times, scores, and winner.",
    )
    async def show_war_history(self, ctx, page: int = 1):
        """Displays each past war with start/end times, scores, and winner."""
        with open_db(FACTION_DB) as conn:
            records = self._load_war_history(conn)

        if not records:
            await ctx.send("No war history available.")
            return

        total_pages = max(1, (len(records) + WAR_HISTORY_PAGE_SIZE - 1) // WAR_HISTORY_PAGE_SIZE)
        page = max(1, min(int(page), total_pages))

        def render(index):
            current = index + 1
            start = index * WAR_HISTORY_PAGE_SIZE
            page_records = records[start : start + WAR_HISTORY_PAGE_SIZE]
            lines = [
                f":scroll: **War History** (page {current}/{total_pages})",
                "",
            ]
            for record in page_records:
                if record["legacy"]:
                    header = f"**Legacy war** — ended {_format_utc(record['ended_at'])}"
                else:
                    header = (
                        f"**War** — started {_format_utc(record['started_at'])} → "
                        f"ended {_format_utc(record['ended_at'])} ({record['reason']})"
                    )
                lines.append(header)
                winner = record["winner"]
                if winner:
                    lines.append(
                        f"🏆 **Winner:** {winner.get('symbol', '')} "
                        f"**{winner.get('name', 'Unknown')}** — "
                        f"{winner.get('score', 0):,} points"
                    )
                else:
                    lines.append("🏆 **Winner:** none — no scores recorded")
                medals = ("🥇", "🥈", "🥉")
                for idx, score in enumerate(record["scores"]):
                    medal = medals[idx] if idx < len(medals) else "🏅"
                    lines.append(
                        f"{medal} {score.get('symbol', '')} **{score.get('name', 'Unknown')}**"
                        f" — {score.get('score', 0):,} points"
                    )
                lines.append("")
            return "\n".join(lines).rstrip()

        view = PaginatedView(
            ctx,
            render_page=render,
            total_pages=total_pages,
            initial_page=page - 1,
            timeout=120,
        )
        await view.send(ctx)

    def _faction_name_choices(self, limit=50):
        names = []
        try:
            with open_db(FACTION_DB) as conn:
                rows = conn.execute(
                    "SELECT name, symbol FROM factions ORDER BY id LIMIT ?",
                    (max(1, min(int(limit), 100)),),
                ).fetchall()
            for name, symbol in rows:
                names.append((f"{symbol} {name}", str(name)))
                if symbol:
                    names.append((f"{symbol} — symbol", str(symbol)))
        except Exception:
            names = []
        if not names:
            for entry in DEFAULT_FACTIONS:
                names.append(
                    (f"{entry['symbol']} {entry['name']}", entry["name"])
                )
                names.append(
                    (f"{entry['symbol']} — symbol", entry["symbol"])
                )
        return names

    @joinfaction.autocomplete("faction_name")
    @faction_assign.autocomplete("faction_name")
    @factionscore.autocomplete("faction")
    async def faction_name_autocomplete(self, interaction, current):
        await respond_autocomplete(
            interaction,
            filter_choices(self._faction_name_choices(), current),
        )

    @optoutfaction.autocomplete("state")
    async def optoutfaction_state_autocomplete(self, interaction, current):
        await respond_autocomplete(
            interaction, filter_choices([("on", "on"), ("off", "off")], current)
        )

    @extendwar.autocomplete("duration")
    async def extendwar_duration_autocomplete(self, interaction, current):
        await respond_autocomplete(
            interaction,
            filter_choices([(value, value) for value in WAR_DURATIONS], current),
        )

    @factionscore.autocomplete("action")
    async def factionscore_action_autocomplete(self, interaction, current):
        await respond_autocomplete(
            interaction,
            filter_choices(
                [("add", "add"), ("remove", "remove"), ("set", "set")], current
            ),
        )


async def setup(bot):
    await bot.add_cog(FactionCog(bot))
    logger.info("Faction Cog loaded successfully.")
