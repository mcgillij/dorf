"""Discord moderation commands with persistent warnings and audit embeds.

Warnings live in ``moderation.db`` (override with the ``MODERATION_DB``
environment variable). The database uses the shared migration ledger from
``bot.migrations`` so backups and checksum validation apply to this schema too.

Commands are restricted to the configured guild through :class:`GuildCog`.
Discord permission decorators gate who may call each command, and runtime
checks reject self-targets, bots, the server owner and members whose highest
role is equal to or above the moderator's (or the bot's, for actions Discord
performs). Every successful action posts an audit embed to the invoking
channel without pinging anyone.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands

from bot.guild_scope import GuildCog
from bot.migrations import Migration, apply_migrations
from bot.slash import (
    MODERATION_DURATIONS,
    filter_choices,
    maybe_defer,
    respond_autocomplete,
)
from bot.utilities import split_message

logger = logging.getLogger(__name__)

MODERATION_DB_NAME = "moderation.db"
DEFAULT_MODERATION_DB = Path(__file__).resolve().parents[1] / MODERATION_DB_NAME
MODERATION_DB = DEFAULT_MODERATION_DB

TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
UTC = timezone.utc

MAX_REASON_LENGTH = 500
MAX_WARNINGS_LIST = 20
MAX_PURGE = 100
MAX_TIMEOUT_DAYS = 28
MAX_TIMEOUT_SECONDS = MAX_TIMEOUT_DAYS * 24 * 60 * 60

DURATION_HINT = "Use a duration like `10m`, `1h`, or `1d`."
_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
_DURATION_TOKEN = re.compile(r"(\d+)\s*([smhd])", re.IGNORECASE)
_USER_MENTION = re.compile(r"<@([!&]?\d+)>")
_CHANNEL_MENTION = re.compile(r"<#(\d+)>")

MODERATION_MIGRATIONS = (
    Migration(
        1,
        "create_moderation_warnings",
        sql="""
            CREATE TABLE IF NOT EXISTS warnings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                moderator_id INTEGER NOT NULL,
                reason TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_warnings_guild_user
            ON warnings(guild_id, user_id, id)
        """,
    ),
)


class ModerationCommandError(ValueError):
    """User-facing validation failure for a moderation action."""


@dataclass(frozen=True)
class WarningRecord:
    """One persisted warning row."""

    id: int
    guild_id: int
    user_id: int
    moderator_id: int
    reason: str
    created_at: str


# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------


def resolve_db_path(db_path=None) -> str:
    """Resolve the active moderation database path (argument, env, default)."""
    if db_path is not None:
        return str(db_path)
    env_path = os.getenv("MODERATION_DB", "").strip()
    if env_path:
        return env_path
    return str(MODERATION_DB)


def _connect(db_path=None) -> sqlite3.Connection:
    # Lazy import avoids a cycle when bot.db registers MODERATION_MIGRATIONS.
    from bot.db import open_db

    path = resolve_db_path(db_path)
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = open_db(path)
    conn.row_factory = sqlite3.Row
    try:
        apply_migrations(
            conn,
            MODERATION_MIGRATIONS,
            MODERATION_DB_NAME,
            path=path,
        )
    except Exception:
        conn.close()
        raise
    return conn


def init_moderation_db(db_path=None) -> None:
    """Create or migrate the moderation database."""
    with closing(_connect(db_path)):
        pass


def _as_int(value, default=None):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _format_db_time(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).replace(microsecond=0).strftime(TIME_FORMAT)


def clean_reason(reason, *, default: str = "") -> str:
    """Normalize and bound a moderator-supplied reason."""
    text = " ".join(str(reason or "").split())
    if len(text) > MAX_REASON_LENGTH:
        text = text[: MAX_REASON_LENGTH - 1].rstrip() + "…"
    return text or default


def add_warning(
    guild_id,
    user_id,
    moderator_id,
    reason,
    *,
    now: datetime | None = None,
    db_path=None,
) -> WarningRecord:
    """Persist a warning and return the stored row."""
    gid = _as_int(guild_id)
    uid = _as_int(user_id)
    mid = _as_int(moderator_id)
    if gid is None or uid is None or mid is None:
        raise ModerationCommandError("Warning requires valid guild, user and moderator IDs.")
    text = clean_reason(reason, default="No reason provided")
    created_at = _format_db_time(now or datetime.now(UTC))
    with closing(_connect(db_path)) as conn:
        cursor = conn.execute(
            """INSERT INTO warnings
               (guild_id, user_id, moderator_id, reason, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (gid, uid, mid, text, created_at),
        )
        warning_id = cursor.lastrowid
        row = conn.execute(
            "SELECT * FROM warnings WHERE id = ?", (warning_id,)
        ).fetchone()
        conn.commit()
    return _row_to_warning(row)


