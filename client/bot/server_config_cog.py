"""Admin and user commands for server configuration, privacy, and retention.

Admin commands (`ignore_channel`, `ignore_category`, `unignore`, `ignored`,
`retention`, `sweep`) require Manage Server. Privacy commands (`privacy`,
alias `tracking`) are available to every member and only affect the caller.
Both bots can load this cog; commands are scoped to the configured guild by
``GuildCog``.
"""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path

from discord.ext import commands

from bot import server_config
from bot.guild_scope import GuildCog
from bot.ui import ConfirmView
from bot.utilities import split_message

logger = logging.getLogger(__name__)

IGNORED_PAGE_SIZE = 10
_MENTION_TARGET = re.compile(r"^<#!?(\d+)>$")

_ON_VALUES = {"on", "true", "yes", "1", "optout", "opt-out", "opt_out", "out", "hide", "hidden"}
_OFF_VALUES = {"off", "false", "no", "0", "optin", "opt-in", "opt_in", "in", "show", "visible"}


def _prefix(ctx) -> str:
    return str(getattr(ctx, "prefix", None) or "!")


def _guild_id(ctx) -> int | None:
    guild = getattr(ctx, "guild", None)
    if guild is None:
        return None
    try:
        guild_id = int(getattr(guild, "id", 0) or 0)
    except (TypeError, ValueError):
        return None
    return guild_id if guild_id > 0 else None


def _safe_label(value, limit: int = 80) -> str:
    text = " ".join(str(value or "").split())
    if len(text) > limit:
        text = text[: max(1, limit - 1)] + "…"
    return text.replace("`", "'")


def _iter_collection(guild, attrs):
    for attr in attrs:
        collection = getattr(guild, attr, None)
        if collection is None:
            continue
        try:
            for item in collection:
                yield item
        except TypeError:
            continue


def _find_by_id(guild, scope_type: str, target_id: int):
    if guild is None:
        return None
    getter = getattr(guild, "get_channel", None)
    if callable(getter):
        try:
            item = getter(target_id)
        except Exception:
            item = None
        if item is not None:
            return item
    attrs = (
        ("categories", "channels")
        if scope_type == "category"
        else ("text_channels", "channels")
    )
    for item in _iter_collection(guild, attrs):
        if getattr(item, "id", None) == target_id:
            return item
    return None


def _find_by_name(guild, scope_type: str, name: str):
    target = name.casefold()
    attrs = (
        ("categories", "channels")
        if scope_type == "category"
        else ("text_channels", "channels")
    )
    matches = []
    for item in _iter_collection(guild, attrs):
        item_name = getattr(item, "name", None)
        if item_name is not None and str(item_name).casefold() == target:
            matches.append(item)
    if not matches:
        return None
    return matches[0]


def _has_channel_data(guild) -> bool:
    if guild is None:
        return False
    if callable(getattr(guild, "get_channel", None)):
        return True
    for attr in ("channels", "text_channels", "categories"):
        collection = getattr(guild, attr, None)
        if collection is not None:
            try:
                if len(collection) > 0:
                    return True
            except TypeError:
                return True
    return False


def _label_for_target(scope_type: str, target_id: int, item=None) -> str:
    name = getattr(item, "name", None) if item is not None else None
    if name:
        prefix = "" if scope_type == "category" else "#"
        return f"{prefix}{_safe_label(name, 64)} (`{target_id}`)"
    kind = "Category" if scope_type == "category" else "Channel"
    return f"{kind} `{target_id}`"


def _resolve_target(ctx, scope_type: str, target) -> tuple[int, str]:
    guild = getattr(ctx, "guild", None)
    if target is None or not str(target).strip():
        raise ValueError(
            f"Give a {'category' if scope_type == 'category' else 'channel'} "
            "mention, name, or ID."
        )
    if not isinstance(target, (str, int)) and hasattr(target, "id"):
        target_id = int(target.id)
        return target_id, _label_for_target(scope_type, target_id, target)
    text = str(target).strip()
    match = _MENTION_TARGET.fullmatch(text)
    if match or text.isdigit():
        target_id = int(match.group(1)) if match else int(text)
        if target_id <= 0:
            raise ValueError("Target ID must be positive.")
        item = _find_by_id(guild, scope_type, target_id)
        if item is None and _has_channel_data(guild):
            # get_channel alone cannot prove absence if the bot has no cache;
            # only reject when the guild exposes an explicit collection that
            # does not contain the target.
            collections = (
                ("categories",)
                if scope_type == "category"
                else ("text_channels", "channels")
            )
            explicit = any(
                getattr(guild, attr, None) is not None for attr in collections
            )
            if explicit:
                kind = "Category" if scope_type == "category" else "Channel"
                raise ValueError(f"{kind} `{target_id}` was not found in this server.")
        return target_id, _label_for_target(scope_type, target_id, item)
    name = text.lstrip("#").strip()
    if not name:
        raise ValueError("Give a channel name, mention, or ID.")
    item = _find_by_name(guild, scope_type, name)
    if item is None:
        kind = "Category" if scope_type == "category" else "Channel"
        raise ValueError(
            f"{kind} `{_safe_label(name, 64)}` was not found in this server; "
            "use a mention or numeric ID."
        )
    return int(item.id), _label_for_target(scope_type, int(item.id), item)


