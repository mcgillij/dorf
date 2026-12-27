"""TTS provider registry, lazy backend loading, and fallback chain.

get_provider() is the ONLY entry point callers should use — backends are
imported lazily there so importing bot.tts stays cheap (torch-weight
modules load only when a provider is actually used).

TTS_FALLBACK_PROVIDER (env, optional):
    Comma-separated registry names tried in order after the primary
    provider (TTS_PROVIDER) fails in synthesize(). Whitespace and duplicates
    are ignored. A fallback backend is imported only after the previous
    provider actually fails. A failed provider's partial output_wav is
    removed before the next provider runs.
"""
import logging
import os

from bot.constants import TTS_PROVIDER
from bot.tts.base import PROVIDER_CLASSES, TTSProvider

logger = logging.getLogger(__name__)

_INSTANCES = {}
_ERROR_MESSAGE_MAX = 200


class TTSSynthesisError(RuntimeError):
    """Raised when every configured TTS provider fails."""

    def __init__(self, voice: str, attempts: list[dict]):
        self.voice = voice
        self.attempts = attempts
        last = attempts[-1] if attempts else {}
        self.provider = last.get("provider", "")
        self.error_type = last.get("error_type", "Exception")
        summary = "; ".join(f"{a['provider']}: {a['error_type']}" for a in attempts)
        super().__init__(f"TTS failed for voice={voice}: {summary}")


def get_provider(name: str = "") -> TTSProvider:
    """Return a (cached) provider instance by registry name.

    Defaults to TTS_PROVIDER (env, "kokoro"). Swap engines by installing a
    new provider module and setting TTS_PROVIDER — call sites never change.
    """
    selected = name or TTS_PROVIDER
    if selected in _INSTANCES:
        return _INSTANCES[selected]
    if not PROVIDER_CLASSES:
        # Lazily import built-in backends; each registers on import.
        from bot.tts import kokoro as _kokoro  # noqa: F401

    if selected not in PROVIDER_CLASSES:
        raise KeyError(
            f"Unknown TTS provider '{selected}'. Available: {sorted(PROVIDER_CLASSES)}"
        )
    _INSTANCES[selected] = PROVIDER_CLASSES[selected]()
    logger.info("tts.provider_selected name=%s", selected)
    return _INSTANCES[selected]


def fallback_provider_names() -> list[str]:
    """Parse TTS_FALLBACK_PROVIDER into ordered, de-duplicated provider names."""
    raw = os.getenv("TTS_FALLBACK_PROVIDER", "")
    names: list[str] = []
    for token in raw.split(","):
        name = token.strip()
        if name and name not in names:
            names.append(name)
    return names


def warm_up_provider(name: str = "") -> dict:
    """Blocking: resolve, warm, and health-check one provider.

    Run this off the event loop (e.g. asyncio.to_thread). Returns the
    provider's health dict, or raises when warm-up completes but health()
    reports ready=False.
    """
    provider = get_provider(name)
    provider.warm_up()
    health = provider.health()
    if not isinstance(health, dict):
        health = {"provider": provider.name, "ready": True}
    if health.get("ready") is False:
        raise RuntimeError(f"TTS provider '{provider.name}' reported not ready")
    return {**health, "provider": provider.name, "ready": True}


def _remove_partial_output(output_wav: str) -> None:
    try:
        os.remove(output_wav)
    except FileNotFoundError:
        pass
    except OSError:
        logger.warning("tts.partial_output_cleanup_failed path=%s", output_wav, exc_info=True)


def synthesize(text: str, voice: str, output_wav: str) -> None:
    """Blocking one-call wrapper: resolve the provider, then synthesize.

    Run this inside a worker thread (to_thread / executor) — the lazy
    backend import happens on the calling thread, so it must not be the
    event loop: resolving get_provider() in loop code would import torch
    on the bot's main loop on the first use.

    Tries the primary provider, then TTS_FALLBACK_PROVIDER entries in order
    when a provider fails. Logs provider/voice/error type for each failure
    and raises TTSSynthesisError if every provider fails.
    """
    primary = TTS_PROVIDER
    candidates = [primary]
    for name in fallback_provider_names():
        if name not in candidates:
            candidates.append(name)

    attempts: list[dict] = []
    last_exc: Exception | None = None
    for index, name in enumerate(candidates):
        try:
            provider = get_provider(name)
            provider.synthesize(text, voice, output_wav)
        except Exception as exc:
            last_exc = exc
            _remove_partial_output(output_wav)
            message = str(exc)[:_ERROR_MESSAGE_MAX]
            attempts.append(
                {
                    "provider": name,
                    "error_type": type(exc).__name__,
                    "message": message,
                }
            )
            next_provider = candidates[index + 1] if index + 1 < len(candidates) else ""
            logger.warning(
                "tts.provider_failed provider=%s voice=%s error=%s message=%s fallback=%s",
                name,
                voice,
                type(exc).__name__,
                message,
                next_provider,
            )
            continue
        if index:
            logger.info(
                "tts.fallback_succeeded provider=%s voice=%s primary=%s",
                name,
                voice,
                primary,
            )
        return

    error = TTSSynthesisError(voice, attempts)
    if last_exc is not None:
        raise error from last_exc
    raise error
