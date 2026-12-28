"""In-memory DORF API sandbox for pet UI development.

Run without Discord credentials, Redis, Docker, or LM Studio:

    cd api && poetry run uvicorn mock_app:app --host 127.0.0.1 --port 8100 --reload

The module mirrors the pet API contract used by the Godot and Android clients
with deterministic echo/stub replies, fake stage progression, in-memory request
state/history, cancellation, quick-check cards/links, and generated WAV speech.
It performs no network or filesystem I/O.
"""

from __future__ import annotations

import asyncio
import io
import json
import math
import re
import struct
import threading
import time
import uuid
import wave
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

try:
    from contract import (
        CONTRACT,
        DEFAULT_LANGUAGE,
        LANGUAGE_CATALOG,
        LIMITS,
        PET_CHECKS,
        normalize_language,
    )
    import media as media_utils
except ImportError:  # allow `uvicorn api.mock_app:app` from the repo root
    from api.contract import (
        CONTRACT,
        DEFAULT_LANGUAGE,
        LANGUAGE_CATALOG,
        LIMITS,
        PET_CHECKS,
        normalize_language,
    )
    from api import media as media_utils

APP_NAME = "DORF API (mock)"
STAGE_SECONDS = 0.2
TTS_DELAY_SECONDS = 0.15
FETCH_MAX_WAIT_S = 2.0
FETCH_POLL_S = 0.05
STREAM_HEARTBEAT_S = 5.0
STREAM_MAX_WAIT_S = 30.0
STREAM_POLL_S = 0.05

QUEUES = CONTRACT["queues"]
KEY_PREFIXES = CONTRACT["key_prefixes"]
REQUEST_ID_RE = re.compile(CONTRACT["patterns"]["request_id"])
ID_RE = re.compile(CONTRACT["patterns"]["id"])
SESSION_ID_RE = re.compile(CONTRACT["patterns"]["session_id"])
IDEMPOTENCY_KEY_RE = re.compile(CONTRACT["patterns"]["idempotency_key"])
REQUEST_STAGES = list(
    CONTRACT["api"].get("request_stages")
    or ["queued", "working", "checking_services", "checking_gpu", "generating", "ready", "failed", "cancelled"]
)
TTS_STAGES = list(
    CONTRACT["api"].get("tts_stages")
    or ["tts_queued", "tts_generating", "tts_ready", "tts_failed", "tts_cancelled"]
)
MAX_PROMPT_CHARS = LIMITS["prompt_max_chars"]
MAX_BODY_BYTES = LIMITS["query_body_max_bytes"]
MAX_FOLLOWUP_QUESTION = LIMITS["followup_question_max_chars"]
MAX_FOLLOWUP_ANSWER = LIMITS["followup_answer_max_chars"]
HISTORY_MAX = LIMITS["request_history_max"]
HISTORY_LIST_LIMIT_MAX = LIMITS["request_history_list_limit_max"]
REQUEST_EVENT_MAX = LIMITS["request_event_max"]
_MEDIA_CONFIG = CONTRACT.get("media") or {}
MEDIA_MIME_TYPES = tuple(str(item) for item in (_MEDIA_CONFIG.get("mime_types") or ()))
MEDIA_ENDPOINTS = dict(_MEDIA_CONFIG.get("endpoints") or {})
MEDIA_MAX_BYTES = LIMITS["media_max_bytes"]
MEDIA_MAX_DIMENSION = LIMITS["media_max_dimension"]
MEDIA_MAX_REQUEST_ATTACHMENTS = LIMITS["media_max_request_attachments"]
MEDIA_ATTACHMENT_TTL_S = LIMITS["media_attachment_ttl_s"]
MEDIA_ATTACHMENT_MAX_PER_CALLER = LIMITS["media_attachment_max_per_caller"]
MEDIA_OUTPUT_TTL_S = LIMITS["media_output_ttl_s"]
STREAM_EVENTS = ("stage", "text_delta", "text_final", "tts_ready", "error")
_PET_CHECK_LOOKUP = {
    check["id"].casefold(): check for check in PET_CHECKS
}
_PET_CHECK_LOOKUP.update({
    check["label"].casefold(): check for check in PET_CHECKS
})
_TERMINAL_STAGES = {"ready", "failed", "cancelled"}


@dataclass
class MockRequest:
    request_id: str
    query: str
    source: str
    caller: str
    queue: str
    seq: int
    created_at: float
    queued_at: float
    context: dict[str, str] | None = None
    language: str | None = None
    session_id: str | None = None
    speech_deferred: bool = False
    quick_check: str | None = None
    attachments: list[dict[str, Any]] = field(default_factory=list)
    stage: str = "queued"
    started_at: float | None = None
    updated_at: float | None = None
    finished_at: float | None = None
    result_text: str | None = None
    result_extra: dict[str, Any] = field(default_factory=dict)
    result_status: str = "pending"
    cancelled: bool = False
    cancel_reason: str | None = None
    error: str | None = None
    card: dict[str, Any] | None = None
    effective_language: str | None = None
    language_meta: dict[str, Any] | None = None
    tts_requested: bool = False
    tts_status: str | None = None
    tts_started_at: float | None = None
    tts_updated_at: float | None = None
    tts_bytes: bytes | None = None
    events: list[dict[str, Any]] = field(default_factory=list)
    event_seq: int = 0

    def metadata(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "stage": self.stage,
            "source": self.source,
            "client": self.source,
            "caller": self.caller,
            "queue": self.queue,
            "cancelled": self.cancelled,
            "result_status": self.result_status,
            "result_ready": self.result_status == "ready",
            "result_available": self.result_status != "pending",
            "tts_status": self.tts_status,
            "queued_at": self.queued_at,
            "started_at": self.started_at,
            "updated_at": self.updated_at,
            "finished_at": self.finished_at,
            "elapsed_seconds": _elapsed(self),
            "error": self.error,
        }


_LOCK = threading.RLock()
_REQUESTS: dict[str, MockRequest] = {}
_HISTORY: list[str] = []
_IDEMPOTENCY: dict[str, tuple[str, str]] = {}
_ATTACHMENTS: dict[str, dict[str, Any]] = {}
_MEDIA: dict[str, dict[str, Any]] = {}
_SEQUENCE = 0
_STARTED_AT = time.monotonic()


def reset_state() -> None:
    """Clear all mock state (used by tests and reloads)."""
    global _SEQUENCE, _STARTED_AT
    with _LOCK:
        _REQUESTS.clear()
        _HISTORY.clear()
        _IDEMPOTENCY.clear()
        _ATTACHMENTS.clear()
        _MEDIA.clear()
        _SEQUENCE = 0
        _STARTED_AT = time.monotonic()


