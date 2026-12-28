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


def _deep_health(**overrides):
    components = {
        "redis": {"status": "ok", "ok": True},
        "workers": {
            "status": "ok",
            "ok": True,
            "queues": {
                "response_queue": {"ready": True, "ttl_seconds": 15, "age_seconds": 0.0},
                "response_android_queue": {"ready": True, "ttl_seconds": 15, "age_seconds": 1.0},
                "response_desktop_queue": {"ready": True, "ttl_seconds": 15, "age_seconds": 1.0},
                "pet_check_queue": {"ready": True, "ttl_seconds": 15, "age_seconds": 2.0},
            },
        },
        "queues": {
            "status": "ok",
            "ok": True,
            "items": {
                "response_queue": {"depth": 0, "limit": 8},
                "response_android_queue": {"depth": 0, "limit": 8},
                "response_desktop_queue": {"depth": 0, "limit": 8},
                "pet_check_queue": {"depth": 0, "limit": 8},
                "pet_tts_queue": {"depth": 0, "limit": None},
            },
        },
        "dead_letters": {
            "status": "ok",
            "ok": True,
            "counts": {"whisper_dead_queue": 0},
            "total": 0,
        },
        "tts": {
            "status": "unknown",
            "ok": None,
            "providers": {
                "kokoro": {"ready": None, "status": "unknown", "error": None, "ttl_seconds": None},
            },
        },
        "whisper_http": {"status": "unconfigured", "ok": None},
        "model": {"status": "unconfigured", "ok": None},
        "discord": {
            "status": "unknown",
            "ok": None,
            "bots": {
                "derfbot": {"present": False, "ttl_seconds": None, "age_seconds": None},
                "nic_bot": {"present": False, "ttl_seconds": None, "age_seconds": None},
            },
        },
    }
    for component, value in overrides.items():
        if isinstance(value, dict) and isinstance(components.get(component), dict):
            components[component] = {**components[component], **value}
        else:
            components[component] = value
    return {
        "status": "ok",
        "redis": True,
        "version": "0.1.0",
        "git_sha": None,
        "uptime_seconds": 1.0,
        "timestamp": "2026-12-27T00:00:00Z",
        "components": components,
    }


def _stub_stack(monkeypatch, tmp_path, *, apps=None, health=None, api_healthy=True):
    (tmp_path / "models").mkdir()
    (tmp_path / "models/ggml-base.en.bin").write_bytes(b"model")
    monkeypatch.setattr(check_stack, "CLIENT_DIR", tmp_path)
    monkeypatch.setattr(check_stack, "redis_ready", lambda: True)
    monkeypatch.setattr(check_stack, "whisper_ready", lambda: True)
    apps = apps or {"bot": {1}, "worker": {2}, "api": {3}}
    monkeypatch.setattr(check_stack, "checkout_app_pids", lambda _: apps)
    monkeypatch.setattr(check_stack, "api_ready", lambda: api_healthy)
    monkeypatch.setattr(check_stack, "fetch_api_health", lambda: health)


@pytest.mark.parametrize("api_healthy,local_pid", [(True, True), (False, True), (True, False)])
def test_stack_check_reports_every_service_and_returns_failure(
    monkeypatch, tmp_path, capsys, api_healthy, local_pid
):
    _stub_stack(
        monkeypatch,
        tmp_path,
        apps={"bot": {1}, "worker": {2}, "api": {3} if local_pid else set()},
        health=None,
        api_healthy=api_healthy,
    )

    assert check_stack.main() == (0 if api_healthy and local_pid else 1)

    output = capsys.readouterr().out.splitlines()
    assert len(output) == 7
    assert output[-2].split()[-1] == ("OK" if local_pid else "FAIL")
    assert output[-1].split()[-1] == ("OK" if api_healthy else "FAIL")


