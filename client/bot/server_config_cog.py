"""Admin and user commands for server configuration, privacy, and retention.

Admin commands (`config`, `ignore_channel`, `ignore_category`, `unignore`,
`ignored`, `retention`, `sweep`) require Manage Server. `config` manages the
per-guild ``guild_config`` table (channels, roles, feature toggles, XP,
retention, and image settings) with env/default fallback and may initialize a
new guild; the older admin commands remain scoped to active/configured guilds.
Privacy commands (`privacy`, alias `tracking`) are available to every member
and only affect the caller. Both bots load this cog with their own prefix.
"""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path

from discord import app_commands
from discord.ext import commands

from bot import server_config
from bot.guild_scope import GuildCog, in_configured_guild
from bot.slash import (
    filter_choices,
    maybe_defer,
    prefix_rest,
    prefix_tokens,
    respond_autocomplete,
)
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
        else ("text_channels", "voice_channels", "channels")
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
        else ("text_channels", "voice_channels", "channels")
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
    for attr in ("channels", "text_channels", "voice_channels", "categories"):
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
                else ("text_channels", "voice_channels", "channels")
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


def _log_config_change(
    ctx, action: str, key: str, *, removed: int | None = None
) -> None:
    author = getattr(ctx, "author", None)
    guild = getattr(ctx, "guild", None)
    logger.info(
        "guild_config actor_id=%s guild_id=%s action=%s key=%s%s",
        getattr(author, "id", "unknown"),
        getattr(guild, "id", "unknown"),
        action,
        key,
        "" if removed is None else f" removed={removed}",
    )


def _format_config_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, dict):
        if not value:
            return "{}"
        return (
            "{"
            + ", ".join(
                f"{level}: {role_id}" for level, role_id in value.items()
            )
            + "}"
        )
    if value is None:
        return "not set"
    return _safe_label(value, 100)


def _format_config_effective(effective: dict, *, only_key: str | None = None) -> str:
    lines = ["**Server configuration**"]
    keys = [only_key] if only_key is not None else list(effective)
    for key in keys:
        entry = effective.get(key)
        if entry is None:
            continue
        source = entry["source"]
        marker = "override" if entry.get("is_override") else "fallback"
        lines.append(
            f"• `{key}` = `{_format_config_value(entry['value'])}` "
            f"(source: {source}, {marker})"
        )
    return "\n".join(lines)


def _config_key_help(prefix: str) -> str:
    lines = [
        "**Server configuration keys**",
        "Use `config show`, `config get <key>`, `config set <key> <value>`, "
        "`config clear <key>`, or `config reset [key|all]`.",
    ]
    for entry in server_config.list_config_keys():
        lines.append(
            f"• `{entry['key']}` ({entry['type']}): {entry['description']}"
        )
    lines.append(
        "Values accept mentions, IDs, on/off/true/false, or whole numbers. "
        f"Clear an override with `{prefix}config clear <key>` to fall back to env defaults."
    )
    return "\n".join(lines)


def _resolve_config_role(ctx, raw: str) -> str:
    text = str(raw or "").strip()
    if text.isdigit() or text.startswith("<@&"):
        return text
    guild = getattr(ctx, "guild", None)
    roles = getattr(guild, "roles", None) or []
    wanted = text.lstrip("@").casefold()
    for role in roles:
        if str(getattr(role, "name", "")).casefold() == wanted:
            return str(getattr(role, "id", ""))
    raise ValueError(f"Role `{_safe_label(text, 64)}` was not found in this server.")


def _resolve_config_channel(ctx, raw: str) -> str:
    text = str(raw or "").strip()
    if text.isdigit() or text.startswith("<#"):
        return text
    try:
        target_id, _label = _resolve_target(ctx, "channel", text)
        return str(target_id)
    except ValueError:
        raise ValueError(
            f"Channel `{_safe_label(text.lstrip('#'), 64)}` was not found in this server."
        ) from None


async def _resolve_config_raw(ctx, canonical_key: str, raw: str) -> str:
    if canonical_key in ("chat_channel_id", "voice_channel_id"):
        return _resolve_config_channel(ctx, raw)
    if canonical_key == "prestige_role_id" or canonical_key.startswith(
        "level_role."
    ):
        return _resolve_config_role(ctx, raw)
    return raw


