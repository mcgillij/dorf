"""Discord administration commands for DORF SQLite datasets.

Admin commands (`Manage Server` or the configured owner) are restricted to the
configured guild and default to filtering guild-scoped data (quotes and macros)
to that guild. Installation-wide datasets (XP, emoji, factions) cannot be split
by guild and are shown/exported/reset in full.

Commands:
  data status
  data export [scope]
  data import [replace]   (with an attached JSON export)
  data reset <scope>

Scopes: xp, emoji, factions, quotes, macros, all.

Imports and resets validate first, show a preview and require an invoker-only
confirmation button, create a SQLite backup before changing data, and roll
back on failure. Exports are delivered by DM when possible (channel fallback)
and capped at 8 MiB. File contents are never logged.
"""

from __future__ import annotations

import asyncio
import inspect
import io
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

import discord
from discord.ext import commands

from bot import config
from bot import data_admin as core
from bot.guild_scope import GuildCog, configured_guild_id
from bot.ui import ConfirmView, send_confirmation
from bot.utilities import split_message

logger = logging.getLogger(__name__)


def _prefix(ctx) -> str:
    return str(getattr(ctx, "prefix", None) or "!")


def _safe_name(value, limit: int = 64) -> str:
    text = " ".join(str(value or "").split())
    text = discord.utils.escape_mentions(text)
    if len(text) > limit:
        text = text[: max(1, limit - 1)] + "…"
    return text


def _safe_error(exc, limit: int = 300) -> str:
    return _safe_name(str(exc), limit)


def _data_help(prefix: str) -> str:
    scopes = ", ".join(core.SCOPES)
    return (
        "Administer DORF SQLite data. Requires Manage Server (or configured owner) "
        "in the configured server.\n"
        f"Usage: `{prefix}data status`, `{prefix}data export [scope]`, "
        f"`{prefix}data import [replace]` (attach a JSON export), "
        f"`{prefix}data reset <scope>`.\n"
        f"Scopes: {scopes}, all.\n"
        "Guild-scoped tables (quotes, macros) use this server; XP, emoji and "
        "factions are installation-wide."
    )


def _has_manage_guild(ctx) -> bool:
    permissions = getattr(getattr(ctx, "author", None), "guild_permissions", None)
    if permissions is None:
        permissions = getattr(ctx, "guild_permissions", None)
    if isinstance(permissions, dict):
        return bool(permissions.get("manage_guild", False))
    return bool(getattr(permissions, "manage_guild", False))


def _is_admin(ctx) -> bool:
    author = getattr(ctx, "author", None)
    author_id = getattr(author, "id", None)
    try:
        author_int = int(author_id)
    except (TypeError, ValueError):
        author_int = 0
    if author_int and config.discord_diagnostics_allowed(author_int):
        return True
    return _has_manage_guild(ctx)


def _data_admin_check(ctx):
    if getattr(ctx, "guild", None) is None:
        raise commands.NoPrivateMessage()
    configured = configured_guild_id()
    if configured is None:
        raise commands.CheckFailure(
            "Set GUILD_ID to the server ID before using data commands."
        )
    try:
        guild_id = int(getattr(ctx.guild, "id", 0) or 0)
    except (TypeError, ValueError):
        guild_id = 0
    if guild_id != configured:
        raise commands.CheckFailure(
            "Data commands are restricted to the configured server."
        )
    if not _is_admin(ctx):
        raise commands.CheckFailure(
            "You need Manage Server permission (or be the configured owner) "
            "to use data commands."
        )
    return True


def _json_file(raw: bytes, filename: str) -> discord.File:
    return discord.File(io.BytesIO(raw), filename=filename)


def _bounded_prompt(lines: list[str], limit: int = 1900) -> str:
    text = "\n".join(lines)
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 1)] + "…"