def _row_to_warning(row) -> WarningRecord:
    return WarningRecord(
        id=_as_int(row["id"], 0),
        guild_id=_as_int(row["guild_id"], 0),
        user_id=_as_int(row["user_id"], 0),
        moderator_id=_as_int(row["moderator_id"], 0),
        reason=str(row["reason"] or ""),
        created_at=str(row["created_at"] or ""),
    )


def list_warnings(
    guild_id,
    user_id=None,
    *,
    limit: int = MAX_WARNINGS_LIST,
    db_path=None,
) -> list[WarningRecord]:
    """Return up to ``limit`` recent warnings, oldest first."""
    gid = _as_int(guild_id)
    if gid is None:
        return []
    limit = max(1, min(int(limit or MAX_WARNINGS_LIST), MAX_WARNINGS_LIST))
    clauses = ["guild_id = ?"]
    params: list[object] = [gid]
    if user_id is not None:
        uid = _as_int(user_id)
        if uid is None:
            return []
        clauses.append("user_id = ?")
        params.append(uid)
    where = " AND ".join(clauses)
    with closing(_connect(db_path)) as conn:
        rows = conn.execute(
            f"SELECT * FROM warnings WHERE {where} ORDER BY id DESC LIMIT ?",
            (*params, limit),
        ).fetchall()
    return [_row_to_warning(row) for row in reversed(rows)]


def count_warnings(guild_id, user_id=None, *, db_path=None) -> int:
    """Count warnings in one guild, optionally for one user."""
    gid = _as_int(guild_id)
    if gid is None:
        return 0
    clauses = ["guild_id = ?"]
    params: list[object] = [gid]
    if user_id is not None:
        uid = _as_int(user_id)
        if uid is None:
            return 0
        clauses.append("user_id = ?")
        params.append(uid)
    with closing(_connect(db_path)) as conn:
        row = conn.execute(
            f"SELECT COUNT(*) FROM warnings WHERE {' AND '.join(clauses)}",
            tuple(params),
        ).fetchone()
    return int(row[0]) if row else 0


def delete_warning(guild_id, warning_id, *, db_path=None) -> bool:
    """Delete one warning scoped to a guild. Returns True when a row was removed."""
    gid = _as_int(guild_id)
    wid = _as_int(warning_id)
    if gid is None or wid is None or wid <= 0:
        return False
    with closing(_connect(db_path)) as conn:
        cursor = conn.execute(
            "DELETE FROM warnings WHERE id = ? AND guild_id = ?", (wid, gid)
        )
        conn.commit()
        return bool(cursor.rowcount and cursor.rowcount > 0)


def clear_warnings(guild_id, user_id, *, db_path=None) -> int:
    """Delete every warning for a user in a guild. Returns rows removed."""
    gid = _as_int(guild_id)
    uid = _as_int(user_id)
    if gid is None or uid is None:
        return 0
    with closing(_connect(db_path)) as conn:
        cursor = conn.execute(
            "DELETE FROM warnings WHERE guild_id = ? AND user_id = ?", (gid, uid)
        )
        conn.commit()
        return int(cursor.rowcount) if cursor.rowcount and cursor.rowcount > 0 else 0


# ---------------------------------------------------------------------------
# Parsing/formatting helpers
# ---------------------------------------------------------------------------