def _utc_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _elapsed(req: MockRequest, now: float | None = None) -> float | None:
    if req.queued_at is None:
        return None
    end = req.finished_at if req.finished_at is not None else (now or time.time())
    return round(max(0.0, end - req.queued_at), 3)


def _api_version() -> str:
    return str(CONTRACT["api"].get("version") or "0.1.0")


def _limits_payload() -> dict[str, Any]:
    limits = {
        "max_prompt_chars": MAX_PROMPT_CHARS,
        "queue_limit": LIMITS["queue_limit"],
        "queue_limits": dict(CONTRACT["queue_limits"]),
        "query_body_max_bytes": MAX_BODY_BYTES,
        "followup_question_max_chars": MAX_FOLLOWUP_QUESTION,
        "followup_answer_max_chars": MAX_FOLLOWUP_ANSWER,
        "response_job_deadline_s": LIMITS["response_job_deadline_s"],
        "response_ttl_s": LIMITS["response_ttl_s"],
        "request_stage_ttl_s": LIMITS["request_stage_ttl_s"],
        "request_cancel_ttl_s": LIMITS["request_cancel_ttl_s"],
        "pet_tts_ttl_s": LIMITS["pet_tts_ttl_s"],
        "pet_tts_retry_cooldown_s": LIMITS["pet_tts_retry_cooldown_s"],
        "request_history_ttl_s": LIMITS["request_history_ttl_s"],
        "request_history_max": LIMITS["request_history_max"],
        "request_history_list_limit_max": HISTORY_LIST_LIMIT_MAX,
        "request_event_max": LIMITS["request_event_max"],
        "request_event_ttl_s": LIMITS["request_event_ttl_s"],
        "stream_heartbeat_s": STREAM_HEARTBEAT_S,
        "stream_max_wait_s": STREAM_MAX_WAIT_S,
        "client_rate_limit_per_minute": LIMITS["client_rate_limit_per_minute"],
        "client_rate_window_s": LIMITS["client_rate_window_s"],
        "client_queue_limit": LIMITS["client_queue_limit"],
        "admission_retry_after_min_s": LIMITS["admission_retry_after_min_s"],
        "admission_retry_after_max_s": LIMITS["admission_retry_after_max_s"],
        "client_response_wait_max_s": LIMITS["client_response_wait_max_s"],
        "api_response_max_wait_s": LIMITS["api_response_max_wait_s"],
        "admin_deadletter_sample_default": LIMITS["admin_deadletter_sample_default"],
        "admin_deadletter_sample_max": LIMITS["admin_deadletter_sample_max"],
        "admin_deadletter_action_default": LIMITS["admin_deadletter_action_default"],
        "admin_deadletter_action_max": LIMITS["admin_deadletter_action_max"],
        "media_max_bytes": MEDIA_MAX_BYTES,
        "media_max_dimension": MEDIA_MAX_DIMENSION,
        "media_max_request_attachments": MEDIA_MAX_REQUEST_ATTACHMENTS,
        "media_attachment_ttl_s": MEDIA_ATTACHMENT_TTL_S,
        "media_attachment_max_per_caller": MEDIA_ATTACHMENT_MAX_PER_CALLER,
        "media_output_ttl_s": MEDIA_OUTPUT_TTL_S,
    }
    return limits


def _capabilities_values() -> dict[str, Any]:
    configured = CONTRACT["api"].get("capabilities") or {}
    caps: dict[str, Any] = {
        "request_cancel": True,
        "unified_stages": True,
        "stage_timestamps": True,
        "queue_position": True,
        "tts_states": True,
        "tts_on_demand": True,
        "streaming": True,
        "request_history": True,
        "request_purge": True,
        "admission_feedback": True,
        "scoped_clients": True,
        "per_client_rate_limit": True,
        "per_client_queue_limit": True,
        "language_preferences": True,
        "translation": True,
        "links": True,
        "attachments": True,
        "media": True,
        "media_input": True,
        "media_output": True,
        "desktop_followup_context": True,
        "desktop_quick_checks": True,
    }
    for key, value in configured.items():
        caps[key] = bool(value)
    caps["context_clients"] = ["android", "godot"]
    caps["quick_check_clients"] = ["android", "godot"]
    return caps


def _admission_payload() -> dict[str, Any]:
    return {
        "codes": {
            "queue_full": 503,
            "worker_offline": 503,
            "queue_unavailable": 503,
            "rate_limited": 429,
        },
        "status_codes": {
            "queue_full": 503,
            "worker_offline": 503,
            "queue_unavailable": 503,
            "rate_limited": 429,
        },
        "headers": [
            "Retry-After",
            "X-Queue-Depth",
            "X-Queue-Limit",
            "X-RateLimit-Limit",
            "X-RateLimit-Remaining",
            "X-RateLimit-Reset",
        ],
        "retry_after": {
            "min_s": LIMITS["admission_retry_after_min_s"],
            "max_s": LIMITS["admission_retry_after_max_s"],
            "adaptive": True,
        },
    }


def _rate_limits_payload() -> dict[str, Any]:
    return {
        "per_client_per_minute": LIMITS["client_rate_limit_per_minute"],
        "requests_per_minute": LIMITS["client_rate_limit_per_minute"],
        "window_s": LIMITS["client_rate_window_s"],
        "enabled": LIMITS["client_rate_limit_per_minute"] > 0,
        "client_queue_limit": LIMITS["client_queue_limit"],
        "adaptive_retry_after": {
            "min_s": LIMITS["admission_retry_after_min_s"],
            "max_s": LIMITS["admission_retry_after_max_s"],
        },
        "headers": _admission_payload()["headers"],
    }


def _history_payload() -> dict[str, Any]:
    return {
        "enabled": True,
        "endpoint": "/api/requests",
        "ttl_s": LIMITS["request_history_ttl_s"],
        "max": HISTORY_MAX,
        "max_entries": HISTORY_MAX,
        "list_limit_max": HISTORY_LIST_LIMIT_MAX,
        "limit_max": HISTORY_LIST_LIMIT_MAX,
        "metadata_only": True,
        "newest_first": True,
    }


def _purge_payload() -> dict[str, Any]:
    return {
        "enabled": True,
        "delete_terminal_method": "DELETE",
        "delete_terminal_path": "/api/requests/{request_id}",
        "endpoints": [
            "DELETE /api/requests/{request_id}/purge",
            "POST /api/requests/{request_id}/purge",
        ],
        "status_codes": {"purged": 200, "invalid": 422, "unknown": 404, "unavailable": 503},
    }


