import asyncio
import io
import json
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


@pytest.mark.parametrize("api_healthy", [True, False])
def test_stack_check_reports_every_service_and_returns_failure(
    monkeypatch, tmp_path, capsys, api_healthy
):
    (tmp_path / "models").mkdir()
    (tmp_path / "models/ggml-base.en.bin").write_bytes(b"model")
    monkeypatch.setattr(check_stack, "CLIENT_DIR", tmp_path)
    monkeypatch.setattr(check_stack, "redis_ready", lambda: True)
    monkeypatch.setattr(check_stack, "whisper_ready", lambda: True)
    monkeypatch.setattr(check_stack, "checkout_app_pids", lambda _: {"bot": {1}, "worker": {2}})
    monkeypatch.setattr(check_stack, "api_ready", lambda: api_healthy)

    assert check_stack.main() == (0 if api_healthy else 1)

    output = capsys.readouterr().out.splitlines()
    assert len(output) == 6
    assert output[-1].split()[-1] == ("OK" if api_healthy else "FAIL")


def test_image_worker_reports_missing_assets_before_processing_attachment(monkeypatch, tmp_path):
    from bot import sdcog

    monkeypatch.chdir(tmp_path)
    input_dir = tmp_path / "comfy-input"
    monkeypatch.setattr(sdcog, "COMFY_INPUT_DIR", input_dir)
    decode_image = Mock()
    monkeypatch.setattr(sdcog, "process_image_data", decode_image)
    ctx = SimpleNamespace(send=AsyncMock())

    async def scenario():
        image_cog = sdcog.ImageGen(SimpleNamespace(get_cog=lambda _: None))
        try:
            await image_cog.unified_queue.put(("draw", {"ctx": ctx, "image_data": b"stub"}))
            await asyncio.wait_for(image_cog.unified_queue.join(), timeout=1)
        finally:
            await image_cog.cog_unload()

    asyncio.run(scenario())

    message = ctx.send.await_args.args[0]
    assert "input_spack.json" in message
    assert "COMFY_INPUT_DIR" in message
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
