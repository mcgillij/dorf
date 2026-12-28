import asyncio
import io
import logging
import math
import re
import shlex
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, time as dt_time, timedelta, timezone
from threading import Lock
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import discord
import pandas as pd
from discord import app_commands
from discord.ext import commands, tasks
from matplotlib import rc_context
from matplotlib.figure import Figure

from bot import server_config
from bot.constants import EMOJI_DB, METRICS_DB
from bot.db import EventWriter, open_db
from bot.guild_scope import GuildCog, in_configured_guild
from bot.migrations import METRICS_MIGRATIONS, migrate_database
from bot.slash import (
    TIME_RANGE_CHOICES,
    filter_choices,
    maybe_defer,
    respond_autocomplete,
)

logger = logging.getLogger(__name__)
_writer = EventWriter("metrics")
_PLOT_LOCK = Lock()
_MIGRATED_PATHS: set[str] = set()
_MIGRATED_LOCK = Lock()

TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
MAX_REPORT_RANGE_DAYS = 366
MAX_REPORT_ROWS = 2000

REPORT_TYPE_CHOICES = (
    "message",
    "command",
    "reaction",
    "voice",
    "pet",
    "image",
    "llm",
)
METRIC_EVENT_KINDS = ("voice", "pet", "image", "llm")
METRIC_OUTCOMES = ("success", "failure", "cancelled", "timeout")

_KIND_RE = re.compile(r"^[a-z][a-z0-9_.:-]{0,63}$")
_TEXT_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@dataclass(frozen=True)
class ReportFilter:
    """Validated report filters with UTC query bounds derived from a timezone."""

    types: tuple[str, ...] = ()
    start_date: date | None = None
    end_date: date | None = None
    timezone_name: str = "UTC"
    start_utc: str | None = None
    end_utc: str | None = None

    def label(self) -> str:
        parts = []
        if self.types:
            parts.append("type=" + ",".join(self.types))
        if self.start_date and self.end_date:
            parts.append(
                f"{self.start_date.isoformat()}..{self.end_date.isoformat()} "
                f"({self.timezone_name})"
            )
        return ", ".join(parts)

    def conditions(self, *, type_column: str = "type", time_column: str = "timestamp"):
        clauses = []
        params = []
        if self.types:
            placeholders = ",".join("?" for _ in self.types)
            clauses.append(f"{type_column} IN ({placeholders})")
            params.extend(self.types)
        if self.start_utc is not None:
            clauses.append(f"{time_column} >= ?")
            params.append(self.start_utc)
        if self.end_utc is not None:
            clauses.append(f"{time_column} < ?")
            params.append(self.end_utc)
        return clauses, params


def _resolve_timezone(name):
    if not isinstance(name, str) or not name.strip():
        return "UTC", timezone.utc
    clean = name.strip()
    try:
        return clean, ZoneInfo(clean)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return "UTC", timezone.utc


def _parse_date(value: str, label: str) -> date:
    if not isinstance(value, str) or not _DATE_RE.fullmatch(value.strip()):
        raise ValueError(f"{label} must be YYYY-MM-DD.")
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        raise ValueError(f"{label} must be a valid date.") from None