class DataAdminCog(GuildCog):
    def __init__(self, bot, client_dir=None, backup_dir=None):
        self.bot = bot
        self.client_dir = (
            Path(client_dir)
            if client_dir is not None
            else Path(__file__).resolve().parents[1]
        )
        self.backup_dir = Path(backup_dir) if backup_dir is not None else None
        prefix = getattr(bot, "command_prefix", None)
        if not isinstance(prefix, str) or not prefix:
            prefix = "!"
        self.data.help = _data_help(prefix)

    async def _send(self, ctx, text: str) -> None:
        for chunk in split_message(str(text or "")):
            await ctx.send(chunk, allowed_mentions=discord.AllowedMentions.none())

    def _guild_filter(self, ctx) -> int:
        configured = configured_guild_id()
        return configured if configured is not None else 0

    def _admin_error(self, ctx) -> str | None:
        prefix = _prefix(ctx)
        if getattr(ctx, "guild", None) is None:
            return "Data commands only work in a server."
        configured = configured_guild_id()
        if configured is None:
            return (
                "Set `GUILD_ID` to this server's ID before using "
                f"`{prefix}data`."
            )
        try:
            guild_id = int(getattr(ctx.guild, "id", 0) or 0)
        except (TypeError, ValueError):
            guild_id = 0
        if guild_id != configured:
            return "Data commands are restricted to the configured server."
        if not _is_admin(ctx):
            return (
                "You need the Manage Server permission (or be the configured "
                f"owner) to use `{prefix}data`."
            )
        return None

    def _logger_prefix(self, ctx) -> str:
        author_id = getattr(getattr(ctx, "author", None), "id", "unknown")
        guild = getattr(ctx, "guild", None)
        guild_id = getattr(guild, "id", "unknown")
        return f"actor_id={author_id} guild_id={guild_id}"

    # ------------------------------------------------------------------
    # Formatting
    # ------------------------------------------------------------------

    def _format_status(self, result: dict) -> str:
        backup = result["backup"]
        lines = [
            "**Data status** "
            f"(guild filter: {result['guild_id'] or 'none'}; "
            f"backups: {backup['count']}, latest: {backup['latest'] or 'none'})"
        ]
        for scope in core.SCOPES:
            entry = result["scopes"].get(scope)
            if entry is None:
                continue
            rows = ", ".join(
                f"{table}={count}"
                for table, count in sorted(entry["row_counts"].items())
            )
            schema = entry["schema"]
            schema_text = (
                f"{schema['applied']}/{schema['applied'] + schema['pending']}"
            )
            if schema["problems"]:
                schema_text += f" ({len(schema['problems'])} problem(s))"
            lines.append(
                f"`{scope}` {entry['database']} "
                f"{'ok' if entry['exists'] else 'missing'} "
                f"size={entry['size_bytes']}B rows=({rows}) "
                f"schema={schema_text} backups={entry['latest_backup'] or 'none'}"
            )
        warnings = result.get("warnings", [])
        if warnings:
            lines.append(f"Warnings: {len(warnings)}")
        return _bounded_prompt(lines)

    def _format_counts(self, counts: dict, limit: int = 6) -> list[str]:
        lines: list[str] = []
        for scope in sorted(counts):
            parts = []
            for table in sorted(counts[scope]):
                value = counts[scope][table]
                if isinstance(value, dict):
                    bits = [
                        f"{key}={count}"
                        for key, count in sorted(value.items())
                        if count
                    ]
                    parts.append(f"{table}(" + (",".join(bits) if bits else "0") + ")")
                else:
                    parts.append(f"{table}={value}")
            lines.append(f"{scope}: " + ", ".join(parts))
            if len(lines) >= limit:
                break
        return lines

    def _format_import_preview(self, preview: dict) -> str:
        totals = preview["totals"]
        lines = [
            f"**Import preview** scopes={','.join(preview['scopes'])} "
            f"mode={preview['mode']} guild_filter={preview['guild_id']}",
            f"Rows: imported={totals['imported']} skipped={totals['skipped']} "
            f"deleted={totals['deleted']}",
        ]
        lines.extend(self._format_counts(preview["counts"]))
        if preview.get("warnings"):
            lines.append(f"Warnings: {len(preview['warnings'])}")
        lines.append(
            "A SQLite backup will be created first. Only the requester can confirm "
            "within 60 seconds; nothing has been changed yet."
        )
        return _bounded_prompt(lines)

    def _format_import_result(self, result: dict, actor: str) -> str:
        totals = result["totals"]
        lines = [
            f"Import complete ({actor}): scopes={','.join(result['scopes'])} "
            f"mode={result['mode']} guild_filter={result['guild_id']}",
            f"Rows: imported={totals['imported']} skipped={totals['skipped']} "
            f"deleted={totals['deleted']}",
        ]
        lines.extend(self._format_counts(result["counts"]))
        if result.get("backups"):
            lines.append(f"Backups created: {len(result['backups'])}")
        if result.get("warnings"):
            lines.append(f"Warnings: {len(result['warnings'])}")
        return _bounded_prompt(lines)

    def _format_reset_preview(self, preview: dict) -> str:
        lines = [
            f"**Reset preview** scopes={','.join(preview['scopes'])} "
            f"guild_filter={preview['guild_id']}",
            f"Rows to delete: {preview['totals']['deleted']}",
        ]
        lines.extend(self._format_counts(preview["counts"]))
        if preview.get("warnings"):
            lines.append(f"Warnings: {len(preview['warnings'])}")
        lines.append(
            "A SQLite backup will be created first. Only the requester can confirm "
            "within 60 seconds; nothing has been changed yet."
        )
        return _bounded_prompt(lines)

    def _format_reset_result(self, result: dict, actor: str) -> str:
        lines = [
            f"Reset complete ({actor}): scopes={','.join(result['scopes'])} "
            f"guild_filter={result['guild_id']}",
            f"Rows deleted: {result['totals']['deleted']}",
        ]
        lines.extend(self._format_counts(result["counts"]))
        if result.get("backups"):
            lines.append(f"Backups created: {len(result['backups'])}")
        if result.get("warnings"):
            lines.append(f"Warnings: {len(result['warnings'])}")
        return _bounded_prompt(lines)

    # ------------------------------------------------------------------
    # Subcommands
    # ------------------------------------------------------------------

    async def _cmd_status(self, ctx) -> None:
        guild_id = self._guild_filter(ctx)
        try:
            result = await asyncio.to_thread(
                core.status,
                self.client_dir,
                "all",
                guild_id=guild_id,
                backup_dir=self.backup_dir,
            )
        except core.DataAdminError as exc:
            logger.warning(
                "data_admin.status_failed %s error=%s",
                self._logger_prefix(ctx),
                type(exc).__name__,
            )
            await self._send(ctx, "Could not read data status.")
            return
        except Exception as exc:
            logger.warning(
                "data_admin.status_failed %s error=%s",
                self._logger_prefix(ctx),
                type(exc).__name__,
            )
            await self._send(ctx, "Could not read data status.")
            return
        await self._send(ctx, self._format_status(result))

    async def _cmd_export(self, ctx, rest: str) -> None:
        prefix = _prefix(ctx)
        scope_text = rest.strip() or "all"
        try:
            scopes = core.resolve_scopes(scope_text)
        except core.DataAdminValidationError:
            await self._send(
                ctx,
                f"Unknown scope. Use `{prefix}data export [{', '.join(core.SCOPES)}, all]`.",
            )
            return
        guild_id = self._guild_filter(ctx)
        try:
            payload = await asyncio.to_thread(
                core.export_data,
                self.client_dir,
                scopes,
                guild_id=guild_id,
                source="discord",
            )
            raw = core.serialize_export(payload)
        except Exception as exc:
            logger.warning(
                "data_admin.export_failed %s error=%s",
                self._logger_prefix(ctx),
                type(exc).__name__,
            )
            await self._send(ctx, "Could not create the export.")
            return
        if len(raw) > core.MAX_EXPORT_BYTES:
            await self._send(
                ctx,
                f"Export is too large for Discord ({len(raw)} bytes; limit "
                f"{core.MAX_EXPORT_BYTES}). Use `scripts/data_admin.py export` "
                "on the host instead.",
            )
            return
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        filename = f"dorf-export-{'+'.join(scopes)}-{stamp}.json"
        summary = (
            f"DORF data export: scopes={','.join(payload['scopes'])} "
            f"guild_filter={payload['guild_id']}"
        )
        author = getattr(ctx, "author", None)
        sent_dm = False
        if callable(getattr(author, "send", None)):
            try:
                await author.send(
                    content=summary,
                    file=_json_file(raw, filename),
                )
                sent_dm = True
            except Exception as exc:
                logger.warning(
                    "data_admin.export_dm_failed %s error=%s",
                    self._logger_prefix(ctx),
                    type(exc).__name__,
                )
        if sent_dm:
            await self._send(
                ctx,
                f"Export sent to your DMs ({len(raw)} bytes; "
                f"scopes={','.join(payload['scopes'])}).",
            )
            return
        try:
            await ctx.send(
                summary + " (DM unavailable; posting here.)",
                file=_json_file(raw, filename),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except Exception as exc:
            logger.warning(
                "data_admin.export_delivery_failed %s error=%s",
                self._logger_prefix(ctx),
                type(exc).__name__,
            )
            await self._send(ctx, "Could not deliver the export file.")

    async def _read_import_attachment(self, ctx):
        attachments = getattr(getattr(ctx, "message", None), "attachments", None) or []
        if not attachments:
            return None, "Attach a JSON export file to use `data import`."
        attachment = next(
            (
                item
                for item in attachments
                if str(getattr(item, "filename", "")).lower().endswith(".json")
            ),
            attachments[0],
        )
        size = getattr(attachment, "size", None)
        if isinstance(size, int) and size > core.MAX_EXPORT_BYTES:
            return None, "Attachment is too large (limit 8 MiB)."
        reader = getattr(attachment, "read", None)
        if not callable(reader):
            return None, "Could not read the attached file."
        try:
            content = reader()
            if inspect.isawaitable(content):
                content = await content
            maybe_size = getattr(attachment, "size", None)
            if isinstance(maybe_size, int) and maybe_size > core.MAX_EXPORT_BYTES:
                return None, "Attachment is too large (limit 8 MiB)."
            if isinstance(content, str):
                raw = content.encode("utf-8")
            else:
                raw = bytes(content)
        except Exception as exc:
            logger.warning(
                "data_admin.import_read_failed %s error=%s",
                self._logger_prefix(ctx),
                type(exc).__name__,
            )
            return None, "Could not read the attached file."
        if len(raw) > core.MAX_EXPORT_BYTES:
            return None, "Attachment is too large (limit 8 MiB)."
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return None, "Attachment must be UTF-8 JSON."
        try:
            return json.loads(text), None
        except json.JSONDecodeError:
            return None, "Attachment is not valid JSON."

    async def _cmd_import(self, ctx, rest: str) -> None:
        prefix = _prefix(ctx)
        raw_option = rest.strip().lower()
        if raw_option in ("", "merge", "--merge"):
            replace = False
        elif raw_option in ("replace", "--replace"):
            replace = True
        else:
            await self._send(
                ctx,
                f"Usage: `{prefix}data import [replace]` with a JSON export attached.",
            )
            return
        payload, error = await self._read_import_attachment(ctx)
        if error:
            await self._send(ctx, error)
            return
        guild_id = self._guild_filter(ctx)
        try:
            preview = await asyncio.to_thread(
                core.plan_import,
                self.client_dir,
                payload,
                guild_id=guild_id,
                replace=replace,
            )
        except core.DataAdminValidationError as exc:
            await self._send(ctx, f"Import validation failed: {_safe_error(exc)}")
            return
        except Exception as exc:
            logger.warning(
                "data_admin.import_validate_failed %s error=%s",
                self._logger_prefix(ctx),
                type(exc).__name__,
            )
            await self._send(ctx, "Could not validate the import.")
            return

        async def on_confirm(_interaction):
            try:
                result = await asyncio.to_thread(
                    core.import_data,
                    self.client_dir,
                    payload,
                    guild_id=guild_id,
                    replace=replace,
                    backup_dir=self.backup_dir,
                )
            except core.DataAdminValidationError as exc:
                return f"Import validation failed: {_safe_error(exc)}"
            except core.DataAdminError as exc:
                logger.warning(
                    "data_admin.import_failed %s error=%s",
                    self._logger_prefix(ctx),
                    type(exc).__name__,
                )
                return f"Import failed; changes were rolled back: {_safe_error(exc)}"
            except Exception as exc:
                logger.warning(
                    "data_admin.import_failed %s error=%s",
                    self._logger_prefix(ctx),
                    type(exc).__name__,
                )
                return "Import failed; changes were rolled back."
            logger.info(
                "data_admin.discord_import %s scopes=%s mode=%s imported=%s "
                "deleted=%s backups=%s",
                self._logger_prefix(ctx),
                ",".join(result["scopes"]),
                result["mode"],
                result["totals"]["imported"],
                result["totals"]["deleted"],
                len(result.get("backups") or []),
            )
            actor = _safe_name(
                getattr(getattr(ctx, "author", None), "display_name", None)
                or getattr(getattr(ctx, "author", None), "name", None)
                or "unknown"
            )
            return self._format_import_result(result, actor)

        view = ConfirmView(
            ctx,
            on_confirm=on_confirm,
            cancel_message="Import cancelled; no changes were made.",
            timeout=60,
        )
        await send_confirmation(ctx, self._format_import_preview(preview), view)

    async def _cmd_reset(self, ctx, rest: str) -> None:
        prefix = _prefix(ctx)
        scope_text = rest.strip()
        if not scope_text:
            await self._send(
                ctx,
                f"Usage: `{prefix}data reset <{', '.join(core.SCOPES)}, all>`",
            )
            return
        try:
            scopes = core.resolve_scopes(scope_text)
        except core.DataAdminValidationError:
            await self._send(
                ctx,
                f"Unknown scope. Use `{prefix}data reset <{', '.join(core.SCOPES)}, all>`.",
            )
            return
        guild_id = self._guild_filter(ctx)
        try:
            preview = await asyncio.to_thread(
                core.reset_data,
                self.client_dir,
                scopes,
                guild_id=guild_id,
                dry_run=True,
            )
        except core.DataAdminError:
            await self._send(ctx, "Could not prepare the reset preview.")
            return
        except Exception as exc:
            logger.warning(
                "data_admin.reset_preview_failed %s error=%s",
                self._logger_prefix(ctx),
                type(exc).__name__,
            )
            await self._send(ctx, "Could not prepare the reset preview.")
            return

        async def on_confirm(_interaction):
            try:
                result = await asyncio.to_thread(
                    core.reset_data,
                    self.client_dir,
                    scopes,
                    guild_id=guild_id,
                    backup_dir=self.backup_dir,
                )
            except core.DataAdminError as exc:
                logger.warning(
                    "data_admin.reset_failed %s error=%s",
                    self._logger_prefix(ctx),
                    type(exc).__name__,
                )
                return f"Reset failed; changes were rolled back: {_safe_error(exc)}"
            except Exception as exc:
                logger.warning(
                    "data_admin.reset_failed %s error=%s",
                    self._logger_prefix(ctx),
                    type(exc).__name__,
                )
                return "Reset failed; changes were rolled back."
            logger.info(
                "data_admin.discord_reset %s scopes=%s guild_filter=%s deleted=%s "
                "backups=%s",
                self._logger_prefix(ctx),
                ",".join(result["scopes"]),
                result["guild_id"],
                result["totals"]["deleted"],
                len(result.get("backups") or []),
            )
            actor = _safe_name(
                getattr(getattr(ctx, "author", None), "display_name", None)
                or getattr(getattr(ctx, "author", None), "name", None)
                or "unknown"
            )
            return self._format_reset_result(result, actor)

        view = ConfirmView(
            ctx,
            on_confirm=on_confirm,
            cancel_message="Reset cancelled; no changes were made.",
            timeout=60,
        )
        await send_confirmation(ctx, self._format_reset_preview(preview), view)

    # ------------------------------------------------------------------
    # Command entry point
    # ------------------------------------------------------------------

    @commands.command(name="data", aliases=["dataadmin"])
    @commands.check(_data_admin_check)
    async def data(self, ctx, *, args: str = ""):
        """Administer SQLite data: status, export, import, reset.

        Usage: `data status`, `data export [scope]`, `data import [replace]`
        with a JSON export attached, `data reset <scope>`.
        Scopes: xp, emoji, factions, quotes, macros, all.
        Requires Manage Server (or configured owner) in the configured server.
        """
        prefix = _prefix(ctx)
        self.data.help = _data_help(prefix)
        error = self._admin_error(ctx)
        if error:
            await self._send(ctx, error)
            return
        raw = str(args or "").strip()
        if not raw or raw.lower() in ("help", "usage"):
            await self._send(ctx, _data_help(prefix))
            return
        parts = raw.split(None, 1)
        sub = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""
        if sub == "status":
            await self._cmd_status(ctx)
        elif sub == "export":
            await self._cmd_export(ctx, rest)
        elif sub == "import":
            await self._cmd_import(ctx, rest)
        elif sub == "reset":
            await self._cmd_reset(ctx, rest)
        else:
            await self._send(
                ctx,
                f"Unknown data option `{_safe_name(sub, 32)}`.\n" + _data_help(prefix),
            )


async def setup(bot):
    await bot.add_cog(DataAdminCog(bot))
    logger.info("DataAdminCog loaded.")
