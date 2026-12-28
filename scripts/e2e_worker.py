#!/usr/bin/env python3
"""Run the real pet response/TTS workers with stub model and TTS backends.

Used by the disposable-Redis end-to-end suite. All Redis handoffs and worker
queue loops are production code; only the external model (``get_response``),
built-in GPU probe, and speech synthesizer are replaced with deterministic
local stubs. Configure the target Redis with ``REDIS_HOST``/``REDIS_PORT`` and
the shared audio directory with ``AUDIO_OUTPUT_DIR``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
import tempfile
import time
import wave
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CLIENT_ROOT = REPO_ROOT / "client"
if str(CLIENT_ROOT) not in sys.path:
    sys.path.insert(0, str(CLIENT_ROOT))

# bot.config refuses to import without Discord values and opens SQLite files
# in the checkout by default. Keep the stub worker self-contained and off the
# repository/working tree.
_STATE_DIR = Path(tempfile.mkdtemp(prefix="dorf-e2e-worker-"))
for _name, _value in {
    "DISCORD_BOT_TOKEN": "e2e-discord-token",
    "NIC_DISCORD_BOT_TOKEN": "e2e-nic-token",
    "VOICE_CHANNEL_ID": "0",
    "CHAT_CHANNEL_ID": "0",
    "GUILD_ID": "0",
    "CHAT_HISTORY_DB": str(_STATE_DIR / "chat_history.db"),
    "PREFERENCES_DB": str(_STATE_DIR / "preferences.db"),
    "NOTES_DB": str(_STATE_DIR / "notes.db"),
    "MODERATION_DB": str(_STATE_DIR / "moderation.db"),
    "REMINDERS_DB": str(_STATE_DIR / "reminders.db"),
    "SERVER_CONFIG_DB": str(_STATE_DIR / "server_config.db"),
    "DORF_SWEEP_BACKUP_DIR": str(_STATE_DIR / "sweep-backups"),
    "VOICE_OPS_DB": str(_STATE_DIR / "voice_ops.db"),
    "VOICE_RESPONSES_DB": str(_STATE_DIR / "voice_responses.db"),
    "ADVENTURE_DB": str(_STATE_DIR / "adventure.db"),
    "DORF_MIGRATION_BACKUP_DIR": str(_STATE_DIR / "migrations"),
    "REDIS_HOST": "127.0.0.1",
    "LLM_TIMEOUT_S": "120",
    "LLM_MAX_CONCURRENCY": "2",
    "TTS_PROVIDER": "kokoro",
    "TTS_VOICE": "am_adam",
    "MODEL_TOOL_SELECTION": "0",
}.items():
    os.environ.setdefault(_name, _value)

logging.basicConfig(level=logging.WARNING, stream=sys.stderr)

from bot.redis_client import async_redis_client  # noqa: E402
from bot.workers import process_response_worker as worker  # noqa: E402


class StubLLM:
    """Deterministic stand-in for LM Studio; delays only a cancel test prompt."""

    async def get_response(self, message: str, **_kwargs) -> str:
        if "cancel-me" in message:
            await asyncio.sleep(1.2)
        if "stage-check" in message or "stream-me" in message:
            await asyncio.sleep(0.35)
        if "linked" in message:
            return "See https://example.com/docs and https://example.com/extra"
        if "empty-model" in message:
            return "   "
        return f"Stub answer: {message}"


class StubBot:
    persona = "derf"
    llm = StubLLM()


def _write_stub_wav(response, voice, path, *, lang=None):
    """Write a small valid mono PCM WAV instead of invoking a TTS provider."""
    del response, voice, lang
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(target), "wb") as output:
        output.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        output.writeframes(b"\x00\x00" * 400)


async def _stub_gpu_check():
    return "Reading from one stub GPU.", {
        "kind": "gpu",
        "checked_at": int(time.time()),
        "rows": [{"label": "stub-host", "detail": "OK", "attention": False}],
    }


def _install_stubs() -> None:
    worker.synthesize = _write_stub_wav
    worker.CHECKS = {
        **worker.CHECKS,
        "gpu load": ("checking_gpu", _stub_gpu_check),
    }
    # Never warm a real TTS provider: the local stub synthesizer replaces it.
    worker.start_tts_readiness = lambda *_args, **_kwargs: None
    # Keep all model/tool calls on the deterministic stub even if a local
    # LM Studio server is running on the host.
    worker.model_tool_selection_enabled = lambda: False


async def main() -> int:
    _install_stubs()
    await async_redis_client.ping()

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    bot = StubBot()
    tasks = [
        asyncio.create_task(worker.process_derf_response_queue(bot)),
        asyncio.create_task(worker.process_android_response_queue(bot)),
        asyncio.create_task(worker.process_desktop_response_queue(bot)),
        asyncio.create_task(worker.process_pet_check_queue(bot)),
        asyncio.create_task(worker.pet_tts_task(bot)),
    ]
    try:
        await stop.wait()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await async_redis_client.aclose()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
