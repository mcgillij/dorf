"""Piper TTS provider (lightweight CPU backend via the Piper CLI).

Configuration (environment):
    PIPER_BIN       Executable name or path (default: "piper").
    PIPER_MODEL     Path to a Piper .onnx model (default voice model).
    PIPER_VOICES    Optional comma-separated voice specs: either ``voice_id``
                    (uses PIPER_MODEL) or ``voice_id=/path/model.onnx``.
    PIPER_VOICE     Optional default voice ID when PIPER_VOICES is unset.
    PIPER_LANG      Optional language label for metadata (default "en").
    PIPER_TIMEOUT_S Synthesis timeout in seconds (default 60).

This module intentionally uses only the standard library and never imports
the optional ``piper`` Python package; importing bot.tts stays backend-free.
"""
import logging
import math
import os
import re
import shutil
import subprocess
from pathlib import Path

from bot.contract import CONTRACT
from bot.tts.base import TTSProvider, register_tts

logger = logging.getLogger(__name__)

SPEED_MIN = 0.5
SPEED_MAX = 2.0
SPEED_DEFAULT = 1.0
_TIMEOUT_DEFAULT_S = 60.0
_SPEAKER_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_TTS_META = CONTRACT.get("tts", {}).get("providers", {}).get("piper", {})


def _parse_voice_specs() -> tuple[str, list[tuple[str, str]]]:
    """Return (default_model, [(voice_id, model_path), ...]) from env."""
    default_model = os.getenv("PIPER_MODEL", "").strip()
    default_voice = os.getenv("PIPER_VOICE", "").strip()
    raw_voices = os.getenv("PIPER_VOICES", "").strip()
    entries: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(voice_id: str, model_path: str) -> None:
        cleaned = voice_id.strip()
        if not cleaned or cleaned in seen:
            return
        seen.add(cleaned)
        entries.append((cleaned, (model_path or "").strip()))

    if raw_voices:
        for token in raw_voices.split(","):
            token = token.strip()
            if not token:
                continue
            if "=" in token:
                voice_id, model_path = token.split("=", 1)
                add(voice_id, model_path)
            else:
                add(token, default_model)
    if default_voice:
        add(default_voice, default_model)
    if not entries and default_model:
        name = Path(default_model).name
        if name.lower().endswith(".onnx"):
            name = name[: -len(".onnx")]
        add(name or "default", default_model)
    return default_model, entries


def _default_language(voice_id: str) -> str:
    configured = os.getenv("PIPER_LANG", "").strip()
    if configured:
        return configured
    head = voice_id.split("-", 1)[0]
    if "_" in head and len(head) <= 16:
        return head
    return "en"


def _voice_metadata(voice_id: str, model_path: str) -> dict:
    language = _default_language(voice_id)
    model_name = Path(model_path).name if model_path else "no model configured"
    return {
        "id": voice_id,
        "label": voice_id,
        "language": language,
        "gender": "unspecified",
        "description": f"Piper voice ({model_name})",
    }


def _validate_speed(speed) -> float:
    if speed is None:
        return SPEED_DEFAULT
    if isinstance(speed, bool) or not isinstance(speed, (int, float)):
        raise ValueError(
            f"Piper speed must be a number between {SPEED_MIN} and {SPEED_MAX}"
        )
    value = float(speed)
    if not math.isfinite(value) or value < SPEED_MIN or value > SPEED_MAX:
        raise ValueError(
            f"Piper speed must be between {SPEED_MIN} and {SPEED_MAX}, got {speed!r}"
        )
    return value


def _validate_speaker(speaker) -> str | None:
    if speaker is None:
        return None
    if isinstance(speaker, bool):
        raise ValueError("Piper speaker must be an integer or name")
    cleaned = str(speaker).strip()
    if not cleaned:
        return None
    if not _SPEAKER_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid Piper speaker {cleaned[:32]!r}")
    return cleaned


