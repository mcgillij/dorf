"""Kokoro TTS provider (the current engine behind the Discord voice pipeline).

Moved verbatim-ish from bot/workers/audio_worker.py so the engine is a
pluggable provider instead of being welded into the worker.
"""
import logging
import math
import os
import threading

import numpy as np
import soundfile as sf

from bot.contract import CONTRACT
from bot.tts.base import TTSProvider, register_tts

logger = logging.getLogger(__name__)

# Both Discord voices and the desktop pet use the same English model.
# Guard initialization, voice-pack loading, and generation with one lock.
_PIPELINE = None
_LANG_PIPELINES = {}
_PIPELINE_LOCK = threading.Lock()

SPEED_MIN = 0.5
SPEED_MAX = 2.0
SPEED_DEFAULT = 1.0

_TTS_META = CONTRACT.get("tts", {}).get("providers", {}).get("kokoro", {})
_VOICES = tuple(dict(voice) for voice in _TTS_META.get("voices", ()))
_VOICE_IDS = frozenset(voice["id"] for voice in _VOICES)
_VOICE_BY_ID = {voice["id"]: voice for voice in _VOICES}
_LANG_CODES = {"en-us": "a", "en-gb": "b"}


def _configure_kokoro_device() -> None:
    """IMPORTANT: Kokoro uses torch. On some hosts torch may try to use
    ROCm/CUDA and hard-abort if the GPU arch isn't supported. Default to CPU
    unless explicitly enabled via env vars. Idempotent."""
    kokoro_device = os.getenv("KOKORO_DEVICE", "cpu").strip().lower()
    kokoro_gpu = os.getenv("KOKORO_GPU")

    if kokoro_device != "gpu":
        os.environ.setdefault("CUDA_VISIBLE_DEVICES", "")
        os.environ.setdefault("HIP_VISIBLE_DEVICES", "")
        os.environ.setdefault("ROCR_VISIBLE_DEVICES", "")
    else:
        if kokoro_gpu:
            os.environ["CUDA_VISIBLE_DEVICES"] = str(kokoro_gpu)
            os.environ["HIP_VISIBLE_DEVICES"] = str(kokoro_gpu)
            os.environ["ROCR_VISIBLE_DEVICES"] = str(kokoro_gpu)

    # misaki's espeak-ng fallback (used for out-of-vocabulary words) needs
    # phonemizer to find the espeak-ng library; espeakng-loader ships it but
    # misaki only auto-wires it on mac/windows. Without this, uncommon words
    # produce None phonemes and kokoro crashes with 'NoneType + str'.
    try:
        import espeakng_loader

        os.environ.setdefault(
            "PHONEMIZER_ESPEAK_LIBRARY", espeakng_loader.get_library_path()
        )
        os.environ.setdefault(
            "PHONEMIZER_ESPEAK_DATA_PATH", espeakng_loader.get_data_path()
        )
    except ImportError:
        logger.warning("espeakng-loader not installed; espeak fallback disabled.")


def _get_kokoro_pipeline(lang_code: str = "a"):
    """Return a cached KPipeline for a Kokoro language code ("a"/"b")."""
    global _PIPELINE
    if lang_code == "a" and _PIPELINE is not None:
        return _PIPELINE
    if lang_code in _LANG_PIPELINES:
        return _LANG_PIPELINES[lang_code]
    _configure_kokoro_device()
    from kokoro import KPipeline

    logger.info("tts.kokoro_init language=%s", lang_code)
    pipeline = KPipeline(lang_code=lang_code)
    _LANG_PIPELINES[lang_code] = pipeline
    if lang_code == "a":
        _PIPELINE = pipeline
    return pipeline


def _validate_speed(speed) -> float:
    if speed is None:
        return SPEED_DEFAULT
    if isinstance(speed, bool) or not isinstance(speed, (int, float)):
        raise ValueError(
            f"Kokoro speed must be a number between {SPEED_MIN} and {SPEED_MAX}"
        )
    value = float(speed)
    if not math.isfinite(value) or value < SPEED_MIN or value > SPEED_MAX:
        raise ValueError(
            f"Kokoro speed must be between {SPEED_MIN} and {SPEED_MAX}, got {speed!r}"
        )
    return value


def _normalize_lang(lang: str) -> str:
    return lang.strip().lower().replace("_", "-")


def _voice_language(voice: str) -> str:
    meta = _VOICE_BY_ID.get(voice, {})
    return str(meta.get("language", "en-US"))