def parse_duration(text) -> int:
    """Parse a timeout duration such as ``10m``, ``1h30m`` or ``1d`` into seconds."""
    raw = str(text or "").strip()
    if not raw:
        raise ModerationCommandError(f"Missing duration. {DURATION_HINT}")
    total = 0
    count = 0
    pos = 0
    for match in _DURATION_TOKEN.finditer(raw):
        gap = raw[pos : match.start()]
        if gap.strip():
            raise ModerationCommandError(
                f"Could not understand that duration. {DURATION_HINT}"
            )
        total += int(match.group(1)) * _UNITS[match.group(2).lower()]
        count += 1
        pos = match.end()
    tail = raw[pos:]
    if count == 0 or tail.strip():
        raise ModerationCommandError(
            f"Could not understand that duration. {DURATION_HINT}"
        )
    if total < 1:
        raise ModerationCommandError("Duration must be at least 1 second.")
    if total > MAX_TIMEOUT_SECONDS:
        raise ModerationCommandError(
            f"Duration is too long; Discord timeouts cap at {MAX_TIMEOUT_DAYS} days."
        )
    return total


def format_duration(seconds: int) -> str:
    """Format seconds as a compact duration label such as ``1h 30m``."""
    remaining = max(0, int(seconds or 0))
    parts = []
    for suffix, unit in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        if remaining >= unit:
            amount, remaining = divmod(remaining, unit)
            parts.append(f"{amount}{suffix}")
    return " ".join(parts) or "0s"


def _prefix(ctx) -> str:
    return getattr(ctx, "prefix", None) or "!"


def _escape_mentions(text: str) -> str:
    """Defang every mention form, including short synthetic IDs."""
    text = discord.utils.escape_mentions(text)
    text = _USER_MENTION.sub("<@\u200b\\1>", text)
    return _CHANNEL_MENTION.sub("<#\u200b\\1>", text)


def _safe_text(value, limit: int = MAX_REASON_LENGTH) -> str:
    """Escape mentions and bound text for embeds, DMs and warning lists."""
    text = _escape_mentions(str(value or ""))
    if len(text) > limit:
        text = text[: max(0, limit - 1)].rstrip() + "…"
    return text


def _display_name(member) -> str:
    return (
        getattr(member, "display_name", None)
        or getattr(member, "name", None)
        or str(member)
    )


def _member_label(member) -> str:
    name = _safe_text(_display_name(member), 80)
    ident = getattr(member, "id", None)
    return f"{name} (ID {ident})" if ident is not None else name


def _top_role_position(member) -> int | None:
    top = getattr(member, "top_role", None)
    if top is not None:
        position = getattr(top, "position", None)
        if isinstance(position, int):
            return position
    roles = getattr(member, "roles", None) or ()
    positions = []
    for role in roles:
        position = getattr(role, "position", None)
        if isinstance(position, int):
            positions.append(position)
    return max(positions) if positions else None


def _guild_owner_id(guild) -> int | None:
    return _as_int(getattr(guild, "owner_id", None))


def _build_audit_embed(
    action: str,
    *,
    target: str,
    moderator,
    reason: str,
    extra: dict[str, str] | None = None,
    color: discord.Color | None = None,
    now: datetime | None = None,
) -> discord.Embed:
    timestamp = now or datetime.now(UTC)
    embed = discord.Embed(
        title=f"Moderation: {action}",
        color=color or discord.Color.orange(),
        timestamp=timestamp,
    )
    embed.add_field(name="Action", value=_safe_text(action, 100), inline=True)
    embed.add_field(name="Target", value=_safe_text(target, 256), inline=True)
    embed.add_field(name="Moderator", value=_member_label(moderator), inline=True)
    embed.add_field(
        name="Reason",
        value=_safe_text(reason or "No reason provided", MAX_REASON_LENGTH),
        inline=False,
    )
    for name, value in (extra or {}).items():
        embed.add_field(
            name=_safe_text(name, 256),
            value=_safe_text(value, 1024) or "-",
            inline=True,
        )
    embed.add_field(
        name="Timestamp",
        value=timestamp.strftime("%Y-%m-%d %H:%M:%S UTC"),
        inline=False,
    )
    return embed