def _timeout_seconds() -> float:
    raw = os.getenv("PIPER_TIMEOUT_S", "").strip()
    if not raw:
        return _TIMEOUT_DEFAULT_S
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid PIPER_TIMEOUT_S value: {raw[:32]!r}") from exc
    if not math.isfinite(value) or value <= 0:
        raise ValueError("PIPER_TIMEOUT_S must be a positive number")
    return value


def _remove_partial_output(output_wav: str) -> None:
    try:
        os.remove(output_wav)
    except FileNotFoundError:
        pass
    except OSError:
        logger.warning(
            "tts.piper_partial_cleanup_failed path=%s", output_wav, exc_info=True
        )


@register_tts
class PiperProvider(TTSProvider):
    name = "piper"

    def __init__(self):
        self._ready = False
        self._binary = None
        self._models: list[str] = []

    def capabilities(self) -> dict:
        meta = CONTRACT.get("tts", {}).get("providers", {}).get(self.name, _TTS_META)
        speeds = dict(
            meta.get("speeds")
            or {
                "supported": True,
                "min": SPEED_MIN,
                "max": SPEED_MAX,
                "default": SPEED_DEFAULT,
            }
        )
        voices = self.voices()
        languages = list(meta.get("languages") or ["en"])
        for voice in voices:
            language = voice.get("language")
            if language and language not in languages:
                languages.append(language)
        support_speaker = bool(meta.get("speaker", True))
        formats = list(meta.get("formats") or ["wav"])
        default_model, entries = _parse_voice_specs()
        return {
            "provider": self.name,
            "name": self.name,
            "label": str(meta.get("label") or "Piper (CPU)"),
            "description": str(meta.get("description") or ""),
            "languages": languages,
            "speeds": speeds,
            "speaker": support_speaker,
            "supports_speaker": support_speaker,
            "voices": bool(voices),
            "supports_voices": True,
            "streaming": bool(meta.get("streaming", False)),
            "formats": formats,
            "format": formats[0],
            "voice_count": len(voices),
            "model_configured": bool(default_model or any(path for _, path in entries)),
        }

    def voices(self) -> list[dict]:
        _default, entries = _parse_voice_specs()
        return [_voice_metadata(voice_id, model_path) for voice_id, model_path in entries]

    def validate_voice(self, voice: str) -> None:
        if not isinstance(voice, str) or not voice.strip():
            raise ValueError("Piper voice must be a non-empty string")
        cleaned = voice.strip()
        _default, entries = _parse_voice_specs()
        ids = [voice_id for voice_id, _path in entries]
        if not ids:
            raise ValueError(
                "Piper is not configured: set PIPER_MODEL or PIPER_VOICES"
            )
        if cleaned not in ids:
            available = ", ".join(ids[:8])
            suffix = f", ... (+{len(ids) - 8} more)" if len(ids) > 8 else ""
            raise ValueError(
                f"Unknown piper voice '{cleaned[:64]}'. Available: {available}{suffix}"
            )
        return None

    def _model_for_voice(self, voice: str) -> str:
        self.validate_voice(voice)
        cleaned = voice.strip()
        _default, entries = _parse_voice_specs()
        models = dict(entries)
        model = (models.get(cleaned) or "").strip()
        if not model:
            raise ValueError(
                f"Piper voice '{cleaned}' has no model configured "
                "(set PIPER_MODEL or PIPER_VOICES=voice=/path/model.onnx)"
            )
        return os.path.expanduser(model)

    def _find_binary(self) -> str:
        configured = os.getenv("PIPER_BIN", "piper").strip() or "piper"
        expanded = os.path.expanduser(configured)
        if os.path.sep in expanded or configured.startswith("~"):
            if os.path.isfile(expanded) and os.access(expanded, os.X_OK):
                return expanded
            raise FileNotFoundError(
                f"Piper binary not found or not executable: {configured[:120]}"
            )
        found = shutil.which(configured)
        if not found:
            raise FileNotFoundError(f"Piper binary not found: {configured[:120]}")
        return found

    def warm_up(self) -> None:
        binary = self._find_binary()
        default_model, entries = _parse_voice_specs()
        configured_models = [
            path for _voice_id, path in entries if path
        ]
        if default_model:
            configured_models.insert(0, default_model)
        if not [path for path in configured_models if path.strip()]:
            raise ValueError(
                "Piper model not configured: set PIPER_MODEL or PIPER_VOICES"
            )
        checked: list[str] = []
        for path in dict.fromkeys(configured_models):
            expanded = os.path.expanduser(path.strip())
            if not expanded:
                continue
            if not os.path.isfile(expanded):
                raise FileNotFoundError(
                    f"Piper model not found: {expanded[:160]}"
                )
            checked.append(expanded)
        if not checked:
            raise ValueError(
                "Piper model not configured: set PIPER_MODEL or PIPER_VOICES"
            )
        self._binary = binary
        self._models = sorted(checked)
        self._ready = True

    def health(self) -> dict:
        return {
            "provider": self.name,
            "ready": bool(self._ready),
            "voice_count": len(self.voices()),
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
        voice_text = str(voice)[:64]
        try:
            if not isinstance(text, str) or not text.strip():
                raise ValueError("Piper text must be a non-empty string")
            cleaned_voice = voice.strip() if isinstance(voice, str) else ""
            model_path = self._model_for_voice(cleaned_voice)
            speed_value = _validate_speed(speed)
            speaker_value = _validate_speaker(speaker)
            if lang is not None:
                if not isinstance(lang, str) or not lang.strip():
                    raise ValueError("lang must be a non-empty string")
                voice_lang = _default_language(cleaned_voice).lower().replace("_", "-")
                requested = lang.strip().lower().replace("_", "-")
                if requested not in (voice_lang, voice_lang.split("-", 1)[0]):
                    raise ValueError(
                        f"Unsupported lang '{lang[:32]}' for Piper voice "
                        f"'{cleaned_voice}' ({_default_language(cleaned_voice)})"
                    )
            timeout = _timeout_seconds()
            binary = os.getenv("PIPER_BIN", "piper").strip() or "piper"
            argv = [binary, "--model", model_path]
            if speaker_value is not None:
                argv.extend(["--speaker", speaker_value])
            length_scale = 1.0 / speed_value
            if abs(length_scale - 1.0) > 1e-9:
                argv.extend(["--length_scale", f"{length_scale:.3f}"])
            argv.extend(["--output_file", output_wav])
            try:
                result = subprocess.run(
                    argv,
                    input=text,
                    text=True,
                    capture_output=True,
                    timeout=timeout,
                    check=False,
                    shell=False,
                )
            except subprocess.TimeoutExpired as exc:
                _remove_partial_output(output_wav)
                raise TimeoutError(
                    f"Piper synthesis timed out after {timeout:g}s"
                ) from exc
            except FileNotFoundError as exc:
                _remove_partial_output(output_wav)
                raise FileNotFoundError(
                    f"Piper binary not found: {binary[:120]}"
                ) from exc
            except OSError as exc:
                _remove_partial_output(output_wav)
                raise RuntimeError(
                    f"Piper failed to start: {type(exc).__name__}"
                ) from exc
            if result.returncode != 0:
                _remove_partial_output(output_wav)
                raise RuntimeError(
                    f"Piper exited with status {result.returncode}"
                )
            if not os.path.isfile(output_wav) or os.path.getsize(output_wav) == 0:
                _remove_partial_output(output_wav)
                raise RuntimeError("Piper produced no audio output")
        except Exception as exc:
            _remove_partial_output(output_wav)
            # Never log the prompt text (text is intentionally absent here).
            logger.error(
                "tts.piper_failed provider=%s voice=%s error=%s message=%s",
                self.name,
                voice_text,
                type(exc).__name__,
                str(exc)[:200],
            )
            raise