def _ttl_values() -> dict[str, Any]:
    return {
        "response_ttl_s": LIMITS["response_ttl_s"],
        "request_stage_ttl_s": LIMITS["request_stage_ttl_s"],
        "request_cancel_ttl_s": LIMITS["request_cancel_ttl_s"],
        "pet_tts_ttl_s": LIMITS["pet_tts_ttl_s"],
        "pet_tts_retry_cooldown_s": LIMITS["pet_tts_retry_cooldown_s"],
        "request_history_ttl_s": LIMITS["request_history_ttl_s"],
        "request_event_ttl_s": LIMITS["request_event_ttl_s"],
        "media_attachment_ttl_s": MEDIA_ATTACHMENT_TTL_S,
        "media_output_ttl_s": MEDIA_OUTPUT_TTL_S,
    }


def _media_payload() -> dict[str, Any]:
    return {
        "enabled": True,
        "input": True,
        "output": True,
        "vision": False,
        "max_bytes": MEDIA_MAX_BYTES,
        "max_dimension": MEDIA_MAX_DIMENSION,
        "max_request_attachments": MEDIA_MAX_REQUEST_ATTACHMENTS,
        "max_attachments_per_caller": MEDIA_ATTACHMENT_MAX_PER_CALLER,
        "attachment_ttl_s": MEDIA_ATTACHMENT_TTL_S,
        "output_ttl_s": MEDIA_OUTPUT_TTL_S,
        "mime_types": list(MEDIA_MIME_TYPES),
        "kinds": ["image"],
        "endpoints": dict(MEDIA_ENDPOINTS),
    }


def _capabilities_payload() -> dict[str, Any]:
    caps = _capabilities_values()
    limits = _limits_payload()
    tts_config = CONTRACT.get("tts") or {}
    providers = sorted((tts_config.get("providers") or {}).keys())
    stream = CONTRACT["api"].get("streaming") or {}
    return {
        "api_version": _api_version(),
        "version": _api_version(),
        "git_sha": "mock",
        "contract_schema_version": CONTRACT["schema_version"],
        "schema_version": CONTRACT["schema_version"],
        "capabilities": caps,
        "features": caps,
        "limits": limits,
        "admission": _admission_payload(),
        "rate_limits": _rate_limits_payload(),
        "history": _history_payload(),
        "media": _media_payload(),
        "purge": _purge_payload(),
        "stream": {
            "enabled": True,
            "transport": "sse",
            "endpoint": "/api/requests/{request_id}/events",
            "aliases": ["/api/v1/requests/{request_id}/events"],
            "events": list(STREAM_EVENTS),
            "heartbeat_s": STREAM_HEARTBEAT_S,
            "max_wait_s": STREAM_MAX_WAIT_S,
            "reconnect": {"last_event_id": True, "since_query": True},
            "content_type": "text/event-stream",
        },
        "ttls": _ttl_values(),
        "error_codes": _admission_payload()["codes"],
        "clients": {
            "scoped_tokens": True,
            "named_token_count": 0,
            "default_caller_labels": ["desktop", "tailscale", "legacy"],
        },
        "request_cancel": bool(caps.get("request_cancel", True)),
        "unified_stages": bool(caps.get("unified_stages", True)),
        "streaming": True,
        "tts_on_demand": bool(caps.get("tts_on_demand", True)),
        "request_history": True,
        "admission_feedback": True,
        "scoped_clients": True,
        "language_preferences": True,
        "translation": True,
        "links": True,
        "attachments": True,
        "media_input": True,
        "media_output": True,
        "desktop_followup_context": True,
        "desktop_quick_checks": True,
        "context_clients": ["android", "godot"],
        "quick_check_clients": ["android", "godot"],
        "pet_checks": [dict(check) for check in PET_CHECKS],
        "languages": {
            "default": DEFAULT_LANGUAGE,
            "catalog": [dict(entry) for entry in LANGUAGE_CATALOG],
        },
        "max_prompt_chars": MAX_PROMPT_CHARS,
        "queue_limit": LIMITS["queue_limit"],
        "queue_limits": dict(CONTRACT["queue_limits"]),
        "models": {
            "tts": providers,
            "default_tts_provider": str(tts_config.get("default_provider") or "kokoro"),
        },
        "stages": {"request": REQUEST_STAGES, "tts": TTS_STAGES},
        "cancel_status_codes": {
            "accepted": 202,
            "already_cancelled": 202,
            "invalid": 422,
            "unknown": 404,
            "finished": 409,
        },
        "purge_status_codes": {
            "purged": 200,
            "invalid": 422,
            "unknown": 404,
            "unavailable": 503,
        },
        "stream_transport": stream.get("transport", "sse"),
    }


def _version_payload() -> dict[str, Any]:
    caps = _capabilities_values()
    limits = _limits_payload()
    return {
        "name": "DORF API",
        "api_version": _api_version(),
        "version": _api_version(),
        "git_sha": "mock",
        "contract_schema_version": CONTRACT["schema_version"],
        "schema_version": CONTRACT["schema_version"],
        "capabilities": caps,
        "features": caps,
        "limits": limits,
        "admission": _admission_payload(),
        "rate_limits": _rate_limits_payload(),
        "history": _history_payload(),
        "media": _media_payload(),
        "uptime_seconds": round(time.monotonic() - _STARTED_AT, 3),
        "timestamp": _utc_timestamp(),
    }


def _queue_depth(queue: str) -> int:
    return sum(
        1
        for req in _REQUESTS.values()
        if req.queue == queue and req.stage not in _TERMINAL_STAGES
    )


def _health_payload() -> dict[str, Any]:
    queues = CONTRACT["health"]["queues"]
    worker_queues = CONTRACT["health"]["worker_queues"]
    dead_queues = CONTRACT["health"]["dead_letter_queues"]
    tts_providers = CONTRACT["health"]["tts_providers"]
    bots = CONTRACT["health"]["discord_bots"]
    return {
        "status": "ok",
        "redis": True,
        "version": _api_version(),
        "git_sha": "mock",
        "uptime_seconds": round(time.monotonic() - _STARTED_AT, 3),
        "timestamp": _utc_timestamp(),
        "mock": True,
        "components": {
            "redis": {"status": "ok", "ok": True, "latency_ms": 0.0, "detail": "in-memory mock"},
            "workers": {
                "status": "ok",
                "ok": True,
                "detail": None,
                "queues": {
                    queue: {"ready": True, "ttl_seconds": 15, "age_seconds": 0.0}
                    for queue in worker_queues
                },
            },
            "queues": {
                "status": "ok",
                "ok": True,
                "detail": None,
                "items": {
                    queue: {
                        "depth": _queue_depth(queue),
                        "limit": CONTRACT["queue_limits"].get(queue),
                    }
                    for queue in queues
                },
            },
            "dead_letters": {
                "status": "ok",
                "ok": True,
                "detail": None,
                "counts": {queue: 0 for queue in dead_queues},
                "total": 0,
            },
            "tts": {
                "status": "ok",
                "ok": True,
                "detail": "mock provider",
                "providers": {
                    name: {"ready": True, "status": "ok", "error": None, "ttl_seconds": 15}
                    for name in tts_providers
                },
            },
            "whisper_http": {
                "status": "unconfigured",
                "ok": None,
                "detail": "mock mode",
                "url": None,
                "latency_ms": None,
            },
            "discord": {
                "status": "ok",
                "ok": True,
                "detail": "mock mode",
                "bots": {
                    name: {"present": True, "ttl_seconds": 15, "age_seconds": 0.0}
                    for name in bots
                },
            },
            "model": {
                "status": "ok",
                "ok": True,
                "detail": "deterministic echo stub",
                "url": None,
                "latency_ms": 0.0,
            },
        },
    }