# ---------------------------------------------------------------------------
# Confirmation view
# ---------------------------------------------------------------------------


class BanConfirmView(discord.ui.View):
    """Two-button confirmation prompt for ban, restricted to the invoker."""

    def __init__(self, cog: "ModerationCog", ctx, member, reason: str):
        super().__init__(timeout=60)
        self.cog = cog
        self.ctx = ctx
        self.member = member
        self.reason = reason
        self.message = None
        self._finished = False

    async def interaction_check(self, interaction) -> bool:
        theirs = getattr(getattr(interaction, "user", None), "id", None)
        mine = getattr(getattr(self.ctx, "author", None), "id", None)
        if theirs is not None and mine is not None and theirs != mine:
            await interaction.response.send_message(
                "Only the person who requested this ban can confirm it.",
                ephemeral=True,
            )
            return False
        return True

    def _disable_buttons(self) -> None:
        for child in self.children:
            child.disabled = True

    async def on_timeout(self) -> None:
        self._disable_buttons()
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except Exception as exc:
                logger.warning(
                    "moderation.ban_timeout_edit_failed error=%s", type(exc).__name__
                )

    @discord.ui.button(label="Confirm Ban", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        if self._finished:
            return
        self._finished = True
        self._disable_buttons()
        text = await self.cog._execute_ban(self.ctx, self.member, self.reason)
        await interaction.response.edit_message(content=text, view=self)
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        if self._finished:
            return
        self._finished = True
        self._disable_buttons()
        await interaction.response.edit_message(content="Ban cancelled.", view=self)
        self.stop()


# ---------------------------------------------------------------------------
# Cog
# ---------------------------------------------------------------------------


class ModerationCog(GuildCog):
    """Moderation commands: warn, timeout, kick, purge, ban and warning logs."""

    def __init__(self, bot, db_path=None):
        self.bot = bot
        self.db_path = db_path
        init_moderation_db(self.db_path)

    @staticmethod
    def _validate_target(ctx, member, *, check_bot_role: bool = False) -> str | None:
        """Return a friendly error when ``member`` may not be moderated."""
        guild = getattr(ctx, "guild", None)
        actor = getattr(ctx, "author", None)
        if guild is None:
            return "That command only works in a server."
        if member is None:
            return "Please mention a member to moderate."
        actor_id = getattr(actor, "id", None)
        target_id = getattr(member, "id", None)
        if actor_id is not None and target_id is not None and actor_id == target_id:
            return "You can't moderate yourself."
        if getattr(member, "bot", False):
            return "Bots can't be targeted by moderation commands."
        target_guild = getattr(member, "guild", None)
        if (
            target_guild is not None
            and getattr(guild, "id", None) is not None
            and getattr(target_guild, "id", None) != getattr(guild, "id", None)
        ):
            return "That member is not in this server."
        owner_id = _guild_owner_id(guild)
        if owner_id is not None and target_id == owner_id:
            return "You can't moderate the server owner."
        actor_is_owner = owner_id is not None and actor_id == owner_id
        if not actor_is_owner:
            actor_pos = _top_role_position(actor)
            target_pos = _top_role_position(member)
            if (
                actor_pos is not None
                and target_pos is not None
                and target_pos >= actor_pos
            ):
                return "You can't moderate a member with an equal or higher role."
        if check_bot_role:
            me = getattr(guild, "me", None)
            if me is not None:
                bot_pos = _top_role_position(me)
                target_pos = _top_role_position(member)
                if (
                    bot_pos is not None
                    and target_pos is not None
                    and target_pos >= bot_pos
                ):
                    return "I don't have a high enough role to moderate that member."
        return None

    async def _notify_member(self, member, text: str) -> bool:
        send = getattr(member, "send", None)
        if not callable(send):
            return False
        try:
            await send(text)
            return True
        except Exception as exc:
            logger.warning("moderation.dm_failed error=%s", type(exc).__name__)
            return False

    async def _send_audit(self, ctx, embed: discord.Embed) -> None:
        try:
            await ctx.send(
                embed=embed,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except Exception as exc:
            logger.warning("moderation.audit_send_failed error=%s", type(exc).__name__)

    @staticmethod
    def _guild_name(guild) -> str:
        return _safe_text(getattr(guild, "name", None) or "this server", 80)

    # -- warnings ----------------------------------------------------------

    @commands.hybrid_command(
        name="warn",
        description="Warn a member, record the warning and DM them the reason.",
    )
    @app_commands.describe(member="member to warn", reason="warning reason")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    async def warn(self, ctx, member: discord.Member, *, reason: str = ""):
        """Warn a member, record the warning and DM them the reason.
        Usage: `warn <member> <reason>`
        Example: `warn @Alex spamming links`"""
        await maybe_defer(ctx)
        error = self._validate_target(ctx, member)
        if error:
            await ctx.send(error)
            return
        cleaned = clean_reason(reason, default="No reason provided")
        try:
            warning = await asyncio.to_thread(
                add_warning,
                ctx.guild.id,
                member.id,
                ctx.author.id,
                cleaned,
                db_path=self.db_path,
            )
        except Exception as exc:
            logger.warning("moderation.warn_save_failed error=%s", type(exc).__name__)
            await ctx.send("Could not save that warning right now.")
            return
        dm_text = (
            f"⚠️ You were warned in **{self._guild_name(ctx.guild)}**.\n"
            f"Reason: {_safe_text(cleaned, MAX_REASON_LENGTH)}"
        )
        dm_ok = await self._notify_member(member, dm_text)
        extra = {"Warning ID": f"#{warning.id}"}
        if not dm_ok:
            extra["DM"] = "Not delivered (DMs may be closed)"
        embed = _build_audit_embed(
            "Warn",
            target=_member_label(member),
            moderator=ctx.author,
            reason=cleaned,
            extra=extra,
        )
        await self._send_audit(ctx, embed)

    @commands.hybrid_command(
        name="warnings",
        aliases=["warns"],
        description="List warnings for a member, or recent warnings in this server.",
    )
    @app_commands.describe(member="optional member to filter warnings")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    async def warnings(self, ctx, member: discord.Member = None):
        """List warnings for a member, or recent warnings in this server.
        Usage: `warnings [member]`
        Example: `warnings @Alex` (or `warns`)."""
        await maybe_defer(ctx)
        if member is not None:
            target_guild = getattr(member, "guild", None)
            if (
                target_guild is not None
                and getattr(ctx.guild, "id", None) is not None
                and getattr(target_guild, "id", None) != getattr(ctx.guild, "id", None)
            ):
                await ctx.send("That member is not in this server.")
                return
        user_id = getattr(member, "id", None) if member is not None else None
        try:
            total = await asyncio.to_thread(
                count_warnings,
                ctx.guild.id,
                user_id,
                db_path=self.db_path,
            )
            rows = await asyncio.to_thread(
                list_warnings,
                ctx.guild.id,
                user_id,
                limit=MAX_WARNINGS_LIST,
                db_path=self.db_path,
            )
        except Exception as exc:
            logger.warning(
                "moderation.warnings_list_failed error=%s", type(exc).__name__
            )
            await ctx.send("Could not load warnings right now.")
            return
        if not rows:
            if member is not None:
                await ctx.send(f"No warnings for {_member_label(member)}.")
            else:
                await ctx.send("No warnings in this server.")
            return
        if member is not None:
            header = (
                f"**Warnings for {_member_label(member)}** — "
                f"{total} total, showing {len(rows)}:"
            )
        else:
            header = (
                f"**Warnings in this server** — "
                f"{total} total, showing {len(rows)}:"
            )
        lines = [header]
        for warning in rows:
            lines.append(
                f"#{warning.id} | <@{warning.user_id}> | "
                f"by <@{warning.moderator_id}> | {warning.created_at} UTC | "
                f"{_safe_text(warning.reason, 200)}"
            )
        for chunk in split_message("\n".join(lines)):
            await ctx.send(
                chunk,
                allowed_mentions=discord.AllowedMentions.none(),
            )

    @commands.hybrid_command(
        name="delwarn",
        aliases=["unwarn"],
        description="Delete one warning by ID (Manage Server).",
    )
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def delwarn(self, ctx, warning_id: int):
        """Delete one warning by ID (Manage Server).
        Usage: `delwarn <warning_id>`
        Example: `delwarn 12`"""
        await maybe_defer(ctx)
        if warning_id <= 0:
            await ctx.send(f"Usage: `{_prefix(ctx)}delwarn <warning_id>`")
            return
        try:
            deleted = await asyncio.to_thread(
                delete_warning,
                ctx.guild.id,
                warning_id,
                db_path=self.db_path,
            )
        except Exception as exc:
            logger.warning(
                "moderation.warn_delete_failed error=%s", type(exc).__name__
            )
            await ctx.send("Could not delete that warning right now.")
            return
        if not deleted:
            await ctx.send(f"No warning with ID #{warning_id} in this server.")
            return
        embed = _build_audit_embed(
            "Delete warning",
            target=f"Warning #{warning_id}",
            moderator=ctx.author,
            reason=f"Deleted warning #{warning_id}",
        )
        await self._send_audit(ctx, embed)

    @commands.hybrid_command(
        name="clearwarnings",
        aliases=["clearwarns"],
        description="Delete every warning for a member (Manage Server).",
    )
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def clearwarnings(self, ctx, member: discord.Member):
        """Delete every warning for a member (Manage Server).
        Usage: `clearwarnings <member>`
        Example: `clearwarnings @Alex`"""
        await maybe_defer(ctx)
        if member is None:
            await ctx.send(f"Usage: `{_prefix(ctx)}clearwarnings <member>`")
            return
        target_guild = getattr(member, "guild", None)
        if (
            target_guild is not None
            and getattr(ctx.guild, "id", None) is not None
            and getattr(target_guild, "id", None) != getattr(ctx.guild, "id", None)
        ):
            await ctx.send("That member is not in this server.")
            return
        try:
            removed = await asyncio.to_thread(
                clear_warnings,
                ctx.guild.id,
                member.id,
                db_path=self.db_path,
            )
        except Exception as exc:
            logger.warning(
                "moderation.warn_clear_failed error=%s", type(exc).__name__
            )
            await ctx.send("Could not clear warnings right now.")
            return
        if not removed:
            await ctx.send(f"No warnings to clear for {_member_label(member)}.")
            return
        embed = _build_audit_embed(
            "Clear warnings",
            target=_member_label(member),
            moderator=ctx.author,
            reason=f"Cleared {removed} warning(s)",
            extra={"Warnings cleared": str(removed)},
            color=discord.Color.red(),
        )
        await self._send_audit(ctx, embed)

    # -- timeout -----------------------------------------------------------

    @commands.hybrid_command(
        name="timeout",
        description="Time out a member for a duration up to 28 days.",
    )
    @app_commands.describe(
        member="member to time out",
        duration="duration like 10m, 1h, 1d, or 1h30m",
        reason="timeout reason",
    )
    @commands.guild_only()
    @commands.has_permissions(moderate_members=True)
    async def timeout(self, ctx, member: discord.Member, duration: str, *, reason: str = ""):
        """Time out a member for a duration up to 28 days.
        Usage: `timeout <member> <duration> [reason]`
        Examples: `timeout @Alex 10m spamming`, `timeout @Alex 1h`,
        `timeout @Alex 1d cooling off`.
        Durations use `s`, `m`, `h`, `d` and may combine (e.g. `1h30m`)."""
        await maybe_defer(ctx)
        try:
            seconds = parse_duration(duration)
        except ModerationCommandError as exc:
            await ctx.send(
                f"{exc} Usage: `{_prefix(ctx)}timeout <member> <duration> [reason]`"
            )
            return
        error = self._validate_target(ctx, member, check_bot_role=True)
        if error:
            await ctx.send(error)
            return
        cleaned = clean_reason(reason, default="No reason provided")
        duration_text = format_duration(seconds)
        try:
            await member.timeout(timedelta(seconds=seconds), reason=cleaned)
        except Exception as exc:
            logger.warning(
                "moderation.timeout_failed target_id=%s error=%s",
                getattr(member, "id", None),
                type(exc).__name__,
            )
            await ctx.send("Could not time out that member right now.")
            return
        dm_text = (
            f"⏳ You have been timed out in **{self._guild_name(ctx.guild)}** "
            f"for {duration_text}.\n"
            f"Reason: {_safe_text(cleaned, MAX_REASON_LENGTH)}"
        )
        dm_ok = await self._notify_member(member, dm_text)
        extra = {"Duration": f"{duration_text} ({seconds}s)"}
        if not dm_ok:
            extra["DM"] = "Not delivered (DMs may be closed)"
        embed = _build_audit_embed(
            "Timeout",
            target=_member_label(member),
            moderator=ctx.author,
            reason=cleaned,
            extra=extra,
        )
        await self._send_audit(ctx, embed)

    # -- kick --------------------------------------------------------------

    @commands.hybrid_command(
        name="kick",
        description="Kick a member from the server.",
    )
    @app_commands.describe(member="member to kick", reason="kick reason")
    @commands.guild_only()
    @commands.has_permissions(kick_members=True)
    async def kick(self, ctx, member: discord.Member, *, reason: str = ""):
        """Kick a member from the server.
        Usage: `kick <member> [reason]`
        Example: `kick @Alex repeated rule breaks`
        Requires Kick Members and a role higher than the target."""
        await maybe_defer(ctx)
        error = self._validate_target(ctx, member, check_bot_role=True)
        if error:
            await ctx.send(error)
            return
        cleaned = clean_reason(reason, default="No reason provided")
        dm_text = (
            f"👢 You were kicked from **{self._guild_name(ctx.guild)}**.\n"
            f"Reason: {_safe_text(cleaned, MAX_REASON_LENGTH)}"
        )
        dm_ok = await self._notify_member(member, dm_text)
        try:
            await member.kick(reason=cleaned)
        except Exception as exc:
            logger.warning(
                "moderation.kick_failed target_id=%s error=%s",
                getattr(member, "id", None),
                type(exc).__name__,
            )
            await ctx.send("Could not kick that member right now.")
            return
        extra = {}
        if not dm_ok:
            extra["DM"] = "Not delivered (DMs may be closed)"
        embed = _build_audit_embed(
            "Kick",
            target=_member_label(member),
            moderator=ctx.author,
            reason=cleaned,
            extra=extra,
        )
        await self._send_audit(ctx, embed)

    # -- purge -------------------------------------------------------------

    @commands.hybrid_command(
        name="purge",
        aliases=["prune"],
        description="Delete up to 100 recent messages, optionally only from one member.",
    )
    @app_commands.describe(count="number of messages (1-100)", member="optional member filter")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    async def purge(self, ctx, count: int, member: discord.Member = None):
        """Delete up to 100 recent messages, optionally only from one member.
        Usage: `purge <count> [member]`
        Examples: `purge 20`, `purge 50 @Alex`"""
        await maybe_defer(ctx)
        prefix = _prefix(ctx)
        if count < 1 or count > MAX_PURGE:
            await ctx.send(
                f"Count must be between 1 and {MAX_PURGE}. "
                f"Usage: `{prefix}purge <count> [member]`"
            )
            return
        await maybe_defer(ctx)
        if member is not None:
            target_guild = getattr(member, "guild", None)
            if (
                target_guild is not None
                and getattr(ctx.guild, "id", None) is not None
                and getattr(target_guild, "id", None) != getattr(ctx.guild, "id", None)
            ):
                await ctx.send("That member is not in this server.")
                return
        channel = getattr(ctx, "channel", None)
        if channel is None or not callable(getattr(channel, "purge", None)):
            await ctx.send("I can't purge messages in this channel.")
            return
        member_id = getattr(member, "id", None) if member is not None else None

        def check(message):
            if member_id is None:
                return True
            author = getattr(message, "author", None)
            return getattr(author, "id", None) == member_id

        try:
            deleted = await channel.purge(
                limit=count,
                check=check,
                reason=f"Purge by {getattr(ctx.author, 'id', 'unknown')}",
            )
        except discord.NotFound as exc:
            logger.warning(
                "moderation.purge_interrupted channel_id=%s error=%s",
                getattr(channel, "id", None),
                type(exc).__name__,
            )
            await ctx.send("Some messages were already deleted before the purge finished.")
            return
        except Exception as exc:
            logger.warning(
                "moderation.purge_failed channel_id=%s error=%s",
                getattr(channel, "id", None),
                type(exc).__name__,
            )
            if isinstance(exc, discord.Forbidden):
                await ctx.send("I don't have permission to delete messages here.")
            else:
                await ctx.send("Could not purge messages right now.")
            return
        try:
            deleted_count = len(deleted) if deleted is not None else 0
        except TypeError:
            deleted_count = 0
        target_label = (
            _member_label(member)
            if member is not None
            else f"Channel {getattr(channel, 'id', '?')}"
        )
        embed = _build_audit_embed(
            "Purge",
            target=target_label,
            moderator=ctx.author,
            reason=(
                f"Messages from {_member_label(member)}"
                if member is not None
                else "No reason provided"
            ),
            extra={
                "Messages deleted": str(deleted_count),
                "Scanned": str(count),
            },
        )
        await self._send_audit(ctx, embed)

    # -- ban ---------------------------------------------------------------

    @commands.hybrid_command(
        name="ban",
        description="Ban a member after confirmation (Ban Members + Manage Server).",
    )
    @app_commands.describe(member="member to ban", reason="ban reason")
    @commands.guild_only()
    @commands.has_permissions(ban_members=True, manage_guild=True)
    async def ban(self, ctx, member: discord.Member, *, reason: str = ""):
        """Ban a member after confirmation (Ban Members + Manage Server).
        Usage: `ban <member> [reason]`
        Example: `ban @Alex repeated spam`
        The prompt has Confirm and Cancel buttons restricted to the invoker."""
        await maybe_defer(ctx)
        error = self._validate_target(ctx, member, check_bot_role=True)
        if error:
            await ctx.send(error)
            return
        cleaned = clean_reason(reason, default="No reason provided")
        view = BanConfirmView(self, ctx, member, cleaned)
        prompt = (
            f"Ban **{_safe_text(_display_name(member), 80)}** "
            f"(ID {getattr(member, 'id', '?')})? This cannot be undone.\n"
            f"Reason: {_safe_text(cleaned, 200)}"
        )
        try:
            message = await ctx.send(
                prompt,
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except Exception as exc:
            logger.warning(
                "moderation.ban_prompt_failed error=%s", type(exc).__name__
            )
            return
        view.message = message

    async def _execute_ban(self, ctx, member, reason: str) -> str:
        error = self._validate_target(ctx, member, check_bot_role=True)
        if error:
            return error
        cleaned = clean_reason(reason, default="No reason provided")
        dm_text = (
            f"🔨 You were banned from **{self._guild_name(ctx.guild)}**.\n"
            f"Reason: {_safe_text(cleaned, MAX_REASON_LENGTH)}"
        )
        dm_ok = await self._notify_member(member, dm_text)
        try:
            await member.ban(reason=cleaned)
        except Exception as exc:
            logger.warning(
                "moderation.ban_failed target_id=%s error=%s",
                getattr(member, "id", None),
                type(exc).__name__,
            )
            return "Could not ban that member right now."
        extra = {}
        if not dm_ok:
            extra["DM"] = "Not delivered (DMs may be closed)"
        embed = _build_audit_embed(
            "Ban",
            target=_member_label(member),
            moderator=ctx.author,
            reason=cleaned,
            extra=extra,
            color=discord.Color.red(),
        )
        await self._send_audit(ctx, embed)
        return (
            f"Banned **{_safe_text(_display_name(member), 80)}** "
            f"(ID {getattr(member, 'id', '?')})."
        )

    @timeout.autocomplete("duration")
    async def timeout_duration_autocomplete(self, interaction, current):
        await respond_autocomplete(
            interaction,
            filter_choices(
                [(duration, duration) for duration in MODERATION_DURATIONS], current
            ),
        )


async def setup(bot):
    await bot.add_cog(ModerationCog(bot))
    logger.info("ModerationCog loaded.")