def _format_sweep(result: dict) -> str:
    dry_run = bool(result.get("dry_run"))
    lines = [
        "**Retention sweep (dry run)**" if dry_run else "**Retention sweep**"
    ]
    for data_type, entry in result.get("types", {}).items():
        days = entry["days"]
        if days <= 0:
            lines.append(f"`{data_type}`: keep forever — nothing to delete.")
            continue
        if dry_run:
            line = (
                f"`{data_type}`: {entry['candidates']} due "
                f"({days}d retention)"
            )
        else:
            line = (
                f"`{data_type}`: {entry['deleted']}/{entry['candidates']} "
                f"deleted ({days}d retention)"
            )
            if entry.get("backup"):
                line += f" — backup `{Path(entry['backup']).name}`"
        if entry.get("error"):
            line += f" — error: {entry['error']}"
        lines.append(line)
    if dry_run:
        lines.append(f"**Total due:** {result.get('candidates', 0)}. No changes made.")
    else:
        lines.append(
            f"**Total deleted:** {result.get('deleted', 0)} of "
            f"{result.get('candidates', 0)} due."
        )
    return "\n".join(lines)


def _format_retention(status: dict, prefix: str) -> str:
    lines = ["**Data retention (UTC)**"]
    for data_type in server_config.RETENTION_DATA_TYPES:
        entry = status[data_type]
        days = entry["days"]
        days_text = "keep forever" if days == 0 else f"{days}d"
        source = "custom" if entry["is_override"] else "default"
        oldest = entry["oldest"]
        if oldest:
            age = entry.get("oldest_age_days")
            oldest_text = f"{oldest}" + (
                f" ({age}d old)" if age is not None else ""
            )
        else:
            oldest_text = "none"
        lines.append(
            f"`{data_type}`: {days_text} ({source}) — {entry['rows']} rows, "
            f"oldest {oldest_text}, {entry['candidates']} due"
        )
    lines.append(
        f"Use `{prefix}retention set <type> <days>` (0 = keep forever), "
        f"`{prefix}retention reset <type|all>`, or "
        f"`{prefix}sweep [type|all] [dry-run]`."
    )
    return "\n".join(lines)


def _log_sweep(actor, target: str, result: dict) -> None:
    logger.info(
        "retention_sweep actor=%s target=%s dry_run=%s candidates=%s deleted=%s",
        actor,
        target,
        bool(result.get("dry_run")),
        result.get("candidates", 0),
        result.get("deleted", 0),
    )


