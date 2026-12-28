"""Admin command reporting SQLite schema migration ledger status."""

import logging

from discord.ext import commands

from bot import db
from bot.migrations import migration_status
from bot.utilities import split_message

logger = logging.getLogger(__name__)


def _status_lines() -> list[str]:
    lines = []
    for spec in db.startup_database_specs():
        try:
            status = migration_status(
                spec.path,
                spec.migrations,
                db_name=spec.name,
            )
        except Exception as exc:
            logger.exception("dbstatus failed for %s", spec.name)
            lines.append(f"**{spec.name}**: ERROR {type(exc).__name__}: {exc}")
            continue

        if status.exists:
            summary = (
                f"**{spec.name}**: {status.applied_count}/{status.total_count} applied, "
                f"{status.pending_count} pending"
            )
        else:
            summary = (
                f"**{spec.name}**: not created (0/{status.total_count} applied, "
                f"{status.pending_count} pending)"
            )
        if status.applied:
            latest = status.applied[-1]
            summary += f" | latest v{latest.version} {latest.name} @ {latest.applied_at}"
        if status.problems:
            summary += " | ⚠ " + "; ".join(status.problems)
        lines.append(summary)
        if status.latest_backup:
            lines.append(f"  backup: `{status.latest_backup}`")
    return lines


class DatabaseStatusCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.hybrid_command(
        name="dbstatus",
        description="Admin: show SQLite schema migration ledger status for every bot database.",
    )
    @commands.has_permissions(manage_messages=True)
    async def dbstatus(self, ctx):
        """Show SQLite schema migration ledger status for every bot database."""
        text = "\n".join(_status_lines())
        for chunk in split_message(text):
            await ctx.send(chunk)


async def setup(bot):
    await bot.add_cog(DatabaseStatusCog(bot))
    logger.info("DatabaseStatusCog loaded.")
