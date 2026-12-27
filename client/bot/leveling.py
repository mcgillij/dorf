from contextlib import closing
import datetime
import random
import asyncio

import logging
import discord
from discord.ext import commands

from bot.constants import (
    XP_DB,
    XP_COOLDOWN_SECONDS,
    LEVEL_THRESHOLDS,
    LEVEL_ROLE_MAPPING,
    PRESTIGE_ROLE_ID,
)
from bot.guild_scope import GuildCog, configured_channel, in_configured_guild
from bot.db import EventWriter, open_db
from bot.migrations import LEVELING_MIGRATIONS, migrate_database
from bot.ui import PaginatedView

logger = logging.getLogger(__name__)
_writer = EventWriter("leveling")
LEADERBOARD_PAGE_SIZE = 10


async def send_fancy_levelup(destination, user, level, new_title=None, next_title=None):
    phrases = [
        "has ascended!",
        "leveled up!",
        "evolved!",
        "unlocked a new path!",
        "awakened!",
        "powered up!",
        "achieved greatness!",
        "grew stronger!",
    ]
    random_phrase = random.choice(phrases)

    embed = discord.Embed(
        title=f"🌟 {user.display_name} {random_phrase}",
        description=f"🆙 Reached **Level {level}**!",
        color=discord.Color.from_rgb(255, 215, 0),  # Gold color
    )

    if new_title:
        embed.add_field(
            name="New Title Unlocked!", value=f"🎖️ {new_title}", inline=False
        )

    if next_title:
        embed.add_field(
            name="Next Title",
            value=f"🔜 {next_title} at Level {level + 1}",
            inline=False,
        )

    if user.avatar:
        embed.set_thumbnail(url=user.avatar.url)
    else:
        embed.set_thumbnail(url=user.default_avatar.url)

    embed.set_footer(text="Keep chatting to grow stronger! 🚀")

    await destination.send(embed=embed)


def get_current_timestamp():
    return datetime.datetime.now(datetime.timezone.utc).timestamp()


async def setup(bot):
    await bot.add_cog(Leveling(bot))
    logger.info("Leveling Cog loaded successfully.")