class MockAPIError(HTTPException):
    """HTTP error with an explicit machine-readable code."""

    def __init__(
        self,
        status_code: int,
        detail: str,
        *,
        code: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(status_code=status_code, detail=detail, headers=headers)
        self.code = code


def _error_code(status_code: int) -> str:
    return {
        400: "bad_request",
        401: "unauthorized",
        403: "forbidden",
        404: "not_found",
        409: "conflict",
        413: "payload_too_large",
        422: "unprocessable_entity",
        429: "too_many_requests",
        503: "service_unavailable",
        504: "gateway_timeout",
    }.get(status_code, f"http_{status_code}")


app = FastAPI(
    title=APP_NAME,
    version=_api_version(),
    description=(
        "Self-contained in-memory mock of the DORF pet API for desktop/Android "
        "UI development. No Redis, Discord, Docker, or LM Studio is used."
    ),
)


@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    supplied = request.headers.get("x-request-id") or ""
    request_id = supplied if REQUEST_ID_RE.fullmatch(supplied) else uuid.uuid4().hex
    request.state.request_id = request_id
    response = await call_next(request)
    response.headers["X-Request-ID"] = request_id
    return response


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
    headers = dict(getattr(exc, "headers", None) or {})
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "detail": detail,
            "code": getattr(exc, "code", None) or _error_code(exc.status_code),
            "request_id": getattr(request.state, "request_id", None),
        },
        headers=headers,
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    return JSONResponse(
        status_code=422,
        content={
            "detail": "Invalid query request",
            "code": "unprocessable_entity",
            "request_id": getattr(request.state, "request_id", None),
        },
    )


def _append_event(req: MockRequest, event_type: str, **fields: Any) -> dict[str, Any] | None:
    if event_type not in STREAM_EVENTS:
        return None
    req.event_seq += 1
    event = {
        "id": req.event_seq,
        "type": event_type,
        "request_id": req.request_id,
        "timestamp": time.time(),
        **fields,
    }
    req.events.append(event)
    if len(req.events) > REQUEST_EVENT_MAX:
        req.events = req.events[-REQUEST_EVENT_MAX:]
    return event


def _make_wav(seed: str) -> bytes:
    """Generate a small deterministic valid mono 16-bit PCM WAV."""
    sample_rate = 8000
    frames = 2000
    frequency = 220 + (sum(ord(char) for char in seed) % 440)
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        samples = bytearray()
        for index in range(frames):
            value = int(1500 * math.sin(2 * math.pi * frequency * index / sample_rate))
            samples.extend(value.to_bytes(2, "little", signed=True))
        wav.writeframes(bytes(samples))
    return buffer.getvalue()


def _make_png(width: int = 16, height: int = 10) -> bytes:
    """Build a small deterministic valid RGB PNG using stdlib only."""
    def chunk(kind: bytes, payload: bytes) -> bytes:
        body = kind + payload
        return (
            struct.pack(">I", len(payload))
            + body
            + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)
        )

    raw = b"".join(
        b"\x00" + bytes((24, 64, 120)) * width for _ in range(height)
    )
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def _caller_for_request(request: Request) -> str:
    if request.headers.get("x-tailscale-user"):
        return "tailscale"
    if request.headers.get("x-dorf-token"):
        return "desktop"
    return "legacy"


def _mock_media_expired(entry: dict[str, Any]) -> bool:
    return float(entry.get("expires_at") or 0) <= time.time()


def _delete_mock_media(media_id: str) -> int:
    removed = 0
    if media_id in _MEDIA:
        del _MEDIA[media_id]
        removed += 1
    if media_id in _ATTACHMENTS:
        del _ATTACHMENTS[media_id]
        removed += 1
    return removed


def _load_mock_media(media_id: str) -> dict[str, Any] | None:
    for store in (_MEDIA, _ATTACHMENTS):
        entry = store.get(media_id)
        if entry is None:
            continue
        if _mock_media_expired(entry):
            store.pop(media_id, None)
            continue
        return entry
    return None


def _schedule_tts(req: MockRequest, now: float) -> None:
    if req.tts_status == "tts_ready" and req.tts_bytes:
        return
    if req.tts_status in ("tts_queued", "tts_generating"):
        return
    req.tts_requested = True
    req.tts_status = "tts_queued"
    req.tts_started_at = now
    req.tts_updated_at = now
    req.updated_at = now
    req.tts_bytes = None


def _complete_request(req: MockRequest, now: float) -> None:
    if req.quick_check:
        check = _PET_CHECK_LOOKUP.get(req.quick_check)
        if check and check["stage"] == "checking_gpu":
            text = "Reading from one GPU."
            card = {
                "kind": "gpu",
                "checked_at": int(now),
                "rows": [
                    {
                        "label": "mock-host",
                        "detail": "Mock GPU: 12% util, 48 C",
                        "attention": False,
                    }
                ],
            }
        else:
            text = "All 2 services responded successfully."
            card = {
                "kind": "services",
                "checked_at": int(now),
                "rows": [
                    {"label": "Dorf API", "detail": "Ready (mock)", "attention": False},
                    {"label": "Whisper HTTP", "detail": "Ready (mock)", "attention": False},
                ],
            }
        req.result_text = text
        req.card = card
        req.result_extra = {"card": card}
    else:
        text = f"Mock reply: {req.query}"
        if req.context:
            text += f"\n(Follow-up to: {req.context['question']})"
        if req.attachments:
            names = ", ".join(
                str(item.get("name") or item.get("media_id"))
                for item in req.attachments
            )
            text += f"\n(Attachments: {names})"
        extra: dict[str, Any] = {}
        if (
            "link" in req.query.casefold()
            or "search" in req.query.casefold()
            or "http://" in req.query
            or "https://" in req.query
        ):
            links = re.findall(r"https?://[^\s<>]+", req.query)[:5]
            if not links:
                links = ["https://example.invalid/dorf/mock"]
                text += "\nMock link: https://example.invalid/dorf/mock"
            extra["links"] = links
        lowered = req.query.casefold()
        if any(
            keyword in lowered
            for keyword in (
                "draw",
                "generate image",
                "image of",
                "picture of",
                "create an image",
                "make an image",
                "paint",
            )
        ):
            media_id = uuid.uuid4().hex
            data = _make_png()
            expires_at = int(now) + MEDIA_OUTPUT_TTL_S
            _MEDIA[media_id] = {
                "id": media_id,
                "media_id": media_id,
                "kind": "image",
                "mime": "image/png",
                "bytes": len(data),
                "width": 16,
                "height": 10,
                "ext": "png",
                "request_id": req.request_id,
                "created_at": now,
                "expires_at": expires_at,
                "data": data,
            }
            descriptor = {
                "id": media_id,
                "url": f"/api/media/{media_id}",
                "kind": "image",
                "mime": "image/png",
                "bytes": len(data),
                "width": 16,
                "height": 10,
            }
            extra["media"] = [descriptor]
            text += f"\nMock image: /api/media/{media_id}"
        req.result_text = text
        req.result_extra = extra
        req.card = None
    req.result_status = "ready"
    req.finished_at = now
    req.updated_at = now
    if req.source == "godot" and not req.speech_deferred:
        _schedule_tts(req, now)


