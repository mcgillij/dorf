"""Derfbot, the logical iteration of DORFBOT"""

import asyncio
import logging
import signal

from bot.bots import DerfBot, NicBot
from bot.log_config import setup_logging
from bot.config import NIC_DISCORD_BOT_TOKEN, DISCORD_BOT_TOKEN
from bot.db import ensure_sqlite_pragmas, startup_database_specs
from bot.migrations import migrate_databases
from bot.redis_client import async_redis_client
from bot.voice_session import RoomPlayback

logger = logging.getLogger(__name__)


async def main():
    setup_logging()
    ensure_sqlite_pragmas()
    migration_report = migrate_databases(startup_database_specs())
    logger.info("sqlite migration report: %s", migration_report.summary())
    if migration_report.failures:
        failed = ", ".join(spec.name for spec, _ in migration_report.failures)
        raise RuntimeError(
            f"SQLite schema migrations failed for {failed}; refusing to start."
        )
    room_playback = RoomPlayback()
    bots = (
        (NicBot(room_playback=room_playback), NIC_DISCORD_BOT_TOKEN),
        (DerfBot(room_playback=room_playback), DISCORD_BOT_TOKEN),
    )
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    signals = (signal.SIGINT, signal.SIGTERM)
    for sig in signals:
        loop.add_signal_handler(sig, stop.set)

    logger.info("derfbot starting: logging in both bots.")
    bot_tasks = tuple(asyncio.create_task(bot.start(token), name=bot.name) for bot, token in bots)
    stop_task = asyncio.create_task(stop.wait())
    tasks = (*bot_tasks, stop_task)
    shutdown_errors = []

    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if stop_task in done:
            logger.info("Shutdown signal received. Closing both Discord bots.")
    finally:
        try:
            # Cancel unfinished logins before closing HTTP. Established
            # gateways must keep polling to acknowledge voice disconnects.
            connecting = [
                task
                for (bot, _), task in zip(bots, bot_tasks, strict=True)
                if not task.done() and (bot.ws is None or not bot.ws.open)
            ]
            for task in connecting:
                task.cancel()
            await asyncio.gather(*connecting, return_exceptions=True)
            shutdowns = await asyncio.gather(
                *(bot.shutdown() for bot, _ in bots), return_exceptions=True
            )
            for (bot, _), error in zip(bots, shutdowns, strict=True):
                if isinstance(error, BaseException):
                    logger.error("%s shutdown failed", bot.name, exc_info=error)
                    shutdown_errors.append(error)
            try:
                await async_redis_client.aclose()
            except Exception as error:
                logger.exception("Redis queue client shutdown failed")
                shutdown_errors.append(error)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            results = await asyncio.gather(*tasks, return_exceptions=True)
            for sig in signals:
                loop.remove_signal_handler(sig)

    for task, result in zip(bot_tasks, results[:-1], strict=True):
        if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
            result.add_note(f"Discord bot {task.get_name()} failed while running.")
            raise result
    if stop_task not in done:
        names = ", ".join(task.get_name() for task in bot_tasks if task in done)
        raise RuntimeError(f"Discord bot stopped without a shutdown signal: {names}")
    if shutdown_errors:
        raise RuntimeError("Discord bot process did not shut down cleanly") from shutdown_errors[0]


if __name__ == "__main__":
    asyncio.run(main())
