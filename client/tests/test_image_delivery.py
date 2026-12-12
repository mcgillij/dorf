import asyncio
import json
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from PIL import Image

from bot import sdcog


@pytest.fixture
def remote(monkeypatch):
    worker = sdcog.ImageGen.__new__(sdcog.ImageGen)
    worker.server_address = "unused"
    worker.client_id = "client"
    worker.queue_prompt = AsyncMock(return_value={"prompt_id": "mine"})
    worker.get_history = AsyncMock(return_value={"mine": {"outputs": {
        "node": {"images": [{"filename": "a", "subfolder": "", "type": "output"}]}
    }}})
    connection = MagicMock()
    socket = connection.__aenter__.return_value
    monkeypatch.setattr(sdcog.websockets, "connect", Mock(return_value=connection))
    return worker, socket


def event(name, uid="mine"):
    return json.dumps({"type": name, "data": {"prompt_id": uid}})


@pytest.mark.parametrize("name", ["execution_error", "execution_interrupted"])
def test_only_matching_terminal_event_ends_the_job(remote, name):
    worker, socket = remote
    socket.recv = AsyncMock(side_effect=[b"preview", event("execution_success", "other"), event(name)])
    with pytest.raises(RuntimeError, match=name):
        asyncio.run(worker.get_images({}))
    worker.get_history.assert_not_called()


def test_overall_timeout_applies_to_silent_socket(monkeypatch, remote):
    worker, socket = remote
    monkeypatch.setenv("COMFY_OVERALL_TIMEOUT_S", "0.05")
    socket.recv = asyncio.Event().wait

    async def check():
        task = asyncio.create_task(worker.get_images({}))
        done, _ = await asyncio.wait([task], timeout=1)
        assert task in done
        with pytest.raises(TimeoutError):
            await task

    asyncio.run(check())


def test_matching_success_still_requires_images(remote):
    worker, socket = remote
    socket.recv = AsyncMock(return_value=event("execution_success"))
    worker.get_image = AsyncMock(return_value=b"image")
    assert asyncio.run(worker.get_images({})) == {"node": [b"image"]}
    worker.get_history.return_value = {}
    with pytest.raises(RuntimeError, match="no output"):
        asyncio.run(worker.get_images({}))


def test_download_validates_status_and_image(monkeypatch, remote):
    worker, _ = remote
    http = MagicMock()
    http.__aenter__.return_value = http
    response = http.get.return_value.__aenter__.return_value
    monkeypatch.setattr(sdcog.aiohttp, "ClientSession", Mock(return_value=http))
    response.status = 500
    response.read = AsyncMock(return_value=b"not an image")
    with pytest.raises(RuntimeError, match="500"):
        asyncio.run(worker.get_image("a", "", "output"))
    response.read.assert_not_called()
    response.status = 200
    with pytest.raises(OSError):
        asyncio.run(worker.get_image("a", "", "output"))
    output = BytesIO()
    Image.new("RGB", (2, 2)).save(output, "PNG")
    response.read.return_value = output.getvalue()
    assert asyncio.run(worker.get_image("a", "", "output")) == output.getvalue()


def test_partial_upload_failure_never_announces_success(remote, monkeypatch):
    worker, _ = remote
    monkeypatch.setattr(sdcog, "_read_json", lambda _: {})
    worker.update_prompt = Mock()
    worker.get_images = AsyncMock(return_value={"node": [b"first", b"second"]})
    send = AsyncMock(side_effect=[None, OSError("failed"), None])
    message = SimpleNamespace(channel=SimpleNamespace(send=send))
    asyncio.run(worker.generate_and_send_images("a", message))
    assert send.await_count == 3
    assert "failed" in send.await_args.args[0]
    assert not any("Done" in str(call.args) for call in send.await_args_list)
