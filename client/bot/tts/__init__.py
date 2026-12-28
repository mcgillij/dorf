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
import importlib
import logging
import os

from bot.constants import TTS_PROVIDER
from bot.tts.base import PROVIDER_CLASSES, TTSProvider, _contract_provider_metadata

logger = logging.getLogger(__name__)

_INSTANCES = {}
_ERROR_MESSAGE_MAX = 200

# Built-in provider modules are imported on demand, never at import bot.tts.
_BUILTIN_MODULES = {
    "kokoro": "bot.tts.kokoro",
    "piper": "bot.tts.piper",
}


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


def _load_builtin_provider(name: str) -> None:
    """Import the built-in module for a provider name if it is not registered.

    Tests snapshot/restore PROVIDER_CLASSES while modules stay in sys.modules,
    so after importing we also recover the provider class from the module if
    the decorator registration was restored away.
    """
    module_name = _BUILTIN_MODULES.get(name)
    if not module_name or name in PROVIDER_CLASSES:
        return
    try:
        module = importlib.import_module(module_name)
    except ImportError as exc:
        # Let get_provider() surface the original import failure clearly.
        raise ImportError(
            f"TTS provider '{name}' unavailable: {type(exc).__name__}: {exc}"
        ) from exc
    if name in PROVIDER_CLASSES:
        return
    for value in vars(module).values():
        if (
            isinstance(value, type)
            and issubclass(value, TTSProvider)
            and getattr(value, "name", "") == name
        ):
            PROVIDER_CLASSES[name] = value
            return


def available_provider_names() -> list[str]:
    """Return known provider names without importing any backend."""
    names = set(PROVIDER_CLASSES) | set(_BUILTIN_MODULES)
    names.update(_contract_provider_names())
    if TTS_PROVIDER:
        names.add(TTS_PROVIDER)
    return sorted(name for name in names if name)


def _contract_provider_names() -> list[str]:
    try:
        from bot.contract import CONTRACT
    except Exception:
        return []
    tts = CONTRACT.get("tts")
    if not isinstance(tts, dict):
        return []
    providers = tts.get("providers")
    return list(providers) if isinstance(providers, dict) else []


def contract_provider_metadata(name: str = "") -> dict:
    """Return shared-contract provider metadata (all providers or one)."""
    if name:
        return _contract_provider_metadata(name)
    result = {}
    for provider_name in _contract_provider_names():
        result[provider_name] = _contract_provider_metadata(provider_name)
    return result


def get_provider(name: str = "") -> TTSProvider:
    """Return a (cached) provider instance by registry name.

    Defaults to TTS_PROVIDER (env, "kokoro"). Swap engines by installing a
    new provider module and setting TTS_PROVIDER — call sites never change.
    """
    selected = name or TTS_PROVIDER
    if selected in _INSTANCES:
        return _INSTANCES[selected]
    if selected not in PROVIDER_CLASSES:
        _load_builtin_provider(selected)

    if selected not in PROVIDER_CLASSES:
        raise KeyError(
            f"Unknown TTS provider '{selected}'. Available: {available_provider_names()}"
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


def _validate_provider_voice(provider: TTSProvider, voice: str) -> None:
    validator = getattr(provider, "validate_voice", None)
    if not callable(validator):
        return
    result = validator(voice)
    if result is False:
        raise ValueError(
            f"Invalid voice '{str(voice)[:64]}' for TTS provider "
            f"'{getattr(provider, 'name', '')}'"
        )


def validate_voice(provider_name: str, voice: str) -> None:
    """Blocking: validate one voice ID against a provider."""
    provider = get_provider(provider_name)
    _validate_provider_voice(provider, voice)


def validate_persona_voices(
    provider_name: str = "", *, provider: TTSProvider | None = None
) -> list[dict]:
    """Blocking: validate every configured persona voice against a provider.

    Returns a bounded list of issue dictionaries (never raises for bad
    persona voice IDs) so callers can log or publish error markers without
    crashing startup. Persona config load errors yield an empty list.
    """
    active = provider if provider is not None else get_provider(provider_name)
    provider_label = getattr(active, "name", "") or provider_name
    try:
        from bot import personas

        configs = personas.all_personas()
    except Exception:
        return []
    issues: list[dict] = []
    for persona_name in sorted(configs):
        config = configs[persona_name]
        voice = getattr(config, "voice", "")
        try:
            _validate_provider_voice(active, voice)
        except Exception as exc:
            issues.append(
                {
                    "persona": persona_name,
                    "provider": provider_label,
                    "voice": str(voice)[:128],
                    "error_type": type(exc).__name__,
                    "message": str(exc)[:_ERROR_MESSAGE_MAX],
                }
            )
    return issues


def warm_up_provider(name: str = "", voice: str = "") -> dict:
    """Blocking: resolve, validate voice, warm, and health-check one provider.

    Run this off the event loop (e.g. asyncio.to_thread). Returns the
    provider's health dict, or raises when voice validation fails or when
    warm-up completes but health() reports ready=False.
    """
    provider = get_provider(name)
    if voice:
        _validate_provider_voice(provider, voice)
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


def _synthesize_one(
    provider: TTSProvider,
    text: str,
    voice: str,
    output_wav: str,
    *,
    speed: float | None = None,
    lang: str | None = None,
    speaker: str | None = None,
) -> None:
    with_options = getattr(provider, "synthesize_with_options", None)
    if callable(with_options):
        with_options(
            text, voice, output_wav, speed=speed, lang=lang, speaker=speaker
        )
        return
    if speed is None and lang is None and speaker is None:
        provider.synthesize(text, voice, output_wav)
        return
    requested = [
        option
        for option, value in (("speed", speed), ("lang", lang), ("speaker", speaker))
        if value is not None
    ]
    raise ValueError(
        f"TTS provider '{getattr(provider, 'name', '')}' does not support "
        f"option(s): {', '.join(requested)}"
    )


def synthesize(
    text: str,
    voice: str,
    output_wav: str,
    *,
    speed: float | None = None,
    lang: str | None = None,
    speaker: str | None = None,
) -> None:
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
            _validate_provider_voice(provider, voice)
            _synthesize_one(
                provider,
                text,
                voice,
                output_wav,
                speed=speed,
                lang=lang,
                speaker=speaker,
            )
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