def _transition(req: MockRequest, new_stage: str, now: float) -> None:
    if req.stage == new_stage:
        return
    req.stage = new_stage
    req.updated_at = now
    if new_stage in ("working", "checking_services", "checking_gpu", "generating"):
        if req.started_at is None:
            req.started_at = now
    if new_stage == "ready":
        _complete_request(req, now)
        _append_event(req, "text_delta", text=req.result_text, index=0, final=True)
        _append_event(req, "text_final", text=req.result_text)
    _append_event(
        req,
        "stage",
        stage=new_stage,
        source=req.source,
        client=req.source,
        caller=req.caller,
        queue=req.queue,
        cancelled=req.cancelled,
        queued_at=req.queued_at,
        started_at=req.started_at,
        updated_at=req.updated_at,
        finished_at=req.finished_at,
        tts_status=req.tts_status,
    )


def _refresh(req: MockRequest, now: float | None = None) -> None:
    now = now if now is not None else time.time()
    if req.stage in ("cancelled", "failed"):
        return
    if req.stage != "ready":
        step = float(STAGE_SECONDS)
        elapsed = max(0.0, now - req.created_at)
        if req.quick_check:
            check = _PET_CHECK_LOOKUP.get(req.quick_check)
            check_stage = check["stage"] if check else "checking_services"
            sequence = ("queued", check_stage, "ready")
        else:
            sequence = ("queued", "working", "generating", "ready")
        if step <= 0:
            index = len(sequence) - 1
        else:
            index = min(len(sequence) - 1, int(elapsed // max(0.001, step)))
        if index > 0 and req.started_at is None:
            req.started_at = req.created_at + max(0.0, step)
        _transition(req, sequence[index], now)
    if req.stage == "ready" and req.tts_status in ("tts_queued", "tts_generating"):
        tts_delay = float(TTS_DELAY_SECONDS)
        tts_elapsed = now - (req.tts_started_at if req.tts_started_at is not None else now)
        if tts_delay <= 0 or tts_elapsed >= tts_delay:
            req.tts_status = "tts_ready"
            req.tts_updated_at = now
            req.updated_at = now
            req.tts_bytes = _make_wav(req.request_id)
            _append_event(
                req,
                "tts_ready",
                status="tts_ready",
                url=f"/api/tts/{req.request_id}",
            )
        elif tts_elapsed >= tts_delay / 2:
            if req.tts_status == "tts_queued":
                req.tts_status = "tts_generating"
                req.tts_updated_at = now
                req.updated_at = now


def _queue_position(req: MockRequest) -> tuple[int | None, int | None]:
    if req.stage != "queued":
        depth = _queue_depth(req.queue) if req.queue else None
        return None, depth
    depth = _queue_depth(req.queue)
    earlier = sum(
        1
        for other in _REQUESTS.values()
        if other.queue == req.queue
        and other.stage == "queued"
        and other.seq < req.seq
    )
    return earlier + 1, depth


def _state_payload(req: MockRequest, now: float | None = None) -> dict[str, Any]:
    now = now if now is not None else time.time()
    _refresh(req, now)
    queue_position, queue_depth = _queue_position(req)
    tts_status = req.tts_status
    return {
        "request_id": req.request_id,
        "stage": req.stage,
        "source": req.source,
        "client": req.source,
        "caller": req.caller,
        "queue": req.queue,
        "queue_position": queue_position,
        "queue_depth": queue_depth,
        "in_flight": req.stage not in _TERMINAL_STAGES and req.stage != "queued",
        "queued_at": req.queued_at,
        "started_at": req.started_at,
        "updated_at": req.updated_at,
        "finished_at": req.finished_at,
        "elapsed_seconds": _elapsed(req, now),
        "result_available": req.result_status != "pending",
        "result_ready": req.result_status == "ready",
        "result_status": req.result_status,
        "tts_status": tts_status,
        "tts_stage": tts_status,
        "tts_updated_at": req.tts_updated_at,
        "tts": (
            {"status": tts_status, "updated_at": req.tts_updated_at}
            if tts_status is not None
            else None
        ),
        "cancelled": req.cancelled,
        "error": req.error,
        "effective_language": req.effective_language,
        "language": req.language_meta,
        "card": req.card,
    }


def _fetch_payload(req: MockRequest) -> dict[str, Any] | None:
    if req.result_status == "pending":
        return None
    if req.result_status == "cancelled":
        if req.source == "android":
            return {"response": "", "cancelled": True, "speech_on_demand": True}
        return {"response": ""}
    if req.result_status == "ready":
        text = req.result_text or ""
        if req.source == "android":
            result: dict[str, Any] = {"response": text, "speech_on_demand": True}
            if req.card is not None:
                result["card"] = req.card
            if req.result_extra.get("links"):
                result["links"] = list(req.result_extra["links"])
            if req.result_extra.get("media"):
                result["media"] = list(req.result_extra["media"])
            return result
        return {"response": text}
    return {"response": ""}


def _validate_request_id(request_id: str) -> None:
    if not ID_RE.fullmatch(request_id) or not IDEMPOTENCY_KEY_RE.fullmatch(request_id):
        raise HTTPException(status_code=422, detail="Invalid request ID")


async def _read_json_object(request: Request) -> dict[str, Any]:
    body = await request.body()
    if len(body) > MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail="Request body is too large")
    try:
        data = json.loads(body)
    except (ValueError, RecursionError) as exc:
        raise HTTPException(status_code=422, detail="Expected a JSON request object") from exc
    if not isinstance(data, dict):
        raise HTTPException(status_code=422, detail="Expected a JSON request object")
    return data


def _validate_followup_context(value: Any) -> dict[str, str] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise HTTPException(status_code=422, detail="Invalid follow-up context")
    question = value.get("question")
    answer = value.get("answer")
    if (
        not isinstance(question, str)
        or not isinstance(answer, str)
        or not question.strip()
        or not answer.strip()
        or len(question) > MAX_FOLLOWUP_QUESTION
        or len(answer) > MAX_FOLLOWUP_ANSWER
    ):
        raise HTTPException(status_code=422, detail="Invalid follow-up context")
    return {"question": question, "answer": answer}


def _append_history(request_id: str) -> None:
    _HISTORY.append(request_id)
    if len(_HISTORY) > HISTORY_MAX:
        del _HISTORY[: len(_HISTORY) - HISTORY_MAX]


def _remove_history(request_id: str) -> None:
    while request_id in _HISTORY:
        _HISTORY.remove(request_id)


@app.get("/api/health")
@app.get("/api/status")
async def health():
    with _LOCK:
        for req in list(_REQUESTS.values()):
            _refresh(req)
        return _health_payload()


@app.get("/api/pet/status")
async def pet_status():
    return {"status": "ok"}


@app.get("/api/version")
@app.get("/api/v1/version")
async def version():
    return _version_payload()


@app.get("/api/capabilities")
@app.get("/api/v1/capabilities")
async def capabilities():
    with _LOCK:
        return _capabilities_payload()


@app.get("/api/avatar_state")
async def avatar_state():
    with _LOCK:
        active = any(req.stage not in _TERMINAL_STAGES for req in _REQUESTS.values())
    return {"state": "talking" if active else "idle"}


@app.get("/api/tts/voices")
async def tts_voices():
    tts_config = CONTRACT.get("tts") or {}
    return {
        "default_provider": str(tts_config.get("default_provider") or "kokoro"),
        "providers": dict(tts_config.get("providers") or {}),
    }


@app.post("/api/attachments", status_code=201)
async def upload_attachment(request: Request):
    content_type = request.headers.get("content-type")
    try:
        mime = media_utils.normalize_mime(content_type)
    except media_utils.MediaValidationError as exc:
        raise MockAPIError(exc.status_code, exc.detail, code=exc.code) from exc
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > MEDIA_MAX_BYTES:
            raise MockAPIError(
                413, "Image attachment exceeds the size limit", code="media_too_large"
            )
        data.extend(chunk)
    try:
        mime, ext, width, height = media_utils.parse_image(
            bytes(data),
            content_type,
            max_bytes=MEDIA_MAX_BYTES,
            max_dimension=MEDIA_MAX_DIMENSION,
        )
    except media_utils.MediaValidationError as exc:
        raise MockAPIError(exc.status_code, exc.detail, code=exc.code) from exc
    caller = _caller_for_request(request)
    now = time.time()
    with _LOCK:
        owned = sum(
            1
            for entry in _ATTACHMENTS.values()
            if entry.get("owner") == caller and not _mock_media_expired(entry)
        )
        if owned >= MEDIA_ATTACHMENT_MAX_PER_CALLER:
            raise MockAPIError(
                429,
                "Attachment limit reached; discard unused attachments or wait for expiry",
                code="attachment_limit",
                headers={"Retry-After": "60"},
            )
        media_id = uuid.uuid4().hex
        expires_at = int(now) + MEDIA_ATTACHMENT_TTL_S
        name = media_utils.sanitize_filename(request.headers.get("x-file-name"), mime)
        entry = {
            "attachment_id": media_id,
            "media_id": media_id,
            "kind": "image",
            "mime": mime,
            "bytes": len(data),
            "width": width,
            "height": height,
            "ext": ext,
            "name": name,
            "owner": caller,
            "created_at": now,
            "expires_at": expires_at,
            "data": bytes(data),
        }
        _ATTACHMENTS[media_id] = entry
    return {
        "attachment_id": media_id,
        "media_id": media_id,
        "kind": "image",
        "mime": mime,
        "bytes": len(data),
        "width": width,
        "height": height,
        "expires_at": expires_at,
        "url": f"/api/media/{media_id}",
    }


@app.delete("/api/attachments/{attachment_id}")
async def delete_attachment(attachment_id: str, request: Request):
    if not media_utils._MEDIA_ID_RE.fullmatch(attachment_id):
        raise MockAPIError(422, "Invalid attachment ID", code="unprocessable_entity")
    caller = _caller_for_request(request)
    with _LOCK:
        entry = _ATTACHMENTS.get(attachment_id)
        if entry is not None and _mock_media_expired(entry):
            _ATTACHMENTS.pop(attachment_id, None)
            entry = None
        if entry is None or entry.get("owner") != caller:
            raise MockAPIError(404, "Attachment not found or expired", code="not_found")
        _delete_mock_media(attachment_id)
    return {"attachment_id": attachment_id, "status": "deleted", "deleted": True}


@app.get("/api/media/{media_id}")
async def get_media(media_id: str):
    if not media_utils._MEDIA_ID_RE.fullmatch(media_id):
        raise MockAPIError(422, "Invalid media ID", code="unprocessable_entity")
    with _LOCK:
        entry = _load_mock_media(media_id)
        if entry is None:
            raise MockAPIError(404, "Media not found or expired", code="not_found")
        data = entry["data"]
        mime = entry["mime"]
        ext = entry["ext"]
    return Response(
        content=data,
        media_type=mime,
        headers={
            "Content-Disposition": f'inline; filename="{media_id}.{ext}"',
            "Cache-Control": "private, max-age=300",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.post("/api/process_query")
async def process_query(request: Request):
    body = await _read_json_object(request)
    raw_query = body.get("query")
    if not isinstance(raw_query, str) or not raw_query.strip():
        raise HTTPException(status_code=422, detail="Missing 'query' string field")
    if len(raw_query) > MAX_PROMPT_CHARS:
        raise HTTPException(status_code=422, detail="Query exceeds 4000 characters")
    retry_key = request.headers.get("idempotency-key")
    if retry_key is not None and not IDEMPOTENCY_KEY_RE.fullmatch(retry_key):
        raise HTTPException(status_code=422, detail="Invalid Idempotency-Key")
    client = body.get("client")
    if not isinstance(client, str):
        client = None
    mobile = client == "android"
    context = _validate_followup_context(body.get("context"))
    language_raw = body.get("language")
    language = None
    if language_raw is not None:
        try:
            language = normalize_language(language_raw)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="Unsupported language") from exc
    session_id = body.get("session_id")
    if session_id is not None and (
        not isinstance(session_id, str) or not SESSION_ID_RE.fullmatch(session_id)
    ):
        raise HTTPException(status_code=422, detail="Invalid query request")
    speech = body.get("speech")
    if speech is not None and not isinstance(speech, bool):
        raise HTTPException(status_code=422, detail="Invalid query request")
    caller = _caller_for_request(request)
    raw_attachments = body.get("attachments")
    attachment_ids: list[str] = []
    if raw_attachments is not None:
        if not isinstance(raw_attachments, list) or len(raw_attachments) > MEDIA_MAX_REQUEST_ATTACHMENTS:
            raise MockAPIError(422, "Invalid attachments", code="unprocessable_entity")
        for item in raw_attachments:
            if not isinstance(item, str) or not media_utils._MEDIA_ID_RE.fullmatch(item):
                raise MockAPIError(422, "Invalid attachments", code="unprocessable_entity")
            if item in attachment_ids:
                raise MockAPIError(422, "Invalid attachments", code="unprocessable_entity")
            attachment_ids.append(item)
    now = time.time()
    descriptors: list[dict[str, Any]] = []
    with _LOCK:
        for attachment_id in attachment_ids:
            entry = _ATTACHMENTS.get(attachment_id)
            if entry is not None and _mock_media_expired(entry):
                _ATTACHMENTS.pop(attachment_id, None)
                entry = None
            if entry is None or entry.get("owner") != caller:
                raise MockAPIError(
                    422,
                    "Attachment is missing, expired, or not owned by this caller",
                    code="invalid_attachment",
                )
            descriptors.append(
                {
                    "attachment_id": attachment_id,
                    "media_id": attachment_id,
                    "kind": "image",
                    "mime": entry["mime"],
                    "bytes": entry["bytes"],
                    "width": entry["width"],
                    "height": entry["height"],
                    "name": entry.get("name") or f"image.{entry['ext']}",
                    "expires_at": entry["expires_at"],
                }
            )
    source = "android" if mobile else "godot"
    check = (
        _PET_CHECK_LOOKUP.get(raw_query.strip().casefold())
        if context is None and not descriptors
        else None
    )
    queue = QUEUES["pet_check"] if check else QUEUES["response"]
    identity = [source, raw_query, context, session_id, language, speech]
    if attachment_ids:
        identity.extend(["attachments", attachment_ids])
    digest = json.dumps(identity, sort_keys=True, default=str)
    with _LOCK:
        global _SEQUENCE
        if retry_key is not None and retry_key in _IDEMPOTENCY:
            original_digest, original_id = _IDEMPOTENCY[retry_key]
            if original_digest != digest:
                raise HTTPException(
                    status_code=409,
                    detail="Idempotency-Key already used for a different query",
                )
            return {"unique_id": original_id}
        unique_id = uuid.uuid4().hex
        _SEQUENCE += 1
        effective = language if language not in (None, "auto") else "en"
        language_meta = (
            {
                "requested": language,
                "target_language": effective,
                "speech_language": effective,
            }
            if language is not None
            else None
        )
        req = MockRequest(
            request_id=unique_id,
            query=raw_query,
            source=source,
            caller=caller,
            queue=queue,
            seq=_SEQUENCE,
            created_at=now,
            queued_at=now,
            updated_at=now,
            context=context,
            language=language,
            session_id=session_id,
            speech_deferred=speech is False,
            quick_check=check["id"] if check else None,
            attachments=descriptors,
            effective_language=effective if language_meta else None,
            language_meta=language_meta,
        )
        _REQUESTS[unique_id] = req
        _append_history(unique_id)
        if retry_key is not None:
            _IDEMPOTENCY[retry_key] = (digest, unique_id)
        _append_event(
            req,
            "stage",
            stage="queued",
            source=source,
            client=source,
            caller=caller,
            queue=queue,
            queued_at=now,
            updated_at=now,
            cancelled=False,
        )
    return {"unique_id": unique_id}


@app.post("/api/fetch_response")
async def fetch_response(request: Request):
    body = await _read_json_object(request)
    unique_id = body.get("unique_id")
    if not isinstance(unique_id, str) or not unique_id:
        raise HTTPException(status_code=422, detail="Invalid request")
    deadline = time.monotonic() + max(0.0, float(FETCH_MAX_WAIT_S))
    while True:
        with _LOCK:
            req = _REQUESTS.get(unique_id)
            if req is not None:
                _refresh(req)
                payload = _fetch_payload(req)
            else:
                payload = None
        if payload is not None:
            return payload
        if await request.is_disconnected():
            raise HTTPException(status_code=499, detail="Client disconnected")
        if time.monotonic() >= deadline:
            raise HTTPException(status_code=504, detail="Timed out waiting for a response")
        await asyncio.sleep(max(0.001, float(FETCH_POLL_S)))


@app.get("/api/requests")
async def list_requests(limit: int = Query(default=20, ge=1, le=HISTORY_LIST_LIMIT_MAX)):
    with _LOCK:
        now = time.time()
        entries = []
        for request_id in reversed(_HISTORY):
            req = _REQUESTS.get(request_id)
            if req is None:
                continue
            _refresh(req, now)
            entries.append(req.metadata())
            if len(entries) >= limit:
                break
    return {
        "requests": entries,
        "count": len(entries),
        "limit": limit,
        "max_limit": HISTORY_LIST_LIMIT_MAX,
        "newest_first": True,
    }


@app.get("/api/requests/{request_id}")
async def request_state(request_id: str):
    _validate_request_id(request_id)
    with _LOCK:
        req = _REQUESTS.get(request_id)
        if req is None:
            raise HTTPException(status_code=404, detail="Request expired or unknown")
        return _state_payload(req)


@app.get("/api/pet/requests/{request_id}")
async def mobile_request_status(request_id: str):
    _validate_request_id(request_id)
    with _LOCK:
        req = _REQUESTS.get(request_id)
        if req is None:
            raise HTTPException(status_code=404, detail="Request expired or unknown")
        _refresh(req)
        if req.cancelled or req.result_status == "cancelled":
            stage = "cancelled"
        elif req.result_status == "ready":
            stage = "ready"
        elif req.result_status == "failed":
            stage = "failed"
        else:
            stage = req.stage
        return {"stage": stage}


def _cancel_request(request_id: str, *, purge_terminal: bool = False) -> dict[str, Any]:
    _validate_request_id(request_id)
    with _LOCK:
        req = _REQUESTS.get(request_id)
        if req is None:
            raise HTTPException(status_code=404, detail="Request expired or unknown")
        now = time.time()
        _refresh(req, now)
        if req.cancelled or req.stage == "cancelled":
            return {
                "request_id": request_id,
                "status": "already_cancelled",
                "stage": "cancelled",
                "already_cancelled": True,
                "removed": False,
                "removed_queues": [],
                "removed_inflight": [],
            }
        if req.result_status in ("ready", "failed") or req.stage in ("ready", "failed"):
            if purge_terminal:
                return _purge_request(request_id)
            raise HTTPException(
                status_code=409,
                detail="Request already completed or not cancellable",
            )
        was_queued = req.stage == "queued"
        req.cancelled = True
        req.cancel_reason = "user_cancelled"
        req.error = None
        req.stage = "cancelled"
        req.result_status = "cancelled"
        req.finished_at = now
        req.updated_at = now
        if req.tts_status not in (None, "tts_ready"):
            req.tts_status = "tts_cancelled"
            req.tts_updated_at = now
        _append_event(req, "error", code="cancelled", message="Request cancelled")
        _append_event(
            req,
            "stage",
            stage="cancelled",
            cancelled=True,
            cancel_reason="user_cancelled",
            source=req.source,
            client=req.source,
            queue=req.queue,
            queued_at=req.queued_at,
            started_at=req.started_at,
            updated_at=now,
            finished_at=now,
        )
        return {
            "request_id": request_id,
            "status": "accepted",
            "stage": "cancelled",
            "already_cancelled": False,
            "removed": was_queued,
            "removed_queues": [req.queue] if was_queued else [],
            "removed_inflight": [],
        }


@app.post("/api/requests/{request_id}/cancel", status_code=202)
@app.post("/api/pet/requests/{request_id}/cancel", status_code=202)
async def cancel_request(request_id: str):
    return _cancel_request(request_id)


@app.delete("/api/requests/{request_id}")
async def delete_request(request_id: str, response: Response):
    result = _cancel_request(request_id, purge_terminal=True)
    if result.get("status") == "purged":
        response.status_code = 200
    else:
        response.status_code = 202
    return result


def _purge_request(request_id: str) -> dict[str, Any]:
    _validate_request_id(request_id)
    with _LOCK:
        req = _REQUESTS.get(request_id)
        if req is None:
            raise HTTPException(status_code=404, detail="Request expired or unknown")
        removed_files = 1 if req.tts_status == "tts_ready" and req.tts_bytes else 0
        for media_id in [
            mid
            for mid, entry in _MEDIA.items()
            if entry.get("request_id") == request_id
        ]:
            if _delete_mock_media(media_id):
                removed_files += 1
        del _REQUESTS[request_id]
        _remove_history(request_id)
        return {
            "request_id": request_id,
            "status": "purged",
            "removed": True,
            "removed_queues": [],
            "removed_inflight": [],
            "removed_keys": 12,
            "removed_files": removed_files,
        }


@app.delete("/api/requests/{request_id}/purge")
@app.post("/api/requests/{request_id}/purge")
async def purge_request(request_id: str):
    return _purge_request(request_id)


@app.post("/api/pet/requests/{request_id}/speech", status_code=202)
async def request_speech(request_id: str):
    _validate_request_id(request_id)
    with _LOCK:
        req = _REQUESTS.get(request_id)
        if req is None:
            raise HTTPException(status_code=404, detail="No saved reply")
        now = time.time()
        _refresh(req, now)
        if (
            req.result_status != "ready"
            or not isinstance(req.result_text, str)
            or not req.result_text.strip()
        ):
            raise HTTPException(status_code=404, detail="No saved reply")
        _schedule_tts(req, now)
        return {"status": "accepted"}


@app.get("/api/tts/{unique_id}")
async def get_tts(unique_id: str):
    with _LOCK:
        req = _REQUESTS.get(unique_id)
        if req is None:
            raise HTTPException(
                status_code=404,
                detail="No TTS for this query",
                headers={"X-Dorf-TTS-State": "pending"},
            )
        _refresh(req)
        if req.tts_status == "tts_ready" and req.tts_bytes:
            return Response(
                content=req.tts_bytes,
                media_type="audio/wav",
                headers={
                    "Content-Disposition": f'inline; filename="pet_{unique_id}.wav"',
                    "X-Dorf-TTS-State": "ready",
                },
            )
        state = "failed" if req.tts_status == "tts_failed" else "pending"
        raise HTTPException(
            status_code=404,
            detail="No TTS for this query",
            headers={"X-Dorf-TTS-State": state},
        )


def _sse_payload(event: dict[str, Any]) -> str:
    event_id = event.get("id")
    lines = []
    if isinstance(event_id, int) and event_id > 0:
        lines.append(f"id: {event_id}")
    event_type = event.get("type") or "error"
    lines.append(f"event: {event_type}")
    lines.append("data: " + json.dumps(event, separators=(",", ":")))
    return "\n".join(lines) + "\n\n"


async def _event_stream(request_id: str, request: Request, cursor: int):
    last_id = max(0, cursor)
    started = time.monotonic()
    last_output = started
    while True:
        if await request.is_disconnected():
            return
        with _LOCK:
            req = _REQUESTS.get(request_id)
            if req is None:
                state = None
                events = []
                req_snapshot = None
            else:
                _refresh(req)
                events = [event for event in req.events if event["id"] > last_id]
                state = _state_payload(req)
                req_snapshot = {
                    "stage": req.stage,
                    "tts_status": req.tts_status,
                }
        if state is None or req_snapshot is None:
            yield _sse_payload({
                "type": "error",
                "request_id": request_id,
                "code": "request_expired",
                "message": "Request expired or unknown",
            })
            return
        for event in events:
            yield _sse_payload(event)
            last_id = event["id"]
            last_output = time.monotonic()
        stage = req_snapshot["stage"]
        tts_status = req_snapshot["tts_status"]
        if stage in _TERMINAL_STAGES:
            if not (stage == "ready" and tts_status in ("tts_queued", "tts_generating")):
                return
        elapsed = time.monotonic() - started
        if elapsed >= STREAM_MAX_WAIT_S:
            yield _sse_payload({
                "type": "error",
                "request_id": request_id,
                "code": "stream_timeout",
                "message": "Timed out waiting for request events",
            })
            return
        now = time.monotonic()
        if now - last_output >= max(0.001, float(STREAM_HEARTBEAT_S)):
            yield ": heartbeat\n\n"
            last_output = now
        await asyncio.sleep(max(0.001, float(STREAM_POLL_S)))


@app.get("/api/requests/{request_id}/events")
@app.get("/api/v1/requests/{request_id}/events", include_in_schema=False)
async def request_events(
    request: Request,
    request_id: str,
    since: int = Query(default=0, ge=0),
):
    _validate_request_id(request_id)
    header_cursor = request.headers.get("last-event-id")
    cursor = max(0, int(since))
    if header_cursor is not None and header_cursor.strip():
        try:
            parsed = int(header_cursor.strip())
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="Invalid Last-Event-ID") from exc
        if parsed < 0:
            raise HTTPException(status_code=422, detail="Invalid Last-Event-ID")
        cursor = max(cursor, parsed)
    with _LOCK:
        if request_id not in _REQUESTS:
            raise HTTPException(status_code=404, detail="Request expired or unknown")
    return StreamingResponse(
        _event_stream(request_id, request, cursor),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