@register_tts
class KokoroProvider(TTSProvider):
    name = "kokoro"

    def capabilities(self) -> dict:
        meta = CONTRACT.get("tts", {}).get("providers", {}).get(self.name, {})
        speeds = dict(
            meta.get("speeds")
            or {
                "supported": True,
                "min": SPEED_MIN,
                "max": SPEED_MAX,
                "default": SPEED_DEFAULT,
            }
        )
        support_speaker = bool(meta.get("speaker", False))
        formats = list(meta.get("formats") or ["wav"])
        return {
            "provider": self.name,
            "name": self.name,
            "label": str(meta.get("label") or "Kokoro"),
            "description": str(meta.get("description") or ""),
            "languages": list(meta.get("languages") or ["en-US"]),
            "speeds": speeds,
            "speaker": support_speaker,
            "supports_speaker": support_speaker,
            "voices": bool(self.voices()),
            "supports_voices": True,
            "streaming": bool(meta.get("streaming", False)),
            "formats": formats,
            "format": formats[0],
            "voice_count": len(self.voices()),
        }

    def voices(self) -> list[dict]:
        return [dict(voice) for voice in _VOICES]

    def validate_voice(self, voice: str) -> None:
        if not isinstance(voice, str) or not voice.strip():
            raise ValueError("Kokoro voice must be a non-empty string")
        cleaned = voice.strip()
        if cleaned not in _VOICE_IDS:
            available = ", ".join(sorted(_VOICE_IDS)[:8])
            raise ValueError(
                f"Unknown kokoro voice '{cleaned[:64]}'. "
                f"Available: {available}, ... (+{max(0, len(_VOICE_IDS) - 8)} more)"
            )
        return None

    def _validate_lang(self, voice: str, lang: str | None) -> None:
        if lang is None:
            return None
        if not isinstance(lang, str) or not lang.strip():
            raise ValueError("lang must be a non-empty string")
        normalized = _normalize_lang(lang)
        voice_lang = _normalize_lang(_voice_language(voice))
        if normalized in ("en", voice_lang):
            return None
        raise ValueError(
            f"Unsupported lang '{lang[:32]}' for kokoro voice '{voice}' "
            f"({_voice_language(voice)})"
        )

    def warm_up(self) -> None:
        """Initialize the Kokoro pipeline under the existing synthesis lock."""
        with _PIPELINE_LOCK:
            _get_kokoro_pipeline()

    def health(self) -> dict:
        with _PIPELINE_LOCK:
            return {
                "provider": self.name,
                "ready": _PIPELINE is not None,
                "voice_count": len(_VOICES),
            }

    def synthesize(
        self,
        text: str,
        voice: str,
        output_wav: str,
        *,
        speed: float | None = None,
        lang: str | None = None,
        speaker: str | None = None,
    ) -> None:
        return self.synthesize_with_options(
            text,
            voice,
            output_wav,
            speed=speed,
            lang=lang,
            speaker=speaker,
        )

    def synthesize_with_options(
        self,
        text: str,
        voice: str,
        output_wav: str,
        *,
        speed: float | None = None,
        lang: str | None = None,
        speaker: str | None = None,
    ) -> None:
        """Generate speech and write a 16-bit PCM WAV for Discord or Godot."""
        try:
            self.validate_voice(voice)
            voice = voice.strip()
            if speaker is not None and str(speaker).strip():
                raise ValueError(
                    f"Kokoro provider does not support speaker selection (got {str(speaker)[:32]!r})"
                )
            speed_value = _validate_speed(speed)
            self._validate_lang(voice, lang)
            voice_lang = _normalize_lang(_voice_language(voice))
            lang_code = _LANG_CODES.get(voice_lang, "a")
            with _PIPELINE_LOCK:
                if lang_code == "a":
                    pipeline = _get_kokoro_pipeline()
                else:
                    pipeline = _get_kokoro_pipeline(lang_code)
                if speed_value == SPEED_DEFAULT:
                    audio_segments = [audio for _, _, audio in pipeline(text, voice)]
                else:
                    audio_segments = [
                        audio
                        for _, _, audio in pipeline(text, voice, speed=speed_value)
                    ]

            if not audio_segments:
                raise RuntimeError("No audio generated by kokoro")

            full_audio = np.concatenate(audio_segments)
            sf.write(output_wav, full_audio, 24000, subtype="PCM_16")
        except Exception as e:
            logger.error(
                "tts.kokoro_failed provider=%s voice=%s error=%s message=%s",
                self.name,
                str(voice)[:64],
                type(e).__name__,
                str(e)[:200],
            )
            raise