class ServerConfigCog(GuildCog):
    def __init__(self, bot):
        self.bot = bot

    @commands.command(name="ignore_channel", aliases=["ignorechannel"])
    @commands.has_permissions(manage_guild=True)
    @commands.guild_only()
    async def ignore_channel(self, ctx, feature: str, target: str):
        """Ignore a channel for xp, emoji, faction, metrics, or all."""
        await self._ignore_scope(ctx, "channel", feature, target)

    @commands.command(name="ignore_category", aliases=["ignorecategory"])
    @commands.has_permissions(manage_guild=True)
    @commands.guild_only()
    async def ignore_category(self, ctx, feature: str, target: str):
        """Ignore a category for xp, emoji, faction, metrics, or all."""
        await self._ignore_scope(ctx, "category", feature, target)

    async def _ignore_scope(self, ctx, scope_type: str, feature: str, target: str):
        guild_id = _guild_id(ctx)
        if guild_id is None:
            await ctx.send("This command must be used in a server.")
            return
        try:
            feat = server_config.validate_ignore_feature(feature)
        except ValueError as exc:
            await ctx.send(str(exc))
            return
        try:
            target_id, label = _resolve_target(ctx, scope_type, target)
        except ValueError as exc:
            await ctx.send(str(exc))
            return
        actor_id = getattr(getattr(ctx, "author", None), "id", None)
        created = await asyncio.to_thread(
            server_config.set_ignore_rule,
            guild_id,
            scope_type,
            target_id,
            feat,
            created_by=actor_id,
        )
        noun = "category" if scope_type == "category" else "channel"
        if created:
            await ctx.send(f"🚫 Ignoring **{feat}** in {noun} {label}.")
        else:
            await ctx.send(f"**{feat}** is already ignored in {noun} {label}.")

    @commands.command(name="unignore")
    @commands.has_permissions(manage_guild=True)
    @commands.guild_only()
    async def unignore(self, ctx, scope: str, feature: str, target: str):
        """Remove an ignore rule: unignore channel|category <feature> <target>."""
        guild_id = _guild_id(ctx)
        if guild_id is None:
            await ctx.send("This command must be used in a server.")
            return
        scope_text = str(scope or "").strip().lower().rstrip("s")
        if scope_text not in server_config.SCOPE_TYPES:
            await ctx.send("Scope must be `channel` or `category`.")
            return
        try:
            feat = server_config.validate_ignore_feature(feature)
        except ValueError as exc:
            await ctx.send(str(exc))
            return
        try:
            target_id, label = _resolve_target(ctx, scope_text, target)
        except ValueError as exc:
            await ctx.send(str(exc))
            return
        removed = await asyncio.to_thread(
            server_config.remove_ignore_rule,
            guild_id,
            scope_text,
            target_id,
            feat,
        )
        noun = "category" if scope_text == "category" else "channel"
        if removed:
            await ctx.send(f"✅ No longer ignoring **{feat}** in {noun} {label}.")
        else:
            await ctx.send(f"No **{feat}** ignore rule existed for {noun} {label}.")

    @commands.command(name="ignored")
    @commands.has_permissions(manage_guild=True)
    @commands.guild_only()
    async def ignored(self, ctx, page: int = 1):
        """List this server's ignored channels and categories."""
        guild_id = _guild_id(ctx)
        if guild_id is None:
            await ctx.send("This command must be used in a server.")
            return
        rules = await asyncio.to_thread(server_config.list_ignore_rules, guild_id)
        if not rules:
            await ctx.send(
                "No channel or category ignores are configured. "
                f"Use `{_prefix(ctx)}ignore_channel <feature> <#channel>` or "
                f"`{_prefix(ctx)}ignore_category <feature> <category>`."
            )
            return
        try:
            page_number = int(page)
        except (TypeError, ValueError):
            page_number = 1
        total_pages = max(
            1, (len(rules) + IGNORED_PAGE_SIZE - 1) // IGNORED_PAGE_SIZE
        )
        page_number = max(1, min(page_number, total_pages))
        start = (page_number - 1) * IGNORED_PAGE_SIZE
        guild = getattr(ctx, "guild", None)
        lines = [
            f"**Ignored scopes — page {page_number}/{total_pages}** "
            f"({len(rules)} rules)"
        ]
        for rule in rules[start : start + IGNORED_PAGE_SIZE]:
            scope_type = rule["scope_type"]
            item = _find_by_id(guild, scope_type, rule["scope_id"])
            label = _label_for_target(scope_type, rule["scope_id"], item)
            lines.append(f"• {scope_type} {label}: **{rule['feature']}**")
        await ctx.send("\n".join(lines))

    @commands.command(name="privacy", aliases=["tracking"])
    async def privacy(self, ctx, *args):
        """View or change your tracking and leaderboard visibility opt-outs.

        Use `privacy` for status, `privacy <feature> on|off`, or
        `privacy optout <feature> on|off|status`. Features: xp, emoji,
        faction, metrics, visibility, all.
        """
        guild_id = _guild_id(ctx)
        if guild_id is None:
            await ctx.send("Privacy options are scoped to a server.")
            return
        user_id = getattr(getattr(ctx, "author", None), "id", None)
        if not user_id:
            await ctx.send("Could not identify your Discord user.")
            return
        tokens = [str(arg).strip().lower() for arg in args if str(arg).strip()]
        features = set(server_config.OPT_OUT_FEATURES)
        prefix = _prefix(ctx)

        if tokens and tokens[0] in ("help", "usage"):
            await ctx.send(
                f"Manage your privacy options: `{prefix}privacy` shows status, "
                f"`{prefix}privacy <feature> on|off` opts out/in, and "
                f"`{prefix}privacy optout <feature> on|off|status` is the long "
                "form. Features: xp, emoji, faction, metrics, visibility, all. "
                "`visibility` hides you from leaderboards and top lists without "
                "stopping tracking."
            )
            return
        if tokens and tokens[0] in ("status", "show"):
            tokens = tokens[1:]
        elif tokens and tokens[0] in ("optout", "opt_out", "opt-out"):
            tokens = tokens[1:]
        elif tokens and tokens[0] in ("optin", "opt_in", "opt-in"):
            if len(tokens) == 2 and tokens[1] in features:
                tokens = [tokens[1], "off"]

        if not tokens:
            feature = None
            action = "status"
        elif tokens[0] not in features:
            await ctx.send(
                "Feature must be one of: "
                + ", ".join(server_config.OPT_OUT_FEATURES)
                + f". Use `{prefix}privacy` to see your current settings."
            )
            return
        else:
            feature = tokens[0]
            action = tokens[1] if len(tokens) > 1 else "status"

        if action in ("status", "show"):
            stored = await asyncio.to_thread(
                server_config.user_optout_features, user_id, guild_id
            )
            def is_set(name):
                return name in stored or "all" in stored

            if feature is None:
                lines = ["**Your privacy settings**"]
                for name in server_config.TRACKING_FEATURES:
                    lines.append(
                        f"• `{name}` tracking: "
                        + ("opted out" if is_set(name) else "opted in")
                    )
                lines.append(
                    "• `visibility`: "
                    + (
                        "hidden from leaderboards/top lists"
                        if is_set("visibility")
                        else "visible on leaderboards/top lists"
                    )
                )
                lines.append(
                    "• `all`: "
                    + ("opted out" if "all" in stored else "not set")
                )
                lines.append(
                    f"Use `{prefix}privacy <feature> on|off` to change one. "
                    "Opting out stops future tracking; it does not delete "
                    "existing history. Faction opt-outs from `optoutfaction` "
                    "remain separate."
                )
                for chunk in split_message("\n".join(lines)):
                    await ctx.send(chunk)
                return
            state = "opted out" if is_set(feature) else "opted in"
            if feature == "visibility":
                state = "hidden" if is_set("visibility") else "visible"
            elif feature == "all":
                state = "opted out of all" if "all" in stored else "not set"
            await ctx.send(
                f"Your `{feature}` setting is **{state}**. "
                f"Use `{prefix}privacy {feature} on|off` to change it."
            )
            return

        if action in _ON_VALUES:
            opted_out = True
        elif action in _OFF_VALUES:
            opted_out = False
        else:
            await ctx.send(
                f"Use `{prefix}privacy {feature} on|off|status` "
                f"(or `{prefix}privacy optout {feature} on|off|status`)."
            )
            return

        if opted_out:
            await asyncio.to_thread(
                server_config.set_user_optout, user_id, guild_id, feature
            )
            if feature == "visibility":
                message = (
                    "🔒 You are now hidden from leaderboards and top lists. "
                    "Your activity is still tracked."
                )
            elif feature == "all":
                message = (
                    "🔒 You opted out of all tracking and are hidden from "
                    "leaderboards. Existing history is unchanged."
                )
            else:
                message = (
                    f"🔒 You opted out of `{feature}` tracking. "
                    "Future events for it are not recorded; existing history "
                    "is unchanged."
                )
        else:
            await asyncio.to_thread(
                server_config.remove_user_optout, user_id, guild_id, feature
            )
            if feature == "visibility":
                message = "🔓 You are visible on leaderboards and top lists again."
            elif feature == "all":
                message = "🔓 You opted back into all tracking and leaderboards."
            else:
                message = f"🔓 You opted back into `{feature}` tracking."
        await ctx.send(message)

    @commands.command(name="retention")
    @commands.has_permissions(manage_guild=True)
    @commands.guild_only()
    async def retention(
        self,
        ctx,
        action: str = "show",
        data_type: str = None,
        days: str = None,
    ):
        """Show or configure data retention: retention [show|set|reset] ..."""
        prefix = _prefix(ctx)
        mode = str(action or "show").strip().lower()
        if mode in ("show", "list", "status"):
            status = await asyncio.to_thread(server_config.retention_status)
            for chunk in split_message(_format_retention(status, prefix)):
                await ctx.send(chunk)
            return
        if mode == "set":
            if not data_type or days is None:
                await ctx.send(
                    f"Use `{prefix}retention set <type> <days>` "
                    f"(0 = keep forever). Types: "
                    + ", ".join(server_config.RETENTION_DATA_TYPES)
                    + "."
                )
                return
            try:
                key = server_config.validate_retention_type(data_type)
                value = server_config.validate_retention_days(days)
            except ValueError as exc:
                await ctx.send(str(exc))
                return
            actor_id = getattr(getattr(ctx, "author", None), "id", None)
            await asyncio.to_thread(
                server_config.set_retention_days,
                key,
                value,
                updated_by=actor_id,
            )
            days_text = "keep forever" if value == 0 else f"{value} days"
            await ctx.send(f"✅ Retention for `{key}` set to {days_text}.")
            return
        if mode == "reset":
            if not data_type:
                await ctx.send(
                    f"Use `{prefix}retention reset <type|all>`."
                )
                return
            key = str(data_type).strip().lower()
            if key in ("all", "*"):
                removed = await asyncio.to_thread(
                    server_config.reset_retention_days, None
                )
                if removed:
                    await ctx.send("✅ All retention settings reset to defaults.")
                else:
                    await ctx.send("All retention settings already use defaults.")
                return
            try:
                valid_key = server_config.validate_retention_type(key)
            except ValueError as exc:
                await ctx.send(str(exc))
                return
            removed = await asyncio.to_thread(
                server_config.reset_retention_days, valid_key
            )
            default = server_config.RETENTION_DEFAULTS[valid_key]
            default_text = (
                "keep forever" if default == 0 else f"{default} days"
            )
            if removed:
                await ctx.send(
                    f"✅ Retention for `{valid_key}` reset to default "
                    f"({default_text})."
                )
            else:
                await ctx.send(
                    f"Retention for `{valid_key}` already uses the default "
                    f"({default_text})."
                )
            return
        await ctx.send(
            f"Use `{prefix}retention [show]`, "
            f"`{prefix}retention set <type> <days>`, or "
            f"`{prefix}retention reset <type|all>`. Types: "
            + ", ".join(server_config.RETENTION_DATA_TYPES)
            + "."
        )

    @commands.command(name="sweep")
    @commands.has_permissions(manage_guild=True)
    @commands.guild_only()
    async def sweep(self, ctx, target: str = "all", mode: str = None):
        """Preview or run a retention sweep: sweep [type|all] [dry-run|confirm]."""
        prefix = _prefix(ctx)
        target_text = str(target or "all").strip().lower()
        mode_text = str(mode or "").strip().lower()
        if target_text in ("dry-run", "dryrun", "preview") and not mode_text:
            target_text, mode_text = "all", target_text
        if target_text in ("all", "*"):
            data_types = None
        else:
            try:
                data_types = [server_config.validate_retention_type(target_text)]
            except ValueError as exc:
                await ctx.send(str(exc))
                return
        dry_run = mode_text in ("dry-run", "dryrun", "preview", "preview-only")
        confirm = mode_text in ("confirm", "now", "yes", "force")
        if mode_text and not (dry_run or confirm):
            await ctx.send(
                f"Use `{prefix}sweep [type|all]` (asks to confirm), "
                f"`{prefix}sweep [type|all] dry-run`, or "
                f"`{prefix}sweep [type|all] confirm`."
            )
            return

        actor = getattr(
            getattr(ctx, "author", None), "display_name", None
        ) or str(getattr(getattr(ctx, "author", None), "id", "unknown"))
        preview = await asyncio.to_thread(
            server_config.sweep,
            dry_run=True,
            data_types=data_types,
        )
        _log_sweep(actor, target_text, preview)
        preview_text = _format_sweep(preview)
        if dry_run:
            for chunk in split_message(preview_text):
                await ctx.send(chunk)
            return
        if confirm:
            result = await asyncio.to_thread(
                server_config.sweep,
                dry_run=False,
                data_types=data_types,
            )
            _log_sweep(actor, target_text, result)
            for chunk in split_message(_format_sweep(result)):
                await ctx.send(chunk)
            return
        if preview["candidates"] == 0:
            await ctx.send(preview_text + "\nNothing to delete.")
            return

        async def run_confirmed(_interaction):
            result = await asyncio.to_thread(
                server_config.sweep,
                dry_run=False,
                data_types=data_types,
            )
            _log_sweep(actor, target_text, result)
            return "\n".join(split_message(_format_sweep(result)))[:2000]

        view = ConfirmView(
            ctx,
            on_confirm=run_confirmed,
            cancel_message="Sweep cancelled; no data was deleted.",
            timeout=60,
        )
        message = (
            preview_text
            + "\n\nConfirm to delete these rows (a backup is written first)."
        )
        for index, chunk in enumerate(split_message(message)):
            if index == 0:
                await ctx.send(chunk, view=view)
            else:
                await ctx.send(chunk)


async def setup(bot):
    await bot.add_cog(ServerConfigCog(bot))
    logger.info("ServerConfigCog loaded.")
