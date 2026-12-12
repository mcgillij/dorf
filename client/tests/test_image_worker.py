import asyncio
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import weakref

from PIL import Image
import pytest

from bot import sdcog


def test_worker_finds_late_avatar_and_survives_failed_writes(monkeypatch):
    manager = Mock()
    manager.update_state.side_effect = OSError("database busy")
    bot = SimpleNamespace(get_cog=Mock(side_effect=[None, manager, manager]))
    monkeypatch.setattr(sdcog, "_missing_image_assets", lambda *_: [])

    async def scenario():
        cog = sdcog.ImageGen(bot)
        cog.process_image_request = AsyncMock()
        try:
            for _ in range(3):
                cog.unified_queue.put_nowait(("spack", {"ctx": SimpleNamespace()}))
            await asyncio.wait_for(cog.unified_queue.join(), timeout=3)
            assert not cog.image_processing_task.done()
            assert cog.process_image_request.await_count == 3
            assert [call.args[0].value for call in manager.update_state.call_args_list] == [
                "drawing", "idle", "drawing", "idle",
            ]
        finally:
            await cog.cog_unload()

    asyncio.run(scenario())


def test_idle_worker_releases_attachment(monkeypatch, tmp_path):
    monkeypatch.setattr(sdcog, "_missing_image_assets", lambda *_: [])
    monkeypatch.setattr(sdcog, "COMFY_INPUT_DIR", tmp_path)

    class Attachment:
        async def read(self):
            return b"image"

    async def scenario():
        cog = sdcog.ImageGen(SimpleNamespace(get_cog=lambda _: None))
        cog.generate_and_send_images = AsyncMock()
        try:
            attachment = Attachment()
            ref = weakref.ref(attachment)
            ctx = SimpleNamespace(message=SimpleNamespace(id=123))
            cog.unified_queue.put_nowait(("photo", {"ctx": ctx, "attachment": attachment, "prompt": "test"}))
            del attachment
            await asyncio.wait_for(cog.unified_queue.join(), timeout=3)
            cog.generate_and_send_images.assert_awaited_once()
            assert ref() is None
        finally:
            await cog.cog_unload()

    monkeypatch.setattr(sdcog, "process_image_data", lambda data: data)
    asyncio.run(scenario())


@pytest.mark.parametrize("stage", ["process_image_data", "save_image_to_input_dir"])
def test_failed_attachment_processing_notifies_requester(monkeypatch, stage):
    monkeypatch.setattr(sdcog, "_missing_image_assets", lambda *_: [])
    monkeypatch.setattr(sdcog, "process_image_data", lambda data: data)
    monkeypatch.setattr(sdcog, stage, Mock(side_effect=OSError("bad input")))

    async def scenario():
        cog = sdcog.ImageGen(SimpleNamespace(get_cog=lambda _: None))
        ctx = SimpleNamespace(message=SimpleNamespace(id=123), send=AsyncMock())
        try:
            cog.unified_queue.put_nowait(("photo", {"ctx": ctx, "attachment": SimpleNamespace(read=AsyncMock(return_value=b"image"))}))
            await asyncio.wait_for(cog.unified_queue.join(), timeout=3)
            ctx.send.assert_awaited_once_with("Image processing failed. Please try again.")
            assert not cog.image_processing_task.done()
        finally:
            await cog.cog_unload()

    asyncio.run(scenario())


@pytest.mark.parametrize("size, expected", [((2048, 1), (1024, 1)), ((1, 2048), (1, 1024)), ((4, 3), (1024, 768))])
def test_image_conversion_keeps_both_dimensions_positive(size, expected):
    encoded = BytesIO()
    with Image.new("RGB", size) as source:
        source.save(encoded, format="PNG")
    with Image.open(BytesIO(sdcog.process_image_data(encoded.getvalue()))) as resized:
        assert resized.size == expected


def test_cancelling_inflight_avatar_write_cannot_restore_drawing(monkeypatch):
    from threading import Event
    from bot import statemanager
    from bot.config import AvatarState

    bot = SimpleNamespace()
    monkeypatch.setattr(statemanager.StateManager, "_initialize_database", lambda self: None)
    manager = bot.statemanager = statemanager.StateManager(bot)
    bot.get_cog = lambda _: manager
    updates = []
    monkeypatch.setattr(statemanager, "update_state", updates.append)
    monkeypatch.setattr(sdcog, "_missing_image_assets", lambda *_: [])
    started, release = Event(), Event()
    write = manager.update_state

    def slow_write(state, **kwargs):
        if state == AvatarState.DRAWING:
            started.set()
            release.wait(timeout=2)
        write(state, **kwargs)

    monkeypatch.setattr(manager, "update_state", slow_write)

    async def scenario():
        cog = sdcog.ImageGen(bot)
        cog.process_image_request = AsyncMock()
        try:
            cog.unified_queue.put_nowait(("spack", {"ctx": SimpleNamespace()}))
            assert await asyncio.to_thread(started.wait, 1)
            closing = asyncio.create_task(cog.cog_unload())
            await asyncio.sleep(0.05)
            release.set()
            await closing
            cog.process_image_request.assert_not_awaited()
        finally:
            release.set()
            await cog.cog_unload()

    asyncio.run(scenario())
    assert updates[-1] == AvatarState.IDLE