def parse_report_filters(
    raw: str | None,
    *,
    allowed_types=REPORT_TYPE_CHOICES,
    timezone_name: str | None = None,
    now: datetime | None = None,
    default_days: int | None = None,
) -> ReportFilter:
    """Parse bounded ``type``/date filters and convert local days to UTC."""
    text = "" if raw is None else str(raw).strip()
    if len(text) > 500:
        raise ValueError("Filters are too long.")
    try:
        tokens = shlex.split(text) if text else []
    except ValueError:
        raise ValueError("Invalid filter quoting.") from None

    tz_label, tzinfo = _resolve_timezone(timezone_name)
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    today_local = current.astimezone(tzinfo).date()

    start_date = None
    end_date = None
    days = None
    types: list[str] = []
    allowed = tuple(allowed_types or ())
    allowed_set = set(allowed)

    def add_type(value: str) -> None:
        for item in str(value).split(","):
            normalized = item.strip().lower()
            if not normalized:
                continue
            if allowed and normalized not in allowed_set:
                raise ValueError(
                    "Unknown type. Use one of: " + ", ".join(allowed) + "."
                )
            if normalized not in types:
                types.append(normalized)
        if len(types) > 8:
            raise ValueError("Too many type filters.")

    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if token in ("--from", "--to", "--since", "--until", "--type", "--types", "--days"):
            if index >= len(tokens):
                raise ValueError(f"{token} needs a value.")
            key = token[2:]
            value = tokens[index]
            index += 1
        elif token.startswith("--") and "=" in token:
            key, value = token[2:].split("=", 1)
        elif "=" in token:
            key, value = token.split("=", 1)
        elif allowed and token.strip().lower() in allowed_set:
            add_type(token)
            continue
        else:
            raise ValueError(
                "Use key=value filters such as from=YYYY-MM-DD, to=YYYY-MM-DD, "
                "days=N, or type=voice."
            )
        key = key.strip().lower()
        value = value.strip()
        if key in ("from", "since"):
            start_date = _parse_date(value, "from")
        elif key in ("to", "until"):
            end_date = _parse_date(value, "to")
        elif key in ("type", "types"):
            if not value:
                raise ValueError("type needs a value.")
            add_type(value)
        elif key == "days":
            try:
                days = int(value)
            except ValueError:
                raise ValueError("days must be a whole number.") from None
            if days < 1 or days > MAX_REPORT_RANGE_DAYS:
                raise ValueError(
                    f"days must be between 1 and {MAX_REPORT_RANGE_DAYS}."
                )
        else:
            raise ValueError(f"Unknown filter: {key}.")

    if days is not None and start_date is None and end_date is None:
        start_date = today_local - timedelta(days=days - 1)
        end_date = today_local
    elif days is None and default_days and start_date is None and end_date is None:
        start_date = today_local - timedelta(days=int(default_days) - 1)
        end_date = today_local
    if start_date is not None and end_date is None:
        end_date = today_local
    if end_date is not None and start_date is None:
        start_date = end_date - timedelta(days=MAX_REPORT_RANGE_DAYS - 1)
    if start_date is not None and end_date is not None:
        if start_date > end_date:
            raise ValueError("Start date must be on or before the end date.")
        if (end_date - start_date).days + 1 > MAX_REPORT_RANGE_DAYS:
            raise ValueError(
                f"Date range must be at most {MAX_REPORT_RANGE_DAYS} days."
            )

    start_utc = end_utc = None
    if start_date is not None and end_date is not None:
        local_start = datetime.combine(
            start_date, dt_time.min, tzinfo=tzinfo
        ).astimezone(timezone.utc)
        local_end = (
            datetime.combine(end_date + timedelta(days=1), dt_time.min, tzinfo=tzinfo)
            .astimezone(timezone.utc)
        )
        start_utc = local_start.strftime(TIME_FORMAT)
        end_utc = local_end.strftime(TIME_FORMAT)
    return ReportFilter(
        types=tuple(types),
        start_date=start_date,
        end_date=end_date,
        timezone_name=tz_label,
        start_utc=start_utc,
        end_utc=end_utc,
    )


