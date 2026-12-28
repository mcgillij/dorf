"""Public prompt-to-image model tool.

This is a non-Discord service helper that reuses the same ComfyUI workflow
files and helpers as :mod:`bot.sdcog`, while keeping the Discord cog queue and
attachment flows unchanged. Generation is bounded by prompt length, a hard
ComfyUI timeout, image byte/dimension limits, a per-identity sliding-window
quota, and a global concurrency cap. Only status metadata is logged; prompts
and image bytes never reach logs.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
import uuid
from io import BytesIO
from pathlib import Path

from PIL import Image

from bot.tools.context import get_tool_context
from bot.tools.media import record_tool_media
from bot.tools.media_utils import (
    clean_text,
    resolve_timeout_s,
    run_coroutine_sync,
)

logger = logging.getLogger(__name__)

_MAX_PROMPT_CHARS = 500
_MAX_IMAGE_BYTES = 20 * 1024 * 1024
_MAX_IMAGE_DIMENSION = 4096
_DEFAULT_TIMEOUT_S = 60.0
_MAX_CONCURRENT = 2
_MAX_PER_WINDOW = 2
_WINDOW_S = 60.0

_QUOTA_LOCK = threading.Lock()
_RECENT_REQUESTS: dict[str, list[float]] = {}
_SEMAPHORE = threading.BoundedSemaphore(_MAX_CONCURRENT)


def reset_image_state() -> None:
    """Clear quotas/locks (test helper)."""
    global _SEMAPHORE
    with _QUOTA_LOCK:
        _RECENT_REQUESTS.clear()
    _SEMAPHORE = threading.BoundedSemaphore(_MAX_CONCURRENT)


def _timeout_s(value=None) -> float:
    return resolve_timeout_s(
        os.getenv("IMAGE_TOOL_TIMEOUT_S", str(_DEFAULT_TIMEOUT_S))
        if value is None
        else value,
        default=_DEFAULT_TIMEOUT_S,
        minimum=0.05,
        maximum=180.0,
    )


def _identity_key() -> str:
    context = get_tool_context()
    if context.user_id:
        return f"user:{context.user_id}"
    if context.request_id:
        return f"request:{context.request_id}"
    if context.source:
        return f"source:{context.source}"
    return "anonymous"


class ImageQuotaError(RuntimeError):
    """Raised when an identity has exhausted its image generation quota."""


def _reserve_quota() -> str | None:
    now = time.monotonic()
    key = _identity_key()
    with _QUOTA_LOCK:
        recent = [
            stamp
            for stamp in _RECENT_REQUESTS.get(key, [])
            if now - stamp < _WINDOW_S
        ]
        if len(recent) >= _MAX_PER_WINDOW:
            _RECENT_REQUESTS[key] = recent
            return (
                f"Image generation rate limit reached ({_MAX_PER_WINDOW} images "
                f"per {int(_WINDOW_S)} seconds). Try again later."
            )
        recent.append(now)
        _RECENT_REQUESTS[key] = recent
    return None


def _missing_assets() -> list[str]:
    from bot import sdcog

    return [
        name
        for name in (sdcog.TEXT_WORKFLOW, sdcog.CHECKPOINTS_FILE)
        if not Path(name).is_file()
    ]


def _build_workflow(prompt: str) -> dict:
    from bot import sdcog

    workflow = json.loads(Path(sdcog.TEXT_WORKFLOW).read_text(encoding="utf-8"))
    checkpoint = sdcog.get_random_checkpoints()
    ckpt_name, ckpt_data = next(iter(checkpoint.items()))
    workflow["4"]["inputs"]["ckpt_name"] = ckpt_name
    workflow["3"]["inputs"].update(
        {
            "seed": sdcog.generate_random_seed(),
            "steps": sdcog.get_random_steps(
                min(ckpt_data["steps"]), max(ckpt_data["steps"])
            ),
            "cfg": sdcog.get_random_cfg(
                min(ckpt_data["cfg"]), max(ckpt_data["cfg"])
            ),
            "sampler_name": sdcog.get_random_sampler(ckpt_data["samplers"]),
        }
    )
    workflow["6"]["inputs"]["text"] = prompt + ",".join(sdcog.QUALITY_PROMPT_SUFFIX)
    return workflow


async def _queue_prompt(server_address: str, client_id: str, workflow: dict) -> str:
    import aiohttp

    payload = json.dumps({"prompt": workflow, "client_id": client_id}).encode("utf-8")
    timeout = aiohttp.ClientTimeout(total=30)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(
            f"http://{server_address}/prompt", data=payload
        ) as response:
            body = await response.text()
            if response.status != 200:
                raise RuntimeError(f"ComfyUI /prompt failed: status={response.status}")
            prompt_id = json.loads(body).get("prompt_id")
            if not prompt_id:
                raise RuntimeError("ComfyUI returned no prompt_id")
            return str(prompt_id)


async def _get_history(server_address: str, prompt_id: str) -> dict:
    import aiohttp

    timeout = aiohttp.ClientTimeout(total=30)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(
            f"http://{server_address}/history/{prompt_id}"
        ) as response:
            body = await response.text()
            if response.status != 200:
                raise RuntimeError(f"ComfyUI /history failed: status={response.status}")
            return json.loads(body)


async def _get_image(server_address: str, filename: str, subfolder: str, kind: str) -> bytes:
    import aiohttp

    timeout = aiohttp.ClientTimeout(total=30)
    params = {"filename": filename, "subfolder": subfolder, "type": kind}
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(
            f"http://{server_address}/view", params=params
        ) as response:
            if response.status != 200:
                raise RuntimeError(f"ComfyUI /view failed: status={response.status}")
            data = await response.read()
            if len(data) > _MAX_IMAGE_BYTES:
                raise ValueError("ComfyUI image exceeds size limit")
            return data


async def _render_comfyui(workflow: dict, timeout_s: float) -> list[bytes]:
    import websockets

    server_address = os.getenv("COMFYUI_HOST", "127.0.0.1:8188")
    client_id = str(uuid.uuid4())
    recv_timeout_s = min(30.0, timeout_s)

    async with websockets.connect(
        f"ws://{server_address}/ws?clientId={client_id}", max_size=None
    ) as socket:
        prompt_id = await _queue_prompt(server_address, client_id, workflow)
        while True:
            raw = await asyncio.wait_for(socket.recv(), timeout=recv_timeout_s)
            if not isinstance(raw, str):
                continue
            message = json.loads(raw)
            if message.get("data", {}).get("prompt_id") != prompt_id:
                continue
            event = message.get("type")
            if event == "execution_success":
                break
            if event in ("execution_error", "execution_interrupted"):
                raise RuntimeError(f"ComfyUI {event}")

        history = (await _get_history(server_address, prompt_id)).get(prompt_id, {})
        images: list[bytes] = []
        for node_output in history.get("outputs", {}).values():
            for image in node_output.get("images", []):
                data = await _get_image(
                    server_address,
                    str(image.get("filename") or ""),
                    str(image.get("subfolder") or ""),
                    str(image.get("type") or "output"),
                )
                images.append(data)
                if len(images) >= 4:
                    return images
        if not images:
            raise RuntimeError("ComfyUI returned no output images")
        return images


def _validate_image(data: bytes) -> tuple[int, int]:
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise ValueError("empty image output")
    if len(data) > _MAX_IMAGE_BYTES:
        raise ValueError("image output too large")
    try:
        with Image.open(BytesIO(data)) as image:
            width, height = image.size
            image.verify()
    except Exception as exc:
        raise ValueError("invalid image output") from exc
    if width <= 0 or height <= 0:
        raise ValueError("invalid image dimensions")
    if width > _MAX_IMAGE_DIMENSION or height > _MAX_IMAGE_DIMENSION:
        raise ValueError("image dimensions exceed limit")
    return width, height


def _output_directory() -> Path:
    configured = os.getenv("IMAGE_OUTPUT_DIR", "output/generated-images")
    return Path(configured).expanduser()


def _save_image(data: bytes) -> Path:
    directory = _output_directory()
    directory.mkdir(parents=True, exist_ok=True)
    suffix = f".{uuid.uuid4().hex}.tmp"
    destination = directory / f"image-{uuid.uuid4().hex}.png"
    temp_path = directory / f".tmp{suffix}"
    try:
        temp_path.write_bytes(data)
        os.replace(temp_path, destination)
    finally:
        try:
            if temp_path.exists():
                temp_path.unlink()
        except OSError:
            pass
    return destination


async def generate_image_async(
    prompt: str,
    *,
    timeout_s: float | None = None,
    output_dir: str | os.PathLike | None = None,
) -> dict:
    """Service helper: generate one image and return bounded result metadata."""
    cleaned = clean_text(prompt, _MAX_PROMPT_CHARS)
    if not cleaned:
        raise ValueError("Image generation needs a non-empty prompt.")
    if len(str(prompt or "").strip()) > _MAX_PROMPT_CHARS:
        raise ValueError(
            f"Prompt is too long for image generation (maximum {_MAX_PROMPT_CHARS} characters)."
        )
    missing = _missing_assets()
    if missing:
        raise RuntimeError("missing image generation assets: " + ", ".join(missing))

    quota_message = _reserve_quota()
    if quota_message:
        logger.info("tool.image_rate_limited")
        raise ImageQuotaError(quota_message)

    timeout_s = _timeout_s(timeout_s)
    workflow = _build_workflow(cleaned)
    try:
        images = await asyncio.wait_for(
            _render_comfyui(workflow, timeout_s), timeout=timeout_s
        )
    except TimeoutError:
        raise TimeoutError("image generation timed out") from None
    if not images:
        raise RuntimeError("ComfyUI returned no output images")
    data = images[0]
    width, height = _validate_image(data)

    if output_dir is not None:
        directory = Path(output_dir).expanduser()
        directory.mkdir(parents=True, exist_ok=True)
        destination = directory / f"image-{uuid.uuid4().hex}.png"
        destination.write_bytes(data)
    else:
        destination = _save_image(data)
    return {
        "status": "ok",
        "path": str(destination),
        "bytes": len(data),
        "width": width,
        "height": height,
        "mime": "image/png",
    }


def _register_generated_media(result: dict) -> dict | None:
    """Copy the generated image into API media storage and record metadata."""
    path_value = result.get("path")
    if not isinstance(path_value, str) or not path_value:
        return None
    try:
        data = Path(path_value).read_bytes()
    except OSError as exc:
        logger.warning("tool.image_media_failed error=%s", type(exc).__name__)
        return None
    context = get_tool_context()
    try:
        from bot.media import register_media_bytes

        descriptor = register_media_bytes(
            data,
            mime=str(result.get("mime") or "image/png"),
            width=int(result.get("width") or 0),
            height=int(result.get("height") or 0),
            request_id=context.request_id,
            source=context.source,
        )
    except Exception as exc:
        logger.warning("tool.image_media_failed error=%s", type(exc).__name__)
        return None
    record_tool_media(descriptor)
    return descriptor


def _bounded_message(text: str, limit: int = 500) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def generate_image(prompt: str) -> str:
    """Generate an image from a text prompt using the configured ComfyUI setup.

    Returns a short status with the saved PNG path and dimensions when ready,
    or an explicit unavailable/rate-limited/timeout message. Prompts are
    limited to 500 characters.
    """
    raw_prompt = str(prompt or "").strip()
    if not raw_prompt:
        return "Image generation needs a non-empty prompt."
    if len(raw_prompt) > _MAX_PROMPT_CHARS:
        return (
            f"Prompt is too long for image generation (maximum {_MAX_PROMPT_CHARS} characters)."
        )

    missing = _missing_assets()
    if missing:
        logger.info("tool.image_unavailable reason=missing_assets count=%d", len(missing))
        return (
            "Image generation is not configured: missing "
            + ", ".join(missing)
            + ". Ask the bot operator to set up the ComfyUI workflow files."
        )

    if not _SEMAPHORE.acquire(blocking=False):
        logger.info("tool.image_unavailable reason=busy")
        return "Image generation is busy right now. Try again shortly."

    timeout_s = _timeout_s()
    started = time.monotonic()
    try:
        result = run_coroutine_sync(
            generate_image_async(raw_prompt), timeout_s=timeout_s + 2.0
        )
    except TimeoutError:
        logger.warning("tool.image_failed error=TimeoutError")
        return "Image generation timed out."
    except ImageQuotaError as exc:
        return clean_text(str(exc), 200)
    except ValueError as exc:
        # Validation failures contain no prompt content.
        logger.warning("tool.image_failed error=ValueError")
        return "Image generation failed: " + clean_text(str(exc), 200)
    except RuntimeError as exc:
        logger.warning("tool.image_failed error=RuntimeError")
        message = str(exc)
        if message.startswith("missing image generation assets"):
            return (
                "Image generation is not configured: "
                + clean_text(message.partition(":")[2].strip(), 200)
                + ". Ask the bot operator to set up the ComfyUI workflow files."
            )
        return "Image generation is unavailable right now (ComfyUI not reachable)."
    except Exception as exc:
        logger.warning("tool.image_failed error=%s", type(exc).__name__)
        return "Image generation is unavailable right now (ComfyUI not reachable)."
    finally:
        _SEMAPHORE.release()

    _register_generated_media(result)
    duration_ms = (time.monotonic() - started) * 1000
    path = str(result.get("path") or "")
    width = result.get("width")
    height = result.get("height")
    size = result.get("bytes")
    logger.info(
        "tool.image_generated status=ok width=%s height=%s bytes=%s duration_ms=%.0f",
        width,
        height,
        size,
        duration_ms,
    )
    message = (
        f"Image generated: {path} "
        f"(status: ok, {width}x{height}, {size} bytes)"
    )
    return _bounded_message(message)