class Leveling(GuildCog):
    def __init__(self, bot):
        logger.info("Initializing Leveling Cog")
        self.bot = bot
        self.init_db()

    def init_db(self):
        logger.info("Initializing XP database")
        migrate_database(XP_DB, LEVELING_MIGRATIONS, "xp_users.db")

    async def check_and_assign_roles(self, member, new_level):
        target = None
        for level_req, role_id in sorted(LEVEL_ROLE_MAPPING.items(), reverse=True):
            if new_level >= level_req:
                target = member.guild.get_role(role_id)
                if target:
                    break
        if not target:
            return "skipped"
        levels = set(LEVEL_ROLE_MAPPING.values())
        obsolete = [role for role in member.roles if role.id in levels and role.id != target.id]
        needs_target = all(role.id != target.id for role in member.roles)
        if not obsolete and not needs_target:
            return "skipped"
        try:
            # Add first so a permissions failure cannot strip the existing title.
            if needs_target:
                await member.add_roles(target)
            if obsolete:
                await member.remove_roles(*obsolete)
        except discord.HTTPException as exc:
            logger.error("Role update failed for %s: %s", member.id, type(exc).__name__)
            return "failed"
        return "updated"

    @commands.command(name="reassign_all_roles")
    @commands.has_permissions(administrator=True)
    @commands.guild_only()
    async def reassign_all_roles(self, ctx):
        """Re-calculate and assign roles for all members based on their levels. Admin-only"""
        await ctx.send(
            "Reassigning roles based on user levels. This may take a moment..."
        )

        with closing(open_db(XP_DB)) as conn:
            levels = dict(conn.execute("SELECT user_id, level FROM user_xp"))
        counts = {"updated": 0, "skipped": 0, "failed": 0}
        for member in ctx.guild.members:
            if member.bot:
                continue
            if member.id not in levels:
                counts["skipped"] += 1
                continue
            try:
                result = await self.check_and_assign_roles(member, levels[member.id])
                counts[result] += 1
            except Exception:
                logger.exception("Failed to sync roles for %s", member.id)
                counts["failed"] += 1

        await ctx.send(
            f"Finished! ✅ {counts['updated']} users updated, "
            f"{counts['skipped']} skipped, ❌ {counts['failed']} failed."
        )

    async def get_user_stats(self, ctx, guild=None, channel=None):
        user_id = ctx.author.id
        with open_db(XP_DB) as conn:
            c = conn.cursor()

            # Fetch current XP
            c.execute(
                "SELECT level, prestige FROM user_xp WHERE user_id = ?",
                (user_id,),
            )
            row = c.fetchone()

            if row:
                level, prestige = row
                user = ctx.author
                title = get_title_for_level(level)
                flair = get_prestige_flair(prestige)
                prestige_title = get_prestige_title(prestige)
                bold_prestige_title = (
                    f"{flair}***{prestige_title}*** " if prestige_title else ""
                )
                return f"**{user}** the level {level} ({bold_prestige_title} {title} {flair})"

    @staticmethod
    def _grant_xp(user_id, amount, now_ts):
        with closing(open_db(XP_DB)) as conn, conn:
            c = conn.cursor()

            # BEGIN IMMEDIATE takes the write lock up front, so concurrent
            # grants serialize: the second one re-reads the fresh
            # last_message_ts and sees the cooldown. The old check-then-write
            # was a TOCTOU race (two near-simultaneous events both passed).
            c.execute("BEGIN IMMEDIATE")

            # Fetch current XP
            c.execute(
                "SELECT xp, level, last_message_ts, prestige FROM user_xp WHERE user_id = ?",
                (user_id,),
            )
            row = c.fetchone()

            if row:
                xp, level, last_ts, prestige = row
                if last_ts and (now_ts - last_ts) < XP_COOLDOWN_SECONDS:
                    return 0, level, level
                # prestige bonus (round-half-up so small grants keep their bonus)
                bonus_mult = 1 + (prestige * 0.10)
                amount = int(amount * bonus_mult + 0.5)

                xp += amount
                old_level = level
                new_level = level
                while xp >= LEVEL_THRESHOLDS(new_level):
                    new_level += 1

                c.execute(
                    """
                    UPDATE user_xp SET xp = ?, level = ?, last_message_ts = ?
                    WHERE user_id = ?
                """,
                    (xp, new_level, now_ts, user_id),
                )

                return amount, old_level, new_level
            else:
                xp = amount
                level = 1
                while xp >= LEVEL_THRESHOLDS(level):
                    level += 1

                c.execute(
                    """
                    INSERT INTO user_xp (user_id, xp, level, last_message_ts)
                    VALUES (?, ?, ?, ?)
                """,
                    (user_id, xp, level, now_ts),
                )

                return amount, level, level

    async def add_xp(self, user_id, amount, guild=None, channel=None):
        """Grant XP. Returns the amount actually granted (0 if cooled down)."""
        amount, old_level, new_level = await _writer.run(self._grant_xp, user_id, amount, get_current_timestamp())
        if new_level > old_level and guild:
            member = guild.get_member(user_id)
            if member is None:
                try:
                    member = await guild.fetch_member(user_id)
                except discord.NotFound:
                    logger.warning(
                        f"Member {user_id} not found in guild {guild.name}"
                    )
                    return amount
            await self.check_and_assign_roles(member, new_level)
            channel = configured_channel(self.bot)
            if not channel:
                channel = member.guild.system_channel
            old_title = get_title_for_level(old_level)
            new_title = get_title_for_level(new_level)
            # only show title if it changed
            title_changed = old_title != new_title
            await send_fancy_levelup(
                channel,
                member,
                new_level,
                new_title if title_changed else None,
                next_title=get_title_for_level(new_level + 1),
            )
        return amount

    @commands.Cog.listener()
    async def on_message(self, message):
        if message.author.bot or not in_configured_guild(message.guild):
            return
        await self.add_xp(
            message.author.id, 10, guild=message.guild, channel=message.channel
        )

    @commands.Cog.listener()
    async def on_reaction_add(self, reaction, user):
        if user.bot or not in_configured_guild(reaction.message.guild):
            return
        await self.add_xp(
            user.id, 5, guild=reaction.message.guild, channel=reaction.message.channel
        )

    @commands.command(name="profile")
    async def profile(self, ctx, user: discord.User = None):
        """Displays the users profile"""
        user = user or ctx.author
        with open_db(XP_DB) as conn:
            c = conn.cursor()
            c.execute(
                "SELECT xp, level, prestige FROM user_xp WHERE user_id = ?", (user.id,)
            )
            row = c.fetchone()

        if not row:
            await ctx.send(f"{user.display_name} hasn't earned any XP yet!")
            return

        xp, level, prestige = row
        next_level_xp = LEVEL_THRESHOLDS(level)
        title = get_title_for_level(level)
        flair = get_prestige_flair(prestige)
        prestige_title = get_prestige_title(prestige)
        bold_prestige_title = (
            f"{flair}***{prestige_title}*** " if prestige_title else ""
        )
        xp_bar, percent = create_progress_bar(xp, next_level_xp)

        color = (
            discord.Color.gold()
            if level >= 40
            else discord.Color.blurple() if level >= 20 else discord.Color.greyple()
        )

        embed = discord.Embed(
            title=f"✨ {user.display_name}'s Adventurer Profile",
            color=color,
        )
        embed.add_field(name="Level", value=f"{level}", inline=True)
        embed.add_field(name="XP", value=f"{xp} / {next_level_xp}", inline=True)
        embed.add_field(name="Progress", value=f"{xp_bar} {percent}%", inline=False)
        embed.add_field(
            name="Title", value=f"{bold_prestige_title}**{title}**{flair}", inline=True
        )
        embed.add_field(name="Prestige", value=f"{prestige}", inline=True)
        embed.add_field(
            name="Next Level In", value=f"{next_level_xp - xp} XP", inline=True
        )
        embed.set_thumbnail(
            url=user.avatar.url if user.avatar else user.default_avatar.url
        )
        embed.set_footer(text="Earn XP by chatting and reacting!")

        await ctx.send(embed=embed)

    @commands.command(name="rank")
    async def rank(self, ctx, user: discord.User = None):
        """Shows the rank of the user"""
        user = user or ctx.author
        with open_db(XP_DB) as conn:
            c = conn.cursor()
            c.execute("SELECT user_id, xp, prestige FROM user_xp ORDER BY xp DESC")
            rows = c.fetchall()

        user_ids = [row[0] for row in rows]
        prestige_lookup = {row[0]: row[2] for row in rows}

        if user.id not in user_ids:
            await ctx.send(f"{user.display_name} hasn't earned any XP yet!")
            return

        rank = user_ids.index(user.id) + 1
        prestige = prestige_lookup.get(user.id, 0)
        flair = get_prestige_flair(prestige)
        total_xp = sum(row[1] for row in rows)
        user_xp = rows[rank - 1][1]
        share = (user_xp / total_xp * 100) if total_xp else 0.0

        medals = {1: "🥇", 2: "🥈", 3: "🥉"}
        medal = medals.get(rank, "🎖️")

        await ctx.send(
            f"{medal} {user.display_name} {flair} is ranked **#{rank}** out of "
            f"{len(user_ids)} adventurers! ({share:.1f}% of server XP)"
        )

    @commands.command(name="leaderboard", aliases=["lb"])
    async def leaderboard(self, ctx, page: int = 1):
        """Show the level leaderboard (10 adventurers per page)."""
        with open_db(XP_DB) as conn:
            total_users, total_xp = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(xp), 0) FROM user_xp"
            ).fetchone()

        if not total_users:
            await ctx.send("No adventurers found on the leaderboard yet!")
            return

        total_pages = max(
            1,
            (total_users + LEADERBOARD_PAGE_SIZE - 1) // LEADERBOARD_PAGE_SIZE,
        )
        page = max(1, min(int(page), total_pages))

        async def render(index):
            offset = index * LEADERBOARD_PAGE_SIZE
            with open_db(XP_DB) as conn:
                rows = conn.execute(
                    "SELECT user_id, xp, level, prestige FROM user_xp "
                    "ORDER BY xp DESC, user_id ASC LIMIT ? OFFSET ?",
                    (LEADERBOARD_PAGE_SIZE, offset),
                ).fetchall()

            medals = ["🥇", "🥈", "🥉"]
            lines = []
            for local_idx, (user_id, xp, level, prestige) in enumerate(rows):
                rank = offset + local_idx + 1
                # Cache-first, API-on-miss, but only for this page's rows.
                member = ctx.guild.get_member(user_id) if ctx.guild else None
                if member is not None:
                    display_name = member.display_name
                else:
                    display_name = "Unknown user"
                    fetch_user = getattr(self.bot, "fetch_user", None)
                    if callable(fetch_user):
                        try:
                            user = await fetch_user(user_id)
                            display_name = user.display_name
                        except (discord.NotFound, discord.HTTPException):
                            display_name = "Unknown user"
                title = get_title_for_level(level)
                flair = get_prestige_flair(prestige)
                prestige_title = get_prestige_title(prestige)
                bold_prestige_title = (
                    f"{flair}***{prestige_title}*** " if prestige_title else ""
                )
                medal = medals[rank - 1] if rank <= 3 else "🎖️"
                share = (xp / total_xp * 100) if total_xp else 0.0
                lines.append(
                    f"{medal} **{rank}. {display_name}** — Level {level} "
                    f"({bold_prestige_title}{title}{flair}) — {xp} XP "
                    f"({share:.1f}% of server XP)"
                )

            embed = discord.Embed(
                title="🏆 Server Leaderboard",
                description="\n".join(lines),
                color=discord.Color.blue(),
            )
            embed.set_footer(
                text=(
                    "Top adventurers based on total XP! "
                    f"• Page {index + 1}/{total_pages}"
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

    @commands.command(name="prestige")
    @commands.guild_only()
    async def prestige(self, ctx):
        """Allows a user to prestige if they meet the requirements. (level50)"""
        user_id = ctx.author.id
        guild = ctx.guild
        member = guild.get_member(user_id)
        with open_db(XP_DB) as conn:
            c = conn.cursor()
            c.execute(
                "SELECT xp, level, prestige FROM user_xp WHERE user_id = ?", (user_id,)
            )
            row = c.fetchone()

        if not row:
            await ctx.send(
                "You haven't started your journey yet! Keep chatting to earn XP."
            )
            return

        xp, level, prestige = row

        if level < 50:
            await ctx.send(
                f"You must be at least **Level 50** to prestige! (You are Level {level})"
            )
            return

        confirm_message = await ctx.send(
            f"⚡ {ctx.author.mention}, are you sure you want to **Prestige**?\n"
            f"✨ You will reset to **Level 1**, but gain a **+10% XP boost** permanently!\n"
            f"Type `yes` to confirm or react ✅ within 30 seconds."
        )

        def check(m):
            return (
                m.author == ctx.author
                and m.channel == ctx.channel
                and m.content.lower() == "yes"
            )

        def reaction_check(reaction, user):
            return (
                user == ctx.author
                and reaction.message.id == confirm_message.id
                and str(reaction.emoji) == "✅"
            )

        try:
            await confirm_message.add_reaction("✅")
        except discord.Forbidden:
            pass  # if bot can't react, oh well

        done, pending = await asyncio.wait(
            [
                asyncio.create_task(self.bot.wait_for("message", check=check)),
                asyncio.create_task(
                    self.bot.wait_for("reaction_add", check=reaction_check)
                ),
            ],
            timeout=30.0,
            return_when=asyncio.FIRST_COMPLETED,
        )
        # Cancel the losing/timeout waiters — they hold event-listener tasks
        # (and a registered wait_for) until an unrelated matching event
        # arrives, possibly hours later.
        for t in pending:
            t.cancel()

        if not done:
            await ctx.send("❌ Prestige cancelled (timeout).")
            return

        # A single "yes" can satisfy more than one pending confirmation.
        # Only the prompt that still matches the player's progress can reset it.
        with open_db(XP_DB) as conn:
            c = conn.cursor()
            c.execute(
                """
                UPDATE user_xp
                SET xp = 0, level = 1, prestige = prestige + 1
                WHERE user_id = ? AND level >= 50 AND prestige = ?
                """,
                (user_id, prestige),
            )
            if c.rowcount == 0:
                return

        new_prestige = prestige + 1
        await self.check_and_assign_roles(member, 0)

        prestige_role = guild.get_role(PRESTIGE_ROLE_ID)
        # add the user to the prestige role
        if prestige_role:
            try:
                await member.add_roles(prestige_role)
            except (discord.Forbidden, discord.HTTPException) as e:
                logger.error(
                    f"Failed to assign prestige role to {member.display_name}: {e}"
                )

        embed = discord.Embed(
            title="🌟 Prestige Achieved!",
            description=(
                f"🎉 {ctx.author.mention} has prestiged to **Prestige {new_prestige}**!\n\n"
                "You are reborn stronger and faster! 💥\n"
                f"XP Boost: **+{new_prestige * 10}%**"
            ),
            color=discord.Color.gold(),
        )
        embed.set_thumbnail(
            url=(
                ctx.author.avatar.url
                if ctx.author.avatar
                else ctx.author.default_avatar.url
            )
        )
        embed.set_footer(text="The journey begins anew...")

        await ctx.send(embed=embed)


def get_title_for_level(level):
    titles = [
        (0, "Wanderer"),
        (5, "Noob"),
        (10, "Scrub"),
        (15, "Squire"),
        (20, "Knight"),
        (25, "Spellblade"),
        (30, "Berzerker"),
        (35, "Paladin"),
        (40, "Archmage"),
        (45, "Dragonlord"),
        (50, "Einherjar"),
    ]
    for lvl, title in reversed(titles):
        if level >= lvl:
            return title
    return "Wanderer"


def get_prestige_flair(prestige):
    if prestige == 0:
        return ""
    elif prestige < 3:
        return "⭐" * prestige
    elif prestige < 6:
        return "🔥" * (prestige // 2)
    else:
        return "🌌"  # Ultra prestige


def get_prestige_title(prestige: int) -> str:
    prestige_titles = {
        0: None,
        1: "Ascendant",
        2: "Voidborn",
        3: "Eternal",
        4: "Mythic",
        5: "Celestial",
        6: "Abyssal",
        7: "Dragonheart",
        8: "Divine",
        9: "Legend",
        10: "Transcendent",
        11: "Sovereign",
        12: "Architect",
        13: "Immortal",
        14: "Chronomancer",
        15: "Apotheosis",
        16: "Godslayer",
    }
    if prestige > 16:
        return "Legendary"
    return prestige_titles.get(prestige, "Unknown")


def create_progress_bar(current, total, length=10, filled_emoji="🟦", empty_emoji="⬜"):
    progress = current / total
    filled_blocks = int(progress * length)
    empty_blocks = length - filled_blocks
    return filled_emoji * filled_blocks + empty_emoji * empty_blocks, int(
        progress * 100
    )
