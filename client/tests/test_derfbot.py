import asyncio
import signal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest


@pytest.fixture
def process(monkeypatch):
    import derfbot

    def make_bot(name):
        started = asyncio.Event()
        bot = SimpleNamespace(name=name, ws=None, started=started, finished=False)

        async def start(token):
            started.set()
            try:
                await asyncio.Future()
            finally:
                bot.finished = True

        bot.start = AsyncMock(side_effect=start)
        bot.shutdown = AsyncMock()
        return bot

    nic = make_bot("nic_bot")
    derf = make_bot("derfbot")
    redis_close = AsyncMock()
    monkeypatch.setattr(derfbot, "NicBot", Mock(return_value=nic))
    monkeypatch.setattr(derfbot, "DerfBot", Mock(return_value=derf))
    monkeypatch.setattr(derfbot, "ensure_sqlite_pragmas", Mock())
    monkeypatch.setattr(derfbot, "startup_database_specs", Mock(return_value=()))
    monkeypatch.setattr(derfbot, "setup_logging", Mock())
    monkeypatch.setattr(derfbot, "async_redis_client", SimpleNamespace(aclose=redis_close))

    def signal_handlers():
        loop = asyncio.get_running_loop()
        callbacks = {}
        monkeypatch.setattr(loop, "add_signal_handler", callbacks.__setitem__)
        monkeypatch.setattr(loop, "remove_signal_handler", callbacks.pop)
        return callbacks

    return SimpleNamespace(
        main=derfbot.main,
        nic=nic,
        derf=derf,
        redis_close=redis_close,
        signal_handlers=signal_handlers,
        nic_factory=derfbot.NicBot,
        derf_factory=derfbot.DerfBot,
    )


def test_failed_login_closes_both_bots_and_propagates_error(process):
    from discord import LoginFailure

    failure = LoginFailure("invalid test token")

    async def fail_login(token):
        await process.derf.started.wait()
        raise failure

    async def close_peer():
        assert process.derf.finished

    process.nic.start.side_effect = fail_login
    process.derf.shutdown.side_effect = close_peer

    async def scenario():
        callbacks = process.signal_handlers()
        with pytest.raises(LoginFailure) as caught:
            await asyncio.wait_for(process.main(), timeout=1)
        assert caught.value is failure
        assert not callbacks

    asyncio.run(scenario())
    assert "nic_bot" in failure.__notes__[0]
    process.nic.shutdown.assert_awaited_once()
    process.derf.shutdown.assert_awaited_once()
    process.redis_close.assert_awaited_once()


def test_unexpected_clean_gateway_exit_is_a_process_failure(process):
    async def leave_gateway(token):
        await process.nic.started.wait()

    process.derf.start.side_effect = leave_gateway

    async def scenario():
        process.signal_handlers()
        with pytest.raises(RuntimeError, match="stopped without a shutdown signal: derfbot"):
            await asyncio.wait_for(process.main(), timeout=1)

    asyncio.run(scenario())
    assert process.nic.finished
    process.nic.shutdown.assert_awaited_once()
    process.derf.shutdown.assert_awaited_once()


@pytest.mark.parametrize("received", [signal.SIGTERM, signal.SIGINT])
def test_signal_keeps_gateway_open_for_voice_cleanup_and_cancels_login(process, received):
    process.derf.ws = SimpleNamespace(open=True)

    async def close_login():
        assert process.nic.finished

    async def close_gateway():
        assert not process.derf.finished
        process.derf.ws.open = False

    process.nic.shutdown.side_effect = close_login
    process.derf.shutdown.side_effect = close_gateway

    async def scenario():
        callbacks = process.signal_handlers()
        main = asyncio.create_task(process.main())
        await asyncio.wait_for(process.nic.started.wait(), timeout=1)
        await asyncio.wait_for(process.derf.started.wait(), timeout=1)
        callbacks[received]()

        await asyncio.wait_for(main, timeout=1)

        assert not callbacks
        assert asyncio.all_tasks() == {asyncio.current_task()}

    asyncio.run(scenario())
    assert process.derf.finished
    process.nic.shutdown.assert_awaited_once()
    process.derf.shutdown.assert_awaited_once()
    process.redis_close.assert_awaited_once()
    assert process.nic_factory.call_args.kwargs["room_playback"] is (
        process.derf_factory.call_args.kwargs["room_playback"]
    )


def test_shutdown_failure_still_closes_the_other_bot_and_redis(process):
    failure = RuntimeError("voice disconnect failed")
    process.nic.shutdown.side_effect = failure

    async def scenario():
        callbacks = process.signal_handlers()
        main = asyncio.create_task(process.main())
        await asyncio.wait_for(process.nic.started.wait(), timeout=1)
        callbacks[signal.SIGTERM]()

        with pytest.raises(RuntimeError, match="did not shut down cleanly") as caught:
            await asyncio.wait_for(main, timeout=1)
        assert caught.value.__cause__ is failure

    asyncio.run(scenario())
    process.derf.shutdown.assert_awaited_once()
    process.redis_close.assert_awaited_once()


def test_cancelling_gateway_close_does_not_interrupt_shared_bot_shutdown(monkeypatch):
    from discord.ext.commands import Bot

    from bot.bots import BaseBot

    discord_close = AsyncMock()
    monkeypatch.setattr(Bot, "close", discord_close)

    async def scenario():
        bot = BaseBot("testbot", "!", "derf")
        closing_voice = asyncio.Event()
        release_voice = asyncio.Event()

        async def close_voice():
            closing_voice.set()
            await release_voice.wait()

        voice_close = AsyncMock(side_effect=close_voice)
        monkeypatch.setattr(bot.voice_session, "close", voice_close)
        worker = asyncio.create_task(asyncio.Event().wait())
        bot._worker_tasks.append(worker)
        gateway_close = asyncio.create_task(bot.close())
        await asyncio.wait_for(closing_voice.wait(), timeout=1)
        assert worker.cancelled()

        gateway_close.cancel()
        with pytest.raises(asyncio.CancelledError):
            await gateway_close

        late_worker = Mock()
        bot.spawn_workers([("late-worker", late_worker)])
        release_voice.set()
        await asyncio.wait_for(bot.shutdown(), timeout=1)
        await bot.close()

        assert not bot._worker_tasks
        late_worker.assert_not_called()
        voice_close.assert_awaited_once()
        discord_close.assert_awaited_once()

    asyncio.run(scenario())