def test_stack_check_uses_deep_health_and_skips_unconfigured_optional_components(
    monkeypatch, tmp_path, capsys
):
    _stub_stack(monkeypatch, tmp_path, health=_deep_health())

    assert check_stack.main() == 0

    output = "\n".join(capsys.readouterr().out.splitlines())
    assert "API workers" in output and "OK" in output
    assert "response_android_queue=ready" in output
    assert "response_desktop_queue=ready" in output
    assert "API queues" in output
    assert "response_android_queue 0/8" in output
    assert "response_desktop_queue 0/8" in output
    assert "API dead letters" in output and "(none)" in output
    assert "API TTS" in output and "SKIP (not reported)" in output
    assert "API model" in output and "SKIP (not configured)" in output
    assert "Discord heartbeat" in output and "SKIP (not reported)" in output


@pytest.mark.parametrize(
    "health_update, expected",
    [
        (
            {"workers": {"ok": False, "status": "degraded", "queues": {
                "response_queue": {"ready": False},
                "response_android_queue": {"ready": True},
                "response_desktop_queue": {"ready": True},
                "pet_check_queue": {"ready": True},
            }}},
            "API workers",
        ),
        (
            {"queues": {"ok": False, "status": "degraded", "items": {
                "response_queue": {"depth": 8, "limit": 8},
                "response_android_queue": {"depth": 0, "limit": 8},
                "response_desktop_queue": {"depth": 0, "limit": 8},
                "pet_check_queue": {"depth": 0, "limit": 8},
                "pet_tts_queue": {"depth": 0, "limit": None},
            }}},
            "API queues",
        ),
        (
            {"dead_letters": {"ok": False, "status": "degraded",
                              "counts": {"whisper_dead_queue": 2}, "total": 2}},
            "API dead letters",
        ),
        (
            {"tts": {"ok": False, "status": "degraded", "providers": {
                "kokoro": {"ready": False, "status": "error", "error": "boom"},
            }}},
            "API TTS",
        ),
        (
            {"discord": {"ok": True, "status": "ok", "bots": {
                "derfbot": {"present": True},
                "nic_bot": {"present": False},
            }}},
            "Discord heartbeat",
        ),
    ],
)
def test_stack_check_fails_deep_health_components(
    monkeypatch, tmp_path, capsys, health_update, expected
):
    _stub_stack(monkeypatch, tmp_path, health=_deep_health(**health_update))

    # The Discord heartbeat row is healthy in that case; all other updates fail.
    expected_status = 0 if expected == "Discord heartbeat" else 1
    assert check_stack.main() == expected_status
    output = capsys.readouterr().out.splitlines()
    matching = [line for line in output if line.startswith(expected)]
    assert matching
    if expected_status:
        assert "FAIL" in matching[0]
    else:
        assert "OK" in matching[0]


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


def test_ready_waits_for_required_worker_heartbeats(monkeypatch):
    health_calls = []
    missing_workers = {
        "redis": True,
        "components": {
            "workers": {
                "ok": False,
                "queues": {
                    "response_queue": {"ready": False},
                    "response_android_queue": {"ready": True},
                    "response_desktop_queue": {"ready": True},
                    "pet_check_queue": {"ready": True},
                },
            }
        },
    }
    ready_health = {
        "redis": True,
        "components": {
            "workers": {
                "ok": True,
                "queues": {
                    "response_queue": {"ready": True},
                    "response_android_queue": {"ready": True},
                    "response_desktop_queue": {"ready": True},
                    "pet_check_queue": {"ready": True},
                },
            }
        },
    }

    def open_url(url, *, timeout):
        if url == check_stack.API_HEALTH_URL:
            payload = missing_workers if not health_calls else ready_health
            health_calls.append(url)
            response = io.BytesIO(json.dumps(payload).encode())
        else:
            response = io.BytesIO(b"")
        response.status = 200
        return response

    monkeypatch.setattr(check_stack, "urlopen", open_url)
    monkeypatch.setattr(check_stack.time, "sleep", lambda _: None)
    assert check_stack.wait_ready(5) is True
    assert len(health_calls) == 2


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