def _safe_int(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if number > 0 else None


def _safe_duration_ms(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number):
        return None
    return round(max(0.0, min(number, 24 * 60 * 60 * 1000.0)), 3)


def _safe_token(value, *, field: str, pattern=_TEXT_RE):
    if value is None:
        return None
    text = str(value).strip()
    if not text or len(text) > 64 or not pattern.fullmatch(text):
        return None
    if field == "error_type" and text.startswith("pipeline_error:"):
        text = text[:64]
    return text


def _normalize_outcome(outcome):
    text = str(outcome or "success").strip().lower()
    aliases = {
        "ok": "success",
        "failed": "failure",
        "error": "failure",
        "canceled": "cancelled",
        "timeout": "timeout",
    }
    text = aliases.get(text, text)
    return text if text in METRIC_OUTCOMES else "failure"


def _ensure_metrics_schema() -> None:
    path = str(METRICS_DB)
    if path == ":memory:" or path in _MIGRATED_PATHS:
        return
    with _MIGRATED_LOCK:
        if path in _MIGRATED_PATHS:
            return
        migrate_database(path, METRICS_MIGRATIONS, "metrics.db")
        _MIGRATED_PATHS.add(path)


def _record_event_sync(
    kind,
    name,
    outcome="success",
    duration_ms=None,
    user_id=None,
    channel_id=None,
    guild_id=None,
    source=None,
    error_type=None,
    timestamp=None,
) -> bool:
    if not isinstance(kind, str) or kind not in METRIC_EVENT_KINDS:
        return False
    if not isinstance(name, str) or not _KIND_RE.fullmatch(name):
        return False
    safe_duration = _safe_duration_ms(duration_ms)
    safe_source = _safe_token(source, field="source")
    safe_error = _safe_token(error_type, field="error_type")
    if safe_error is not None and len(safe_error) > 64:
        safe_error = safe_error[:64]
    when = timestamp
    if when is None:
        when = datetime.now(timezone.utc).strftime(TIME_FORMAT)
    elif isinstance(when, datetime):
        when = when.astimezone(timezone.utc).strftime(TIME_FORMAT)
    else:
        when = str(when)
    try:
        _ensure_metrics_schema()
        with closing(open_db(METRICS_DB)) as conn, conn:
            conn.execute(
                """
                INSERT INTO metric_events (
                    kind, name, outcome, duration_ms, user_id, channel_id,
                    guild_id, source, error_type, timestamp
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    kind,
                    name,
                    _normalize_outcome(outcome),
                    safe_duration,
                    _safe_int(user_id),
                    _safe_int(channel_id),
                    _safe_int(guild_id),
                    safe_source,
                    safe_error,
                    when,
                ),
            )
        return True
    except Exception as exc:
        logger.warning(
            "metrics.event_write_failed kind=%s name=%s error=%s",
            kind,
            name,
            type(exc).__name__,
        )
        return False


def record_event(
    kind,
    name,
    *,
    outcome="success",
    duration_ms=None,
    user_id=None,
    channel_id=None,
    guild_id=None,
    source=None,
    error_type=None,
    timestamp=None,
) -> bool:
    """Synchronously record one voice/pet/image/LLM activity event.

    Only metadata and safe identifiers are stored: prompts, answers,
    attachment bytes and raw error messages never reach this table.
    """
    return _record_event_sync(
        kind,
        name,
        outcome,
        duration_ms,
        user_id,
        channel_id,
        guild_id,
        source,
        error_type,
        timestamp,
    )


async def record_event_async(
    kind,
    name,
    *,
    outcome="success",
    duration_ms=None,
    user_id=None,
    channel_id=None,
    guild_id=None,
    source=None,
    error_type=None,
) -> bool:
    """Write an activity event off the event loop using the ordered writer."""
    try:
        return await _writer.run(
            _record_event_sync,
            kind,
            name,
            outcome,
            duration_ms,
            user_id,
            channel_id,
            guild_id,
            source,
            error_type,
            None,
        )
    except Exception as exc:
        logger.warning(
            "metrics.event_write_failed kind=%s name=%s error=%s",
            kind,
            name,
            type(exc).__name__,
        )
        return False


def _user_timezone_name(ctx) -> str:
    author = getattr(ctx, "author", None)
    user_id = getattr(author, "id", None)
    if user_id is None:
        return "UTC"
    try:
        from bot import preferences

        prefs = preferences.get_preferences(user_id)
        return prefs.timezone or "UTC"
    except Exception:
        return "UTC"


def _hidden_user_ids(ctx):
    guild_id = getattr(getattr(ctx, "guild", None), "id", None)
    if guild_id is None:
        return frozenset()
    return server_config.hidden_user_ids(guild_id)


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

    def ensure_tables(self):
        migrate_database(METRICS_DB, METRICS_MIGRATIONS, "metrics.db")
        _MIGRATED_PATHS.add(str(METRICS_DB))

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
            guild_id = message.guild.id
            if not server_config.is_feature_enabled(guild_id, "metrics"):
                return
            channel = getattr(message, "channel", None)
            if server_config.is_feature_ignored(guild_id, channel, "metrics"):
                return
            if server_config.is_user_opted_out(message.author.id, guild_id, "metrics"):
                return
            await _writer.run(self._record, "message", None, message.author.id, channel.id, guild_id)

    @commands.Cog.listener()
    async def on_command(self, ctx):
        if in_configured_guild(ctx.guild):
            guild_id = ctx.guild.id
            if not server_config.is_feature_enabled(guild_id, "metrics"):
                return
            channel = getattr(ctx, "channel", None)
            if server_config.is_feature_ignored(guild_id, channel, "metrics"):
                return
            if server_config.is_user_opted_out(ctx.author.id, guild_id, "metrics"):
                return
            await _writer.run(self._record, "command", ctx.command.name, ctx.author.id, channel.id, guild_id)

    @commands.Cog.listener()
    async def on_reaction_add(self, reaction, user):
        message = reaction.message
        if not user.bot and in_configured_guild(message.guild):
            guild_id = message.guild.id
            if not server_config.is_feature_enabled(guild_id, "metrics"):
                return
            channel = getattr(message, "channel", None)
            if server_config.is_feature_ignored(guild_id, channel, "metrics"):
                return
            if server_config.is_user_opted_out(user.id, guild_id, "metrics"):
                return
            await _writer.run(self._record, "reaction", str(reaction.emoji), user.id, channel.id, guild_id)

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

    def _parse_filters(self, ctx, raw, *, allowed_types=REPORT_TYPE_CHOICES, default_days=None):
        return parse_report_filters(
            raw,
            allowed_types=allowed_types,
            timezone_name=_user_timezone_name(ctx),
            default_days=default_days,
        )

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

    @commands.hybrid_command(
        name="emoji_usage",
        description="Show overall emoji usage metrics.",
    )
    async def emoji_usage(self, ctx):
        """Show overall emoji usage metrics."""
        await maybe_defer(ctx)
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

    @commands.hybrid_command(
        name="emoji_trends",
        description="Show usage trends for a specific emoji.",
    )
    @app_commands.describe(emoji_char="emoji character or custom emoji token")
    async def emoji_trends(self, ctx, emoji_char: str):
        """Show usage trends for a specific emoji. format: <emoji>:str"""
        await maybe_defer(ctx)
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

    @commands.hybrid_command(
        name="activity_over_time",
        description="Show activity over time with optional type/date filters.",
    )
    @app_commands.describe(filters="type=message, from=YYYY-MM-DD, to=YYYY-MM-DD, days=N")
    async def activity_over_time(self, ctx, *, filters: str = ""):
        """Shows activity over time. Filters: type=message, from=YYYY-MM-DD, to=YYYY-MM-DD, days=N."""
        await maybe_defer(ctx)
        try:
            parsed = self._parse_filters(ctx, filters)
        except ValueError as exc:
            await ctx.send(f"Invalid filter: {exc}")
            return
        clauses, params = parsed.conditions()
        extra = " ".join(f"AND {clause}" for clause in clauses)
        with closing(open_db(METRICS_DB)) as conn:
            df = pd.read_sql_query(
                f"""
                SELECT date(timestamp) as day, type, COUNT(*) as count
                FROM bot_usage WHERE guild_id = ? {extra}
                GROUP BY day, type
                ORDER BY day ASC
                LIMIT {MAX_REPORT_ROWS}
            """,
                conn,
                params=[ctx.guild.id, *params],
            )
        if df.empty:
            await ctx.send("No activity recorded for this report yet.")
            return
        pivot = df.pivot(index="day", columns="type", values="count").fillna(0)
        label = parsed.label()
        title = "Bot Activity Over Time" + (f" ({label})" if label else "")
        file = await self.create_plot_and_send(
            ctx, pivot, title, "Date", "Count"
        )
        await ctx.send(file=file)

    @commands.hybrid_command(
        name="top_users",
        description="Show the top users with optional type/date filters.",
    )
    @app_commands.describe(filters="type=message, from=YYYY-MM-DD, to=YYYY-MM-DD, days=N")
    async def top_users(self, ctx, *, filters: str = ""):
        """Show the top users. Filters: type=message, from=YYYY-MM-DD, to=YYYY-MM-DD, days=N."""
        await maybe_defer(ctx)
        try:
            parsed = self._parse_filters(ctx, filters)
        except ValueError as exc:
            await ctx.send(f"Invalid filter: {exc}")
            return
        clauses, params = parsed.conditions()
        extra = " ".join(f"AND {clause}" for clause in clauses)
        with closing(open_db(METRICS_DB)) as conn:
            df = pd.read_sql_query(
                f"""
                SELECT user_id, type, COUNT(*) as count
                FROM bot_usage WHERE guild_id = ? {extra}
                GROUP BY user_id, type
                LIMIT {MAX_REPORT_ROWS}
            """,
                conn,
                params=[ctx.guild.id, *params],
            )
        hidden = _hidden_user_ids(ctx)
        if hidden:
            df = df[~df["user_id"].isin(hidden)]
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

        label = parsed.label()
        title = "Top Users by Total Activity" + (f" ({label})" if label else "")
        file = await self.create_plot_and_send(
            ctx, top, title, "User", "Count", kind="bar"
        )
        await ctx.send(file=file)

    @commands.hybrid_command(
        name="channel_breakdown",
        description="DM a breakdown of channels you can read.",
    )
    @app_commands.describe(filters="type=message, from=YYYY-MM-DD, to=YYYY-MM-DD, days=N")
    async def channel_breakdown(self, ctx, *, filters: str = ""):
        """DM a breakdown of channels you can read. Filters: type=message, from=..., to=..., days=N."""
        await maybe_defer(ctx)
        try:
            parsed = self._parse_filters(ctx, filters)
        except ValueError as exc:
            await ctx.send(f"Invalid filter: {exc}")
            return
        visible = {
            channel.id: channel.name for channel in ctx.guild.channels
            if channel.permissions_for(ctx.author).view_channel
        }
        clauses, params = parsed.conditions()
        extra = " ".join(f"AND {clause}" for clause in clauses)
        with closing(open_db(METRICS_DB)) as conn:
            df = pd.read_sql_query(
                f"""
                SELECT channel_id, type, COUNT(*) as count
                FROM bot_usage WHERE guild_id = ? {extra}
                GROUP BY channel_id, type
                LIMIT {MAX_REPORT_ROWS}
            """,
                conn,
                params=[ctx.guild.id, *params],
            )
        df = df[df["channel_id"].isin(visible)]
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

        pivot.index = [visible[cid] for cid in pivot.index]

        label = parsed.label()
        title = "Top Channels by Type" + (f" ({label})" if label else "")
        file = await self.create_plot_and_send(
            ctx, pivot, title, "Channel", "Count"
        )
        try:
            await ctx.author.send(file=file)
        except discord.Forbidden:
            await ctx.send("Enable direct messages to receive your channel breakdown.")

    @commands.hybrid_command(
        name="command_usage",
        description="Show aggregate command usage with optional date filters.",
    )
    @app_commands.describe(filters="from=YYYY-MM-DD, to=YYYY-MM-DD, days=N")
    async def command_usage(self, ctx, *, filters: str = ""):
        """Shows the aggregate command usage. Filters: from=..., to=..., days=N."""
        await maybe_defer(ctx)
        try:
            parsed = self._parse_filters(ctx, filters)
        except ValueError as exc:
            await ctx.send(f"Invalid filter: {exc}")
            return
        clauses, params = parsed.conditions()
        extra = " ".join(f"AND {clause}" for clause in clauses)
        with closing(open_db(METRICS_DB)) as conn:
            df = pd.read_sql_query(
                f"""
                SELECT name, COUNT(*) as count FROM bot_usage
                WHERE guild_id = ? AND type = 'command' {extra}
                GROUP BY name ORDER BY count DESC LIMIT 10
            """,
                conn,
                params=[ctx.guild.id, *params],
            )
        if df.empty:
            await ctx.send("No activity recorded for this report yet.")
            return
        df.set_index("name", inplace=True)
        label = parsed.label()
        title = "Top Commands" + (f" ({label})" if label else "")
        file = await self.create_plot_and_send(ctx, df, title, "Command", "Count")
        await ctx.send(file=file)

    @commands.hybrid_command(
        name="weekly_summary",
        description="Show the weekly summary with optional type/date filters.",
    )
    @app_commands.describe(filters="type=message, from=YYYY-MM-DD, to=YYYY-MM-DD, days=N")
    async def weekly_summary(self, ctx, *, filters: str = ""):
        """Show the weekly summary. Filters: type=message, from=..., to=..., days=N."""
        await maybe_defer(ctx)
        try:
            parsed = self._parse_filters(ctx, filters)
        except ValueError as exc:
            await ctx.send(f"Invalid filter: {exc}")
            return
        clauses, params = parsed.conditions(time_column="created_at")
        extra = " ".join(f"AND {clause}" for clause in clauses)
        with closing(open_db(METRICS_DB)) as conn:
            df = pd.read_sql_query(
                f"""
                SELECT week, type, SUM(count) as total FROM weekly_metrics WHERE guild_id = ? {extra}
                GROUP BY week, type ORDER BY week ASC LIMIT {MAX_REPORT_ROWS}
            """,
                conn,
                params=[ctx.guild.id, *params],
            )
        if df.empty:
            await ctx.send("No activity recorded for this report yet.")
            return
        pivot = df.pivot(index="week", columns="type", values="total").fillna(0)
        label = parsed.label()
        title = "Weekly Bot Summary" + (f" ({label})" if label else "")
        file = await self.create_plot_and_send(
            ctx, pivot, title, "Week", "Total"
        )
        await ctx.send(file=file)

    @commands.hybrid_command(
        name="command_trends",
        description="Show daily usage trends for one command.",
    )
    @app_commands.describe(
        command_name="command name",
        filters="from=YYYY-MM-DD, to=YYYY-MM-DD, days=N",
    )
    async def command_trends(self, ctx, command_name: str, *, filters: str = ""):
        """Show the command trends of a particular command. format: <command_name>:str [filters]"""
        await maybe_defer(ctx)
        try:
            parsed = self._parse_filters(ctx, filters)
        except ValueError as exc:
            await ctx.send(f"Invalid filter: {exc}")
            return
        clauses, params = parsed.conditions()
        extra = " ".join(f"AND {clause}" for clause in clauses)
        with closing(open_db(METRICS_DB)) as conn:
            df = pd.read_sql_query(
                f"""
                SELECT date(timestamp) as day, COUNT(*) as count FROM bot_usage
                WHERE guild_id = ? AND type = 'command' AND name = ? {extra}
                GROUP BY day ORDER BY day ASC LIMIT {MAX_REPORT_ROWS}
            """,
                conn,
                params=[ctx.guild.id, command_name, *params],
            )
        if df.empty:
            await ctx.send("No activity recorded for this report yet.")
            return
        df.set_index("day", inplace=True)
        label = parsed.label()
        title = f"Usage Trend: {command_name}" + (f" ({label})" if label else "")
        file = await self.create_plot_and_send(
            ctx, df, title, "Date", "Count"
        )
        await ctx.send(file=file)

    @commands.hybrid_command(
        name="metrics",
        aliases=["metric_events"],
        description="Show voice/pet/image/LLM success, failure and duration metrics.",
    )
    @app_commands.describe(filters="type=voice|pet|image|llm, from=YYYY-MM-DD, to=YYYY-MM-DD, days=N")
    async def metrics_summary(self, ctx, *, filters: str = ""):
        """Show voice/pet/image/LLM success, failure and duration metrics.

        Filters: type=voice|pet|image|llm, from=YYYY-MM-DD, to=YYYY-MM-DD,
        days=N. Day bounds use your saved timezone (UTC when unset).
        """
        await maybe_defer(ctx)
        if getattr(ctx, "guild", None) is None:
            await ctx.send("This report must be used in a server.")
            return
        try:
            parsed = parse_report_filters(
                filters,
                allowed_types=METRIC_EVENT_KINDS,
                timezone_name=_user_timezone_name(ctx),
            )
        except ValueError as exc:
            await ctx.send(f"Invalid filter: {exc}")
            return
        clauses = ["guild_id = ?"]
        params = [ctx.guild.id]
        if parsed.types:
            placeholders = ",".join("?" for _ in parsed.types)
            clauses.append(f"kind IN ({placeholders})")
            params.extend(parsed.types)
        if parsed.start_utc is not None:
            clauses.append("timestamp >= ?")
            params.append(parsed.start_utc)
        if parsed.end_utc is not None:
            clauses.append("timestamp < ?")
            params.append(parsed.end_utc)
        where = " AND ".join(clauses)
        with closing(open_db(METRICS_DB)) as conn:
            rows = conn.execute(
                f"""
                SELECT kind, name, outcome, COUNT(*) AS count,
                       AVG(duration_ms) AS avg_ms, MAX(duration_ms) AS max_ms
                FROM metric_events
                WHERE {where}
                GROUP BY kind, name, outcome
                ORDER BY kind, name, outcome
                LIMIT 100
                """,
                params,
            ).fetchall()
        if not rows:
            await ctx.send("No activity recorded for this report yet.")
            return
        label = parsed.label()
        lines = [f"**Operational metrics** ({label or 'all time'}; UTC query bounds)"]
        totals: dict[str, list[int]] = {}
        for kind, name, outcome, count, avg_ms, max_ms in rows:
            entries = totals.setdefault(kind, [0, 0])
            entries[0 if outcome == "success" else 1] += int(count or 0)
            timing = ""
            if avg_ms is not None:
                timing = f" — avg {float(avg_ms):.0f}ms, max {float(max_ms or 0):.0f}ms"
            lines.append(f"`{kind}/{name}` {outcome}: {int(count or 0)}{timing}")
        summary = []
        for kind in sorted(totals):
            ok, bad = totals[kind]
            summary.append(f"{kind}: {ok} ok, {bad} not-ok")
        lines.insert(1, "Totals — " + "; ".join(summary))
        text = "\n".join(lines)
        if len(text) > 2000:
            text = text[:1980] + "\n… (truncated)"
        await ctx.send(text)

    @staticmethod
    def _filter_suggestions(current, allowed_types):
        text = str(current or "").strip()
        tokens = text.split()
        base_tokens = tokens[:-1] if tokens else []
        last = tokens[-1] if tokens else ""
        base = " ".join(base_tokens)
        today = datetime.now(timezone.utc).date()

        def dates_for(prefix, key):
            values = []
            for offset in range(0, 8):
                value = (today - timedelta(days=offset)).isoformat()
                if value.startswith(prefix):
                    values.append(f"{key}={value}")
            return values

        if last.startswith("type="):
            partial = last[len("type=") :].casefold()
            suffixes = [
                f"type={item}"
                for item in allowed_types
                if item.casefold().startswith(partial)
            ]
        elif last.startswith("days="):
            partial = last[len("days=") :]
            suffixes = [
                f"days={days}"
                for days in (1, 7, 14, 30, 90)
                if str(days).startswith(partial)
            ]
        elif last.startswith("from="):
            suffixes = dates_for(last[len("from=") :], "from")
        elif last.startswith("to="):
            suffixes = dates_for(last[len("to=") :], "to")
        else:
            suffixes = [f"type={item}" for item in allowed_types]
            suffixes += [f"days={days}" for days in (1, 7, 14, 30, 90)]
            suffixes += [f"from={(today - timedelta(days=6)).isoformat()}"]
            suffixes += [f"to={today.isoformat()}"]
            if last:
                suffixes = [
                    suffix for suffix in suffixes if suffix.startswith(last)
                ]
        return [
            (f"{base} {suffix}".strip(), f"{base} {suffix}".strip())
            for suffix in suffixes[:25]
        ]

    async def _report_filter_autocomplete(self, interaction, current, allowed_types):
        choices = self._filter_suggestions(current, allowed_types)
        if not choices:
            choices = [(TIME_RANGE_CHOICES[0], TIME_RANGE_CHOICES[0])]
        await respond_autocomplete(
            interaction,
            filter_choices(choices, current, limit=25),
        )

    @activity_over_time.autocomplete("filters")
    @top_users.autocomplete("filters")
    @weekly_summary.autocomplete("filters")
    async def report_type_filter_autocomplete(self, interaction, current):
        await self._report_filter_autocomplete(
            interaction, current, REPORT_TYPE_CHOICES
        )

    @command_usage.autocomplete("filters")
    @command_trends.autocomplete("filters")
    @channel_breakdown.autocomplete("filters")
    async def report_date_filter_autocomplete(self, interaction, current):
        await self._report_filter_autocomplete(
            interaction, current, REPORT_TYPE_CHOICES
        )

    @metrics_summary.autocomplete("filters")
    async def metrics_filter_autocomplete(self, interaction, current):
        await self._report_filter_autocomplete(
            interaction, current, METRIC_EVENT_KINDS
        )

    @emoji_trends.autocomplete("emoji_char")
    async def emoji_trends_autocomplete(self, interaction, current):
        choices = []
        try:
            with closing(open_db(EMOJI_DB)) as conn:
                rows = conn.execute(
                    "SELECT emoji, SUM(usage_count) AS total FROM emoji_daily "
                    "GROUP BY emoji ORDER BY total DESC LIMIT 100"
                ).fetchall()
            choices = [(str(emoji_used), str(emoji_used)) for emoji_used, _ in rows]
        except Exception:
            choices = []
        await respond_autocomplete(interaction, filter_choices(choices, current))

    @command_trends.autocomplete("command_name")
    async def command_trends_name_autocomplete(self, interaction, current):
        names = set()
        bot = getattr(self, "bot", None)
        for command in getattr(bot, "commands", ()) or ():
            name = getattr(command, "name", None)
            if name:
                names.add(str(name))
        choices = [(name, name) for name in sorted(names)]
        await respond_autocomplete(interaction, filter_choices(choices, current))


async def setup(bot):
    await bot.add_cog(Metrics(bot))
    logger.info("Metrics cog loaded.")
