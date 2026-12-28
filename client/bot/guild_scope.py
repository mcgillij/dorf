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
    if guild_id is not None and getattr(guild, "id", None) == guild_id:
        return True
    gid = getattr(guild, "id", None)
    if gid is None:
        return False
    from bot import server_config

    return server_config.guild_is_active(gid)


def configured_channel(bot, guild_id=None):
    from bot import server_config

    target_guild_id = configured_guild_id() if guild_id is None else guild_id
    channel_id = server_config.get_chat_channel_id(target_guild_id)
    if channel_id is None:
        return None
    channel = bot.get_channel(channel_id)
    if channel is None:
        return None
    channel_guild = getattr(channel, "guild", None)
    if target_guild_id is not None:
        if getattr(channel_guild, "id", None) != target_guild_id:
            return None
        if not server_config.guild_is_active(target_guild_id):
            return None
        return channel
    if in_configured_guild(channel_guild):
        return channel
    return None


def configured_voice_channel(bot, guild_id=None):
    from bot import server_config

    target_guild_id = configured_guild_id() if guild_id is None else guild_id
    channel_id = server_config.get_voice_channel_id(target_guild_id)
    if channel_id is None:
        return None
    channel = bot.get_channel(channel_id)
    if channel is None:
        return None
    channel_guild = getattr(channel, "guild", None)
    if target_guild_id is not None:
        if getattr(channel_guild, "id", None) != target_guild_id:
            return None
        if not server_config.guild_is_active(target_guild_id):
            return None
        return channel
    if in_configured_guild(channel_guild):
        return channel
    return None


class GuildCog(commands.Cog):
    def cog_check(self, ctx):
        if ctx.guild is None:
            raise commands.NoPrivateMessage()
        return in_configured_guild(ctx.guild)
