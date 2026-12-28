"""Typed environment configuration specs and validation helpers.

These specs validate the typed env values that the API, bot, workers, and
scripts parse. Empty values always mean "use the code default" so existing
dotenv examples and falsey values keep working. The reference table lives in
``docs/environment.md``; drift is checked by ``tests/test_env_reference.py``.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Mapping


@dataclass(frozen=True)
class EnvSpec:
    name: str
    kind: str
    default: str
    minimum: float | None = None
    maximum: float | None = None
    choices: tuple[str, ...] = ()


_BOOL_TRUE = frozenset({"1", "true", "yes", "on"})
_BOOL_FALSE = frozenset({"0", "false", "no", "off"})


def _spec(name: str, kind: str, default: str, **kwargs) -> EnvSpec:
    return EnvSpec(name=name, kind=kind, default=default, **kwargs)


CONFIG_SPECS: tuple[EnvSpec, ...] = (
    # Redis / Discord identifiers.
    _spec("REDIS_PORT", "int", "6379", minimum=0, maximum=65535),
    _spec("REDIS_DB", "int", "0", minimum=0),
    _spec("GUILD_ID", "int", ""),
    _spec("VOICE_CHANNEL_ID", "int", ""),
    _spec("CHAT_CHANNEL_ID", "int", ""),
    # History / LLM.
    _spec("CHAT_HISTORY_MAX_MESSAGES", "int", "40", minimum=1),
    _spec("CHAT_HISTORY_MAX_CHARS", "int", "8000", minimum=1),
    _spec("CHAT_HISTORY_MAX_AGE_DAYS", "float", "14", minimum=0),
    _spec("CHAT_HISTORY_RETENTION_DAYS", "float", "90", minimum=0),
    _spec("CHAT_HISTORY_SESSION_TTL_HOURS", "float", "24", minimum=0),
    _spec("LLM_TIMEOUT_S", "float", "120", minimum=1),
    _spec("LLM_MAX_CONCURRENCY", "int", "2", minimum=1),
    _spec("LMSTUDIO_PORT", "int", "1234", minimum=1, maximum=65535),
    _spec("LMSTUDIO_CONTEXT_LENGTH", "int", "8192", minimum=1),
    _spec("LMSTUDIO_TTL_S", "int", "86400", minimum=0),
    # Status-tool cache TTLs.
    _spec("DOCKER_STATUS_CACHE_TTL", "int", "60", minimum=0),
    _spec("DISK_CACHE_TTL", "int", "30", minimum=0),
    _spec("TAILSCALE_CACHE_TTL", "int", "60", minimum=0),
    _spec("WEATHER_CACHE_TTL", "int", "900", minimum=0),
    _spec("SSL_CACHE_TTL", "int", "3600", minimum=0),
    _spec("SERVICE_HEALTH_CACHE_TTL", "int", "30", minimum=0),
    _spec("MEMORY_CACHE_TTL", "int", "30", minimum=0),
    _spec("GPU_CACHE_TTL", "int", "15", minimum=0),
    _spec("FAILED_SERVICES_CACHE_TTL", "int", "60", minimum=0),
    # Quotas, retention, and request timeouts.
    _spec("RESPONSE_TTL_S", "int", "3600"),
    _spec("PET_TTS_TTL_S", "int", "600"),
    _spec("PET_TTS_ERROR_TTL_S", "int", "600"),
    _spec("REQUEST_STAGE_TTL_S", "int", "3600"),
    _spec("REQUEST_CANCEL_TTL_S", "int", "600"),
    _spec("REQUEST_HISTORY_TTL_S", "int", "3600"),
    _spec("REQUEST_HISTORY_MAX", "int", "100"),
    _spec("CLIENT_RATE_LIMIT_PER_MINUTE", "int", "60", minimum=0),
    _spec("CLIENT_RATE_WINDOW_S", "int", "60"),
    _spec("CLIENT_QUEUE_LIMIT", "int", "4", minimum=0),
    _spec("ADMISSION_RETRY_AFTER_MIN_S", "int", "1"),
    _spec("ADMISSION_RETRY_AFTER_MAX_S", "int", "30"),
    _spec("RESPONSE_WAIT_MAX_S", "float", "120"),
    _spec("RESPONSE_MAX_WAIT_S", "float", "125"),
    # Voice / Whisper.
    _spec("VOICE_SESSION_TTL_S", "int", "60"),
    _spec("VOICE_SPEECH_MAX_AGE_S", "int", "300"),
    _spec("WHISPER_MAX_ATTEMPTS", "int", "5"),
    _spec("WHISPER_LEASE_S", "int", "120"),
    _spec("WHISPER_RETRY_BACKOFF_S", "float", "1"),
    _spec("USER_AUDIO_RETENTION_HOURS", "float", "24"),
    _spec("PLAYBACK_ORDER_GAP_TIMEOUT_S", "float", "2"),
    _spec("PLAYBACK_TIMEOUT_S", "float", "300"),
    _spec("VOICE_RELAY_ENABLED", "bool", "true"),
    _spec("VOICE_MUTED", "bool", "false"),
    _spec("VOICE_BARGE_IN_MODE", "choice", "stop_phrase_only",
          choices=("stop_phrase_only", "barge_in")),
    _spec("ECHO_PROMPT_TO_CHAT", "bool", "false"),
    # TTS / tools / ComfyUI.
    _spec("MODEL_TOOL_SELECTION", "bool", "1"),
    _spec("IMAGE_TOOL_TIMEOUT_S", "float", "60"),
    # Media/attachment limits shared by the API and client.
    _spec("MEDIA_MAX_BYTES", "int", "5242880", minimum=1),
    _spec("MEDIA_MAX_DIMENSION", "int", "8192", minimum=1),
    _spec("MEDIA_MAX_REQUEST_ATTACHMENTS", "int", "4", minimum=1),
    _spec("MEDIA_ATTACHMENT_TTL_S", "int", "3600", minimum=1),
    _spec("MEDIA_ATTACHMENT_MAX_PER_CALLER", "int", "20", minimum=1),
    _spec("MEDIA_OUTPUT_TTL_S", "int", "3600", minimum=1),
    _spec("WEB_SEARCH_TIMEOUT_S", "float", "20"),
    _spec("TRANSLATE_TOOL_TIMEOUT_S", "float", "20"),
    _spec("COMFY_OVERALL_TIMEOUT_S", "float", "900"),
    _spec("COMFY_RECV_TIMEOUT_S", "float", "300"),
    _spec("PIPER_TIMEOUT_S", "float", "60", minimum=0.001),
    _spec("KOKORO_DEVICE", "choice", "cpu", choices=("cpu", "gpu")),
    # Logging / URLs / JSON.
    _spec("LOG_FORMAT", "choice", "text", choices=("text", "json")),
    _spec(
        "LOG_LEVEL",
        "choice",
        "INFO",
        choices=("CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG", "NOTSET"),
    ),
    _spec("WHISPER_URL", "url", "http://127.0.0.1:9191/inference"),
    _spec("DORF_API_URL", "url", "http://127.0.0.1:8100"),
    _spec("LEVEL_ROLE_MAPPING_JSON", "json_object", ""),
    _spec("DORF_BACKGROUND_BOT", "bool", ""),
)

SPECS_BY_NAME = {spec.name: spec for spec in CONFIG_SPECS}


def parse_value(spec: EnvSpec, raw: str) -> object:
    text = str(raw).strip()
    if text == "":
        return None
    if spec.kind == "int":
        try:
            value = int(text)
        except ValueError as exc:
            raise ValueError(f"must be an integer, got {text!r}") from exc
        if spec.minimum is not None and value < spec.minimum:
            raise ValueError(f"must be >= {spec.minimum:g}, got {value}")
        if spec.maximum is not None and value > spec.maximum:
            raise ValueError(f"must be <= {spec.maximum:g}, got {value}")
        return value
    if spec.kind == "float":
        try:
            value = float(text)
        except ValueError as exc:
            raise ValueError(f"must be a number, got {text!r}") from exc
        if not math.isfinite(value):
            raise ValueError(f"must be finite, got {text!r}")
        if spec.minimum is not None and value < spec.minimum:
            raise ValueError(f"must be >= {spec.minimum:g}, got {value}")
        if spec.maximum is not None and value > spec.maximum:
            raise ValueError(f"must be <= {spec.maximum:g}, got {value}")
        return value
    if spec.kind == "bool":
        cleaned = text.lower()
        if cleaned in _BOOL_TRUE:
            return True
        if cleaned in _BOOL_FALSE:
            return False
        raise ValueError(f"must be a boolean (true/false/1/0/yes/no/on/off), got {text!r}")
    if spec.kind == "choice":
        cleaned = text.lower().replace("-", "_").replace(" ", "_")
        if spec.name == "LOG_LEVEL":
            cleaned = cleaned.upper()
        if spec.name == "VOICE_BARGE_IN_MODE":
            from_aliases = {
                "stop": "stop_phrase_only",
                "stop_phrase": "stop_phrase_only",
                "stop_phrase_only": "stop_phrase_only",
                "barge": "barge_in",
                "barge_in": "barge_in",
            }
            cleaned = from_aliases.get(cleaned, cleaned)
        if cleaned not in spec.choices:
            raise ValueError(
                f"must be one of: {', '.join(spec.choices)}, got {text!r}"
            )
        return cleaned
    if spec.kind == "url":
        if not (text.startswith("http://") or text.startswith("https://")):
            raise ValueError(f"must be an http(s) URL, got {text!r}")
        return text
    if spec.kind == "json_object":
        try:
            value = json.loads(text)
        except ValueError as exc:
            raise ValueError(f"must be valid JSON: {exc}") from exc
        if not isinstance(value, dict):
            raise ValueError("must be a JSON object")
        return value
    raise ValueError(f"unsupported spec kind: {spec.kind}")


def validate_values(values: Mapping[str, str], source: str = "") -> list[str]:
    """Return validation errors for known typed env values.

    Blank or missing values are valid and fall back to the documented default.
    """
    errors: list[str] = []
    prefix = f"{source}: " if source else ""
    for spec in CONFIG_SPECS:
        if spec.name not in values:
            continue
        raw = values[spec.name]
        if not str(raw).strip():
            continue
        try:
            parse_value(spec, raw)
        except ValueError as exc:
            errors.append(f"{prefix}{spec.name} {exc}")
    return errors


def count_valid(values: Mapping[str, str]) -> int:
    """Count non-empty typed settings present in ``values``."""
    total = 0
    for spec in CONFIG_SPECS:
        if spec.name in values and str(values[spec.name]).strip():
            try:
                parse_value(spec, values[spec.name])
            except ValueError:
                continue
            total += 1
    return total
