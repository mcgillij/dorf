import asyncio
import random
import logging
from contextlib import closing
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands, tasks
from bot.constants import FACTION_DB, DEFAULT_FACTIONS
from bot.db import EventWriter, open_db
from bot.migrations import FACTION_MIGRATIONS, migrate_database
from bot.guild_scope import GuildCog, configured_channel, in_configured_guild
from bot.emoji import extract_emojis
from bot.redis_client import redis_client
from bot.ui import PaginatedView

logger = logging.getLogger(__name__)
_writer = EventWriter("faction")
FACTION_MEMBER_PAGE_SIZE = 20


class FactionCog(GuildCog):
    def __init__(self, bot):
        self.bot = bot
        self._announcement_lock = asyncio.Lock()
        self.init_db()
        self.check_war_end.start()
        self.check_war_warnings.start()

    def init_db(self):
        migrate_database(FACTION_DB, FACTION_MIGRATIONS, "faction_data.db")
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
        WAR_DURATION_DAYS = 7
        with open_db(FACTION_DB) as conn:
            c = conn.cursor()
            c.execute(
                "SELECT started_at, warning_24h_sent, warning_12h_sent, warning_1h_sent FROM war_state WHERE id = 1"
            )
            row = c.fetchone()

            if not row or not row[0]:
                return  # No war active

            war_start = datetime.fromisoformat(row[0]).replace(tzinfo=timezone.utc)
            war_end = war_start + timedelta(days=WAR_DURATION_DAYS)
            now = datetime.now(timezone.utc)
            time_left = war_end - now

            warning_24h_sent, warning_12h_sent, warning_1h_sent = row[1:]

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
                c.execute(f"UPDATE war_state SET {set_clause} WHERE id = 1 AND started_at = ?", params)
                conn.commit()

    @staticmethod
    def _score(user_id, emojis, event_time=None):
        # Assignment, validation after a reset and all increments must
        # observe the same war, even when a rollover starts concurrently.
        with closing(open_db(FACTION_DB)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            c = conn.cursor()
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
            started_at, = c.execute("SELECT started_at FROM war_state WHERE id = 1").fetchone()
            if not started_at:
                return chosen_faction
            started = datetime.fromisoformat(started_at).replace(tzinfo=timezone.utc)
            event_time = event_time or datetime.now(timezone.utc)
            if not started <= event_time < started + timedelta(weeks=1):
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

        await _writer.run(self._score, user_id, [emoji], event_time)

    @commands.Cog.listener()
    async def on_message(self, message):
        if message.author.bot or not in_configured_guild(message.guild):
            return

        user_id = message.author.id
        emojis = extract_emojis(message.content)
        if not emojis:
            return

        await _writer.run(self._score, user_id, emojis, message.created_at)

    @commands.command(name="factioninfo", aliases=["fi"])
    async def factioninfo(self, ctx, page: int = 1):
        """Gives the faction information for the user, paginating its members."""
        user_id = ctx.author.id
        faction_id = await _writer.run(self._score, user_id, [])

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
            joined_at = (
                datetime.fromisoformat(joined_at_row[0]).replace(tzinfo=timezone.utc)
                if joined_at_row
                else None
            )

            # Faction members (all ids; only one page is resolved per render)
            c.execute(
                "SELECT user_id FROM user_factions WHERE faction_id = ? "
                "ORDER BY user_id",
                (faction_id,),
            )
            user_ids = [row[0] for row in c.fetchall()]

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

    @commands.command(name="factionleaderboard", aliases=["fl"])
    async def factionleaderboard(self, ctx, page: int = 1):
        """Show standings and a page of up to 20 members per faction."""
        page_size = FACTION_MEMBER_PAGE_SIZE
        with open_db(FACTION_DB) as conn:
            c = conn.cursor()

            # Fetch war start date
            c.execute("SELECT started_at FROM war_state WHERE id = 1")
            war_row = c.fetchone()
            war_start = (
                datetime.fromisoformat(war_row[0]).replace(tzinfo=timezone.utc)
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

            member_counts = dict(c.execute(
                "SELECT faction_id, COUNT(*) FROM user_factions GROUP BY faction_id"
            ))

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
                    with open_db(FACTION_DB) as conn:
                        member_ids = [
                            row[0]
                            for row in conn.execute(
                                """SELECT user_id FROM user_factions
                                   WHERE faction_id = ?
                                   ORDER BY user_id LIMIT ? OFFSET ?""",
                                (fid, page_size, offset),
                            )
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

    @commands.command(name="warstatus", aliases=["ws", "war_status"])
    async def war_status(self, ctx):
        """Outputs the current war status"""
        WAR_DURATION_DAYS = 7
        with open_db(FACTION_DB) as conn:
            c = conn.cursor()

            # War start date
            c.execute("SELECT started_at FROM war_state WHERE id = 1")
            war_row = c.fetchone()
            if not war_row or not war_row[0]:
                await ctx.send("No war is currently active!")
                return
            war_start = datetime.fromisoformat(war_row[0]).replace(tzinfo=timezone.utc)
            war_end = war_start + timedelta(days=WAR_DURATION_DAYS)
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

    @commands.command(name="startwar")
    @commands.has_permissions(manage_guild=True)
    async def startwar(self, ctx):
        """Start an emoji war after archiving any expired war."""
        active = await _writer.run(self._advance_war, True)
        if active is not None:
            await ctx.send(
                f":warning: An emoji war is already ongoing! It started on `{active.date()}`."
            )
            return
        await ctx.send(
            ":crossed_swords: A new emoji war has begun! Use emojis to represent your faction!"
        )
        await self._deliver_announcements()

    def _advance_war(self, start=False):
        """Serialize timer and manual rollover, committing before any Discord I/O."""
        with closing(open_db(FACTION_DB)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            started_at, = db.execute("SELECT started_at FROM war_state WHERE id = 1").fetchone()
            now = datetime.now(timezone.utc)
            if started_at:
                active = datetime.fromisoformat(started_at).replace(tzinfo=timezone.utc)
                if now - active < timedelta(weeks=1):
                    return active

                scores = db.execute("""
                    SELECT f.id, f.name, f.symbol, COALESCE(SUM(s.usage_count), 0) AS score
                    FROM factions f LEFT JOIN faction_scores s ON f.id = s.faction_id
                    GROUP BY f.id ORDER BY score DESC, f.id
                """).fetchall()
                db.executemany(
                    "INSERT INTO war_history (faction_id, usage_count) VALUES (?, ?)",
                    [(fid, score) for fid, _, _, score in scores],
                )
                db.execute(
                    "INSERT INTO war_announcements (started_at, message) VALUES (?, ?)",
                    (started_at, self._war_result(scores)),
                )
                # Keep the faction definitions and IDs referenced by the history.
                db.execute("DELETE FROM user_factions")

            if started_at or start:
                db.execute("DELETE FROM faction_scores")
                db.execute(
                    """UPDATE war_state SET started_at = ?, warning_24h_sent = 0,
                       warning_12h_sent = 0, warning_1h_sent = 0
                       WHERE id = 1 AND started_at IS ?""",
                    (now.isoformat() if start else None, started_at),
                )
        return None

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

    @commands.command(name="war_history")
    async def show_war_history(self, ctx):
        """Displays the results of past wars from the war_history table."""
        with open_db(FACTION_DB) as conn:
            c = conn.cursor()
            c.execute("""
                SELECT factions.name, factions.symbol, COALESCE(SUM(war_history.usage_count), 0) as score
                FROM factions
                LEFT JOIN war_history ON factions.id = war_history.faction_id
                GROUP BY factions.id
                ORDER BY score DESC
                """)
            results = c.fetchall()

        if not results:
            await ctx.send("No war history available.")
            return

        report = ":scroll: **War History**\n\n"
        for name, symbol, score in results:
            report += f"**{name}** ({symbol}):\n"
            report += f"  Total Score - {score:,} points\n\n"

        await ctx.send(report)


async def setup(bot):
    await bot.add_cog(FactionCog(bot))
    logger.info("Faction Cog loaded successfully.")
