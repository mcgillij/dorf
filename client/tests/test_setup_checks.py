import asyncio
import io
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from scripts import check_stack


@pytest.mark.parametrize("redis_ok", [True, False])
def test_api_ready_requires_redis_ping_even_when_http_succeeds(monkeypatch, redis_ok):
    response = io.BytesIO(json.dumps({"status": "ok", "redis": redis_ok}).encode())
    response.status = 200
    monkeypatch.setattr(check_stack, "urlopen", lambda *args, **kwargs: response)

    assert check_stack.api_ready() is redis_ok


@pytest.mark.parametrize("api_healthy,local_pid", [(True, True), (False, True), (True, False)])
def test_stack_check_reports_every_service_and_returns_failure(
    monkeypatch, tmp_path, capsys, api_healthy, local_pid
):
    (tmp_path / "models").mkdir()
    (tmp_path / "models/ggml-base.en.bin").write_bytes(b"model")
    monkeypatch.setattr(check_stack, "CLIENT_DIR", tmp_path)
    monkeypatch.setattr(check_stack, "redis_ready", lambda: True)
    monkeypatch.setattr(check_stack, "whisper_ready", lambda: True)
    apps = {"bot": {1}, "worker": {2}, "api": {3} if local_pid else set()}
    monkeypatch.setattr(check_stack, "checkout_app_pids", lambda _: apps)
    monkeypatch.setattr(check_stack, "api_ready", lambda: api_healthy)

    assert check_stack.main() == (0 if api_healthy and local_pid else 1)

    output = capsys.readouterr().out.splitlines()
    assert len(output) == 7
    assert output[-2].split()[-1] == ("OK" if local_pid else "FAIL")
    assert output[-1].split()[-1] == ("OK" if api_healthy else "FAIL")


def test_ready_waits_for_redis_and_uses_configured_whisper_url(monkeypatch):
    urls = []

    def open_url(url, *, timeout):
        urls.append(url)
        assert 0 < timeout <= check_stack.TIMEOUT_S
        response = io.BytesIO(json.dumps({"redis": len(urls) > 1}).encode())
        response.status = 200
        return response

    monkeypatch.setenv("WHISPER_URL", "http://example.invalid/stt/inference")
    monkeypatch.setattr(check_stack, "urlopen", open_url)
    monkeypatch.setattr(check_stack.time, "sleep", lambda _: None)
    monkeypatch.setattr(check_stack, "checkout_app_pids", Mock(side_effect=AssertionError))
    assert check_stack.main(0.5) == 0
    assert urls == ["http://127.0.0.1:8100/api/health"] * 2 + ["http://example.invalid/stt/"]


def test_ready_deadline_interrupts_hung_endpoint(monkeypatch):
    def hang(url, *, timeout):
        assert 0 < timeout <= 0.05
        time.sleep(2)

    monkeypatch.setattr(check_stack, "urlopen", hang)
    started = time.monotonic()
    assert check_stack.wait_ready(0.05) is False
    assert time.monotonic() - started < 1


def test_image_worker_reports_missing_assets_before_processing_attachment(monkeypatch, tmp_path):
    from bot import sdcog

    monkeypatch.chdir(tmp_path)
    input_dir = tmp_path / "comfy-input"
    monkeypatch.setattr(sdcog, "COMFY_INPUT_DIR", input_dir)
    decode_image = Mock()
    monkeypatch.setattr(sdcog, "process_image_data", decode_image)
    ctx = SimpleNamespace(send=AsyncMock())
    attachment = SimpleNamespace(read=AsyncMock())

    async def scenario():
        image_cog = sdcog.ImageGen(SimpleNamespace(get_cog=lambda _: None))
        try:
            await image_cog.unified_queue.put(("draw", {"ctx": ctx, "attachment": attachment, "prompt": "draw"}))
            await asyncio.wait_for(image_cog.unified_queue.join(), timeout=1)
        finally:
            await image_cog.cog_unload()

    asyncio.run(scenario())

    message = ctx.send.await_args.args[0]
    assert "input_spack.json" in message
    assert "COMFY_INPUT_DIR" in message
    attachment.read.assert_not_awaited()
    decode_image.assert_not_called()
    assert not input_dir.exists()


def test_text_workflow_only_requires_the_prompts_it_uses(monkeypatch, tmp_path):
    from bot import sdcog

    monkeypatch.chdir(tmp_path)
    (tmp_path / "war_waifus.json").touch()
    (tmp_path / "checkpoints.json").touch()

    assert sdcog._missing_image_assets("spork", {}) == []
    assert sdcog._missing_image_assets("spack", {}) == ["waifu_prompts.json"]
    assert sdcog._missing_image_assets("dnd", {"character": "Yara"}) == ["dndchars/yara.json"]


def test_attachment_with_explicit_prompt_needs_no_random_prompt_file(monkeypatch):
    from bot import sdcog

    random_prompt = Mock(side_effect=FileNotFoundError)
    monkeypatch.setattr(sdcog, "get_random_prompt", random_prompt)
    workflow = {key: {"inputs": {}} for key in ("2", "3", "5")}

    sdcog.ImageGen.update_prompt(None, workflow, "attachment.png", "draw a cat", False)

    assert workflow["2"]["inputs"]["image"] == "attachment.png"
    assert workflow["3"]["inputs"]["text"].startswith("draw a cat,")
    random_prompt.assert_not_called()
