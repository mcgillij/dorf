"""Restrict shared, single-server features to the configured Discord guild."""

from discord.ext import commands

from bot import config


def configured_guild_id() -> int | None:
    try:
        guild_id = int(config.GUILD_ID)
    except ValueError:
        return None
    return guild_id if guild_id > 0 else None


def in_configured_guild(guild) -> bool:
    guild_id = configured_guild_id()
    return guild_id is not None and getattr(guild, "id", None) == guild_id


def configured_channel(bot):
    channel = bot.get_channel(config.CHAT_CHANNEL_ID)
    if in_configured_guild(getattr(channel, "guild", None)):
        return channel
    return None


class GuildCog(commands.Cog):
    def cog_check(self, ctx):
        if ctx.guild is None:
            raise commands.NoPrivateMessage()
        return in_configured_guild(ctx.guild)