class ServerConfigCog(GuildCog):
    def __init__(self, bot):
        self.bot = bot

    def cog_check(self, ctx):
        if ctx.guild is None:
            raise commands.NoPrivateMessage()
        if in_configured_guild(ctx.guild):
            return True
        command = getattr(ctx, "command", None)
        return getattr(command, "name", None) == "config"

    @commands.hybrid_command(
        name="config",
        aliases=["serverconfig", "guildconfig"],
        description="Show or change this server's runtime configuration (Manage Server).",
    )
    @app_commands.describe(
        action="show, get, keys, set, clear, reset, or help",
        key="configuration key (e.g. chat_channel_id, features.quotes)",
        value="new value for set",
    )
    @commands.has_permissions(manage_guild=True)
    @commands.guild_only()
    async def config(
        self,
        ctx,
        action: str = "show",
        key: str = None,
        value: str = None,
    ):
        """Show or change this server's runtime configuration (Manage Server).

        Usage:
          `config` / `config show` — current effective values and source (env/guild)
          `config get <key>` — one effective value
          `config keys` / `config list` — list available keys and value types
          `config set <key> <value>` — override one key for this server
          `config clear <key>` — remove one override (fall back to env/defaults)
          `config reset [key|all]` — reset one key or all server overrides

        Examples: `config set chat_channel_id #general`, `config set
        voice_channel_id 123456789012345678`, `config set features.quotes off`,
        `config set level_role.10 @Knight`, `config set level_roles {"10": 123}`,
        `config set xp_cooldown_seconds 30`, `config set retention.quotes 30`,
        `config set image_allow_guild true`, `config set image_quota_per_hour 5`.
        """
        await maybe_defer(ctx)
        prefix = _prefix(ctx)
        guild_id = _guild_id(ctx)
        if guild_id is None:
            await ctx.send("This command must be used in a server.")
            return
        raw_rest = prefix_rest(ctx)
        if raw_rest is not None:
            parts = raw_rest.split(None, 2)
            tokens = [part for part in parts if part.strip()]
        else:
            tokens = prefix_tokens(ctx, [action, key, value])
        action = tokens[0].strip().lower() if tokens else "show"
        if action in ("help", "usage", "?"):
            for chunk in split_message(_config_key_help(prefix)):
                await ctx.send(chunk)
            return

        if action in ("show", "status", "values", ""):
            effective = await asyncio.to_thread(
                server_config.get_effective_guild_config, guild_id
            )
            for chunk in split_message(_format_config_effective(effective)):
                await ctx.send(chunk)
            return

        if action in ("keys", "key", "list", "types"):
            if action == "list" and len(tokens) > 1 and tokens[1].lower() in (
                "values",
                "effective",
                "show",
            ):
                effective = await asyncio.to_thread(
                    server_config.get_effective_guild_config, guild_id
                )
                for chunk in split_message(_format_config_effective(effective)):
                    await ctx.send(chunk)
                return
            for chunk in split_message(_config_key_help(prefix)):
                await ctx.send(chunk)
            return

        if action in ("get", "value"):
            if len(tokens) < 2:
                await ctx.send(
                    f"Use `{prefix}config get <key>`. Use `{prefix}config keys` to list keys."
                )
                return
            try:
                canonical = server_config.normalize_config_key(tokens[1])
            except ValueError as exc:
                await ctx.send(str(exc))
                return
            effective = await asyncio.to_thread(
                server_config.get_effective_guild_config, guild_id
            )
            entry = effective.get(canonical)
            if entry is None and canonical.startswith("level_role."):
                entry = {
                    "key": canonical,
                    "value": None,
                    "source": "env",
                    "is_override": False,
                }
            if entry is None:
                await ctx.send(f"No configured value for `{canonical}`.")
                return
            await ctx.send(_format_config_effective({canonical: entry}))
            return

        if action == "set":
            if len(tokens) < 3:
                await ctx.send(
                    f"Use `{prefix}config set <key> <value>`. "
                    f"Use `{prefix}config keys` to list keys."
                )
                return
            try:
                canonical = server_config.normalize_config_key(tokens[1])
            except ValueError as exc:
                await ctx.send(str(exc))
                return
            raw_value = " ".join(tokens[2:])
            try:
                value = await _resolve_config_raw(ctx, canonical, raw_value)
                saved = await asyncio.to_thread(
                    server_config.set_guild_config,
                    guild_id,
                    canonical,
                    value,
                    updated_by=getattr(getattr(ctx, "author", None), "id", None),
                )
            except ValueError as exc:
                await ctx.send(str(exc))
                return
            except Exception as exc:
                logger.warning(
                    "guild_config.write_failed error=%s", type(exc).__name__
                )
                await ctx.send("Could not save that server setting right now.")
                return
            _log_config_change(ctx, "set", canonical)
            display = saved
            if canonical.startswith("features."):
                display = "on" if saved == "true" else "off"
            await ctx.send(
                f"✅ `{canonical}` set to `{display}` for this server."
            )
            return

        if action in ("clear", "unset"):
            if len(tokens) < 2:
                await ctx.send(f"Use `{prefix}config clear <key>`.")
                return
            clear_target = tokens[1].strip().lower()
            if clear_target in ("all", "*", "everything"):
                removed = await asyncio.to_thread(
                    server_config.clear_guild_config, guild_id, None
                )
                _log_config_change(ctx, "clear", "*", removed=removed)
                if removed:
                    await ctx.send(
                        "✅ Cleared all per-server overrides; using env/default fallback."
                    )
                else:
                    await ctx.send(
                        "No per-server configuration overrides were set."
                    )
                return
            try:
                canonical = server_config.normalize_config_key(tokens[1])
            except ValueError as exc:
                await ctx.send(str(exc))
                return
            removed = await asyncio.to_thread(
                server_config.clear_guild_config, guild_id, canonical
            )
            _log_config_change(ctx, "clear", canonical, removed=removed)
            if removed:
                await ctx.send(
                    f"✅ Cleared `{canonical}` override; using env/default fallback."
                )
            else:
                await ctx.send(
                    f"No per-server override was set for `{canonical}`."
                )
            return

        if action == "reset":
            target = tokens[1].strip().lower() if len(tokens) > 1 else "all"
            if target in ("all", "*", "everything"):
                removed = await asyncio.to_thread(
                    server_config.clear_guild_config, guild_id, None
                )
                _log_config_change(ctx, "reset", "*", removed=removed)
                if removed:
                    await ctx.send(
                        "✅ Reset all per-server configuration overrides to env/defaults."
                    )
                else:
                    await ctx.send(
                        "No per-server configuration overrides were set."
                    )
                return
            try:
                canonical = server_config.normalize_config_key(target)
            except ValueError as exc:
                await ctx.send(str(exc))
                return
            removed = await asyncio.to_thread(
                server_config.clear_guild_config, guild_id, canonical
            )
            _log_config_change(ctx, "reset", canonical, removed=removed)
            if removed:
                await ctx.send(
                    f"✅ Reset `{canonical}` to env/default fallback."
                )
            else:
                await ctx.send(
                    f"No per-server override was set for `{canonical}`."
                )
            return

        await ctx.send(
            f"Unknown config action `{_safe_label(action, 32)}`. "
            f"Use `{prefix}config` for current values or `{prefix}config help`."
        )

    @config.autocomplete("action")
    async def config_action_autocomplete(self, interaction, current):
        actions = (
            "show",
            "get",
            "keys",
            "set",
            "clear",
            "reset",
            "help",
        )
        await respond_autocomplete(
            interaction, filter_choices([(a, a) for a in actions], current)
        )

    @config.autocomplete("key")
    async def config_key_autocomplete(self, interaction, current):
        try:
            entries = server_config.list_config_keys()
        except Exception:
            entries = []
        choices = [
            (f"{entry['key']} — {entry.get('description', '')[:60]}", entry["key"])
            for entry in entries
            if entry.get("key")
        ]
        await respond_autocomplete(interaction, filter_choices(choices, current))

    @commands.hybrid_command(
        name="ignore_channel",
        aliases=["ignorechannel"],
        description="Ignore a channel for xp, emoji, faction, metrics, or all.",
    )
    @app_commands.describe(
        feature="xp, emoji, faction, metrics, or all",
        target="channel mention, name, or ID",
    )
    @commands.has_permissions(manage_guild=True)
    @commands.guild_only()
    async def ignore_channel(self, ctx, feature: str, target: str):
        """Ignore a channel for xp, emoji, faction, metrics, or all."""
        await self._ignore_scope(ctx, "channel", feature, target)

    @commands.hybrid_command(
        name="ignore_category",
        aliases=["ignorecategory"],
        description="Ignore a category for xp, emoji, faction, metrics, or all.",
    )
    @app_commands.describe(
        feature="xp, emoji, faction, metrics, or all",
        target="category name or ID",
    )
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

    @commands.hybrid_command(
        name="unignore",
        description="Remove an ignore rule for a channel or category.",
    )
    @app_commands.describe(
        scope="channel or category",
        feature="xp, emoji, faction, metrics, or all",
        target="channel/category mention, name, or ID",
    )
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

    @commands.hybrid_command(
        name="ignored",
        description="List this server's ignored channels and categories.",
    )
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

    @ignore_channel.autocomplete("feature")
    @ignore_category.autocomplete("feature")
    @unignore.autocomplete("feature")
    async def ignore_feature_autocomplete(self, interaction, current):
        values = tuple(server_config.IGNORE_FEATURES)
        await respond_autocomplete(
            interaction, filter_choices([(v, v) for v in values], current)
        )

    @unignore.autocomplete("scope")
    async def ignore_scope_autocomplete(self, interaction, current):
        values = tuple(server_config.SCOPE_TYPES)
        await respond_autocomplete(
            interaction, filter_choices([(v, v) for v in values], current)
        )

    @ignore_channel.autocomplete("target")
    async def ignore_channel_target_autocomplete(self, interaction, current):
        guild = getattr(interaction, "guild", None)
        channels = list(getattr(guild, "text_channels", None) or [])[:100]
        choices = [
            (f"#{_safe_label(getattr(c, 'name', ''), 60)}", str(getattr(c, "id", "")))
            for c in channels
            if getattr(c, "id", None) is not None
        ]
        await respond_autocomplete(interaction, filter_choices(choices, current))

    @ignore_category.autocomplete("target")
    async def ignore_category_target_autocomplete(self, interaction, current):
        guild = getattr(interaction, "guild", None)
        categories = list(getattr(guild, "categories", None) or [])[:100]
        choices = [
            (_safe_label(getattr(c, "name", ""), 60), str(getattr(c, "id", "")))
            for c in categories
            if getattr(c, "id", None) is not None
        ]
        await respond_autocomplete(interaction, filter_choices(choices, current))

    @commands.hybrid_command(
        name="privacy",
        aliases=["tracking"],
        description="View or change your tracking and leaderboard visibility opt-outs.",
    )
    @app_commands.describe(
        feature="xp, emoji, faction, metrics, visibility, all, or status/help",
        action="status, on, or off",
        extra="optional extra token for long-form optout syntax",
    )
    async def privacy(self, ctx, feature: str = None, action: str = None, extra: str = None):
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
        tokens = [
            str(token).strip().lower()
            for token in prefix_tokens(ctx, [feature, action, extra])
            if str(token).strip()
        ]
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

    @privacy.autocomplete("feature")
    async def privacy_feature_autocomplete(self, interaction, current):
        values = (
            "status",
            "help",
            *server_config.OPT_OUT_FEATURES,
        )
        await respond_autocomplete(
            interaction, filter_choices([(v, v) for v in values], current)
        )

    @privacy.autocomplete("action")
    async def privacy_action_autocomplete(self, interaction, current):
        values = ("status", "on", "off", "optout", "optin")
        await respond_autocomplete(
            interaction, filter_choices([(v, v) for v in values], current)
        )

    @commands.hybrid_command(
        name="retention",
        description="Show or configure data retention (Manage Server).",
    )
    @app_commands.describe(
        action="show, set, or reset",
        data_type="retention data type or all",
        days="days to keep (0 = keep forever)",
    )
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
        guild_id = _guild_id(ctx)
        mode = str(action or "show").strip().lower()
        if mode in ("show", "list", "status"):
            status = await asyncio.to_thread(
                server_config.retention_status, guild_id=guild_id
            )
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

    @retention.autocomplete("action")
    async def retention_action_autocomplete(self, interaction, current):
        values = ("show", "set", "reset")
        await respond_autocomplete(
            interaction, filter_choices([(v, v) for v in values], current)
        )

    @retention.autocomplete("data_type")
    async def retention_type_autocomplete(self, interaction, current):
        values = (*server_config.RETENTION_DATA_TYPES, "all")
        await respond_autocomplete(
            interaction, filter_choices([(v, v) for v in values], current)
        )

    @retention.autocomplete("days")
    async def retention_days_autocomplete(self, interaction, current):
        values = ("0", "30", "90", "180", "365")
        await respond_autocomplete(
            interaction, filter_choices([(v, v) for v in values], current)
        )

    @commands.hybrid_command(
        name="sweep",
        description="Preview or run a retention sweep (Manage Server).",
    )
    @app_commands.describe(
        target="data type to sweep or all",
        mode="dry-run, preview, or confirm",
    )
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
        guild_id = _guild_id(ctx)
        preview = await asyncio.to_thread(
            server_config.sweep,
            dry_run=True,
            data_types=data_types,
            guild_id=guild_id,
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
                guild_id=guild_id,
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
                guild_id=guild_id,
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

    @sweep.autocomplete("target")
    async def sweep_target_autocomplete(self, interaction, current):
        values = (*server_config.RETENTION_DATA_TYPES, "all")
        await respond_autocomplete(
            interaction, filter_choices([(v, v) for v in values], current)
        )

    @sweep.autocomplete("mode")
    async def sweep_mode_autocomplete(self, interaction, current):
        values = ("dry-run", "confirm")
        await respond_autocomplete(
            interaction, filter_choices([(v, v) for v in values], current)
        )


async def setup(bot):
    await bot.add_cog(ServerConfigCog(bot))
    logger.info("ServerConfigCog loaded.")
