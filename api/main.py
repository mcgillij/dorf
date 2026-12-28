import asyncio
import hmac
import json
import logging
import math
import os
import re
import time
import uuid
import wave
from datetime import datetime, timezone
from hashlib import sha256
from http import HTTPStatus
from pathlib import Path
from stat import S_ISREG
from typing import Annotated
from urllib.parse import urljoin
from urllib.request import urlopen

import redis
from redis.backoff import NoBackoff
from redis.retry import Retry
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Path as PathParam, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.utils import get_openapi
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StrictStr, ValidationError, field_validator
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import ClientDisconnect

from contract import (
    CONTRACT,
    DEFAULT_LANGUAGE,
    normalize_language,
)
from log_config import request_id_context, setup_logging
import media as media_utils

# Load the api/.env that lives next to this file so the service is not
# CWD-sensitive (running `uvicorn main:app` from the repo root previously
# loaded the root .env and missed REDIS_* entirely).
load_dotenv(Path(__file__).resolve().parent / ".env")
setup_logging()
logger = logging.getLogger("dorf.api")

REDIS_HOST = os.getenv("REDIS_HOST", "localhost")
REDIS_PORT = int(os.getenv("REDIS_PORT", "6379"))
REDIS_PASSWORD = os.getenv("REDIS_PASSWORD") or None
REDIS_DB = int(os.getenv("REDIS_DB", "0"))

# Optional shared secret: the Godot client sends it as the X-Dorf-Token
# header. Mobile clients use the identity supplied by Tailscale Serve.
DORF_API_TOKEN = os.getenv("DORF_API_TOKEN") or None
_INITIAL_ADMIN_TOKEN_ENV = os.getenv("DORF_ADMIN_TOKEN")
DORF_ADMIN_TOKEN = _INITIAL_ADMIN_TOKEN_ENV or None
DORF_TAILSCALE_LOGIN = os.getenv("DORF_TAILSCALE_LOGIN", "").strip()
_CLIENT_LABEL_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
_CALLER_LABELS = ("desktop", "tailscale", "legacy")


def _env_positive_int(name: str, default: int, *, minimum: int = 1) -> int:
    """Read an integer environment override, falling back to the contract."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        logger.warning("config.invalid_int name=%s", name)
        return default
    if value < minimum:
        logger.warning("config.out_of_range name=%s minimum=%s", name, minimum)
        return minimum
    return value


def _parse_client_tokens(raw: str | None) -> dict[str, str]:
    """Parse DORF_CLIENT_TOKENS without ever logging token values.

    Accepts a JSON object mapping label to token, a JSON array of
    ``"label:token"`` strings or ``{"label", "token"}`` objects, or a comma
    separated ``label:token`` / ``label=token`` list.
    """
    if not raw or not raw.strip():
        return {}
    text = raw.strip()
    entries: list[tuple[object, object]] = []
    parsed = None
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        entries = list(parsed.items())
    elif isinstance(parsed, list):
        for item in parsed:
            if isinstance(item, dict):
                entries.append((item.get("label"), item.get("token")))
            elif isinstance(item, str) and ":" in item:
                entries.append(tuple(item.split(":", 1)))
    else:
        for item in re.split(r"[,\n]", text):
            item = item.strip()
            if not item:
                continue
            separator = ":" if ":" in item else ("=" if "=" in item else "")
            if not separator:
                logger.warning("config.invalid_client_token_entry")
                continue
            entries.append(tuple(item.split(separator, 1)))
    tokens: dict[str, str] = {}
    for raw_label, raw_token in entries:
        label = raw_label.strip() if isinstance(raw_label, str) else ""
        token = raw_token.strip() if isinstance(raw_token, str) else ""
        if not _CLIENT_LABEL_RE.fullmatch(label) or not token:
            logger.warning("config.invalid_client_token_entry")
            continue
        tokens[label] = token
    return tokens


_INITIAL_CLIENT_TOKENS_ENV = os.getenv("DORF_CLIENT_TOKENS")
CLIENT_TOKENS = _parse_client_tokens(_INITIAL_CLIENT_TOKENS_ENV)

_QUEUES = CONTRACT["queues"]
_KEY_PREFIXES = CONTRACT["key_prefixes"]
_KEYS = CONTRACT["keys"]
_PATTERNS = CONTRACT["patterns"]
_LIMITS = CONTRACT["limits"]
_QUEUE_LIMITS = CONTRACT["queue_limits"]
_HEALTH_CONFIG = CONTRACT["health"]
_TTS_CONFIG = CONTRACT.get("tts") or {}
_LANGUAGE_CONFIG = CONTRACT.get("languages") or {}
_LANGUAGES_DEFAULT = _LANGUAGE_CONFIG.get("default", DEFAULT_LANGUAGE)
_LANGUAGE_CATALOG = [
    {"code": str(entry["code"]), "label": str(entry["label"])}
    for entry in (_LANGUAGE_CONFIG.get("catalog") or [])
]
_MEDIA_CONFIG = CONTRACT.get("media") or {}
_MEDIA_MIME_TYPES = tuple(
    str(item) for item in (_MEDIA_CONFIG.get("mime_types") or ())
)
_MEDIA_ENDPOINTS = dict(_MEDIA_CONFIG.get("endpoints") or {})
_MEDIA_VISION = bool(_MEDIA_CONFIG.get("vision", False))

RESPONSE_QUEUE = _QUEUES["response"]
ANDROID_RESPONSE_QUEUE = _QUEUES["android_response"]
DESKTOP_RESPONSE_QUEUE = _QUEUES["desktop_response"]
PET_CHECK_QUEUE = _QUEUES["pet_check"]
PET_TTS_QUEUE = _QUEUES["pet_tts"]
_QUEUE_SOURCES = CONTRACT["queue_sources"]
# These requests do not need a model and should never wait behind generation.
PET_CHECKS = {check["id"] for check in CONTRACT["pet_checks"]}
RESPONSE_KEY_PREFIX = _KEY_PREFIXES["response"]
PET_RESPONSE_KEY_PREFIX = _KEY_PREFIXES["pet_response"]
PET_RESULT_KEY_PREFIX = _KEY_PREFIXES["pet_result"]
PET_STAGE_KEY_PREFIX = _KEY_PREFIXES["pet_stage"]
PET_TTS_KEY_PREFIX = _KEY_PREFIXES["pet_tts"]
PET_SUBMISSION_KEY_PREFIX = _KEY_PREFIXES["pet_submission"]
PET_TTS_REQUESTED_KEY_PREFIX = _KEY_PREFIXES["pet_tts_requested"]
PET_TTS_ERROR_KEY_PREFIX = _KEY_PREFIXES["pet_tts_error"]
REQUEST_STAGE_KEY_PREFIX = _KEY_PREFIXES["request_stage"]
REQUEST_CANCEL_KEY_PREFIX = _KEY_PREFIXES["request_cancel"]
REQUEST_HISTORY_KEY_PREFIX = _KEY_PREFIXES["request_history"]
REQUEST_HISTORY_INDEX_KEY = f"{_KEY_PREFIXES['request_history_index']}:recent"
REQUEST_CALLER_KEY_PREFIX = _KEY_PREFIXES["request_caller"]
REQUEST_EVENT_KEY_PREFIX = _KEY_PREFIXES["request_event"]
REQUEST_EVENT_SEQ_KEY_PREFIX = _KEY_PREFIXES["request_event_seq"]
CLIENT_RATE_KEY_PREFIX = _KEY_PREFIXES["client_rate"]
WORKER_READY_KEY_PREFIX = _KEY_PREFIXES["worker_ready"]
ATTACHMENT_KEY_PREFIX = _KEY_PREFIXES["attachment"]
MEDIA_KEY_PREFIX = _KEY_PREFIXES["media"]
_SUBMISSION_TTL_S = _LIMITS["submission_ttl_s"]
_QUEUE_LIMIT = _LIMITS["queue_limit"]
_RESPONSE_WORK_QUEUES = (
    RESPONSE_QUEUE,
    ANDROID_RESPONSE_QUEUE,
    DESKTOP_RESPONSE_QUEUE,
    PET_CHECK_QUEUE,
)
_REQUEST_SCAN_QUEUES = (*_RESPONSE_WORK_QUEUES, PET_TTS_QUEUE)


def _queue_limit(queue: str) -> int:
    """Return the effective admission bound for one queue."""
    return _QUEUE_LIMITS.get(queue, _QUEUE_LIMIT)


_MAX_PROMPT_CHARS = _LIMITS["prompt_max_chars"]
_MAX_QUERY_BODY_BYTES = _LIMITS["query_body_max_bytes"]
_MEDIA_MAX_BYTES = _env_positive_int("MEDIA_MAX_BYTES", _LIMITS["media_max_bytes"])
_MEDIA_MAX_DIMENSION = _env_positive_int(
    "MEDIA_MAX_DIMENSION", _LIMITS["media_max_dimension"]
)
_MEDIA_MAX_REQUEST_ATTACHMENTS = _env_positive_int(
    "MEDIA_MAX_REQUEST_ATTACHMENTS", _LIMITS["media_max_request_attachments"]
)
_MEDIA_ATTACHMENT_TTL_S = _env_positive_int(
    "MEDIA_ATTACHMENT_TTL_S", _LIMITS["media_attachment_ttl_s"]
)
_MEDIA_ATTACHMENT_MAX_PER_CALLER = _env_positive_int(
    "MEDIA_ATTACHMENT_MAX_PER_CALLER",
    _LIMITS["media_attachment_max_per_caller"],
)
_MEDIA_OUTPUT_TTL_S = _env_positive_int(
    "MEDIA_OUTPUT_TTL_S", _LIMITS["media_output_ttl_s"]
)
_MEDIA_SWEEP_GRACE_S = 60
_MEDIA_SWEEP_LIMIT = 200
_PET_TTS_TTL_S = _env_positive_int("PET_TTS_TTL_S", _LIMITS["pet_tts_ttl_s"])
_PET_TTS_RETRY_COOLDOWN_S = _LIMITS["pet_tts_retry_cooldown_s"]
_RESPONSE_JOB_DEADLINE_S = _LIMITS["response_job_deadline_s"]
_RESPONSE_TTL_S = _env_positive_int("RESPONSE_TTL_S", _LIMITS["response_ttl_s"])
_REQUEST_STAGE_TTL_S = _env_positive_int(
    "REQUEST_STAGE_TTL_S", _LIMITS["request_stage_ttl_s"]
)
_REQUEST_CANCEL_TTL_S = _env_positive_int(
    "REQUEST_CANCEL_TTL_S", _LIMITS["request_cancel_ttl_s"]
)
_REQUEST_HISTORY_TTL_S = _env_positive_int(
    "REQUEST_HISTORY_TTL_S", _LIMITS["request_history_ttl_s"]
)
_REQUEST_HISTORY_MAX = _env_positive_int(
    "REQUEST_HISTORY_MAX", _LIMITS["request_history_max"]
)
_REQUEST_HISTORY_LIST_LIMIT_MAX = _LIMITS["request_history_list_limit_max"]
_STREAMING_CONFIG = (CONTRACT.get("api") or {}).get("streaming") or {}
_REQUEST_EVENT_MAX = _env_positive_int(
    "REQUEST_EVENT_MAX", _LIMITS["request_event_max"]
)
_REQUEST_EVENT_TTL_S = _env_positive_int(
    "REQUEST_EVENT_TTL_S", _LIMITS["request_event_ttl_s"]
)
_STREAM_HEARTBEAT_S = float(
    os.getenv("STREAM_HEARTBEAT_S", str(_LIMITS["stream_heartbeat_s"]))
)
_STREAM_MAX_WAIT_S = float(
    os.getenv("STREAM_MAX_WAIT_S", str(_LIMITS["stream_max_wait_s"]))
)
_STREAM_POLL_S = float(os.getenv("STREAM_POLL_S", "0.25"))
_STREAM_EVENTS = tuple(
    _STREAMING_CONFIG.get("events")
    or ["stage", "text_delta", "text_final", "tts_ready", "error"]
)
_CLIENT_RATE_LIMIT_PER_MINUTE = _env_positive_int(
    "CLIENT_RATE_LIMIT_PER_MINUTE",
    _LIMITS["client_rate_limit_per_minute"],
    minimum=0,
)
_CLIENT_RATE_WINDOW_S = _env_positive_int(
    "CLIENT_RATE_WINDOW_S", _LIMITS["client_rate_window_s"]
)
_CLIENT_QUEUE_LIMIT = _env_positive_int(
    "CLIENT_QUEUE_LIMIT", _LIMITS["client_queue_limit"], minimum=0
)
_ADMISSION_RETRY_AFTER_MIN_S = _env_positive_int(
    "ADMISSION_RETRY_AFTER_MIN_S", _LIMITS["admission_retry_after_min_s"]
)
_ADMISSION_RETRY_AFTER_MAX_S = max(
    _ADMISSION_RETRY_AFTER_MIN_S,
    _env_positive_int(
        "ADMISSION_RETRY_AFTER_MAX_S", _LIMITS["admission_retry_after_max_s"]
    ),
)
_WORKER_READY_TTL_S = _LIMITS["worker_ready_ttl_s"]
_ADMIN_DEADLETTER_SAMPLE_DEFAULT = _LIMITS["admin_deadletter_sample_default"]
_ADMIN_DEADLETTER_SAMPLE_MAX = _LIMITS["admin_deadletter_sample_max"]
_ADMIN_DEADLETTER_ACTION_DEFAULT = _LIMITS["admin_deadletter_action_default"]
_ADMIN_DEADLETTER_ACTION_MAX = _LIMITS["admin_deadletter_action_max"]
_API_CONFIG = CONTRACT.get("api") or {}
_DEAD_LETTER_QUEUES = tuple(_HEALTH_CONFIG["dead_letter_queues"])
_RESPONSE_DEST_QUEUES = frozenset({
    _QUEUES["derf_response"],
    _QUEUES["android_response"],
    _QUEUES["desktop_response"],
    _QUEUES["nic_response"],
    _QUEUES["pet_check"],
    _QUEUES["voice_response"],
    _QUEUES["voice_nic_response"],
})
_SPEECH_DEST_QUEUES = frozenset({
    _QUEUES["audio"],
    _QUEUES["nic_audio"],
    _QUEUES["playback"],
    _QUEUES["nic_playback"],
    _QUEUES["voice_control_derf"],
    _QUEUES["voice_control_nic"],
})
_QUEUE_SCAN_LIMIT = 128
_IDEMPOTENCY_KEY = re.compile(_PATTERNS["idempotency_key"])
_QUEUE_IDEMPOTENT_QUERY = f"""
local previous = ARGV[1] ~= '' and redis.call('GET', KEYS[1])
if previous then
    local digest = string.sub(previous, 1, 64)
    local id = string.sub(previous, 65)
    if digest == ARGV[1] then return id end
    -- Older requests store the old digest without their client mode. Only
    -- mobile submissions atomically wrote a stage key with the same TTL.
    if digest == ARGV[5] then
        local mobile = redis.call('EXISTS', '{PET_STAGE_KEY_PREFIX}:' .. id, '{PET_RESULT_KEY_PREFIX}:' .. id) > 0
        if mobile == (KEYS[3] ~= '') then return id end
    end
    return ''
end
if redis.call('EXISTS', KEYS[4]) == 0 then return 'offline' end
if redis.call('LLEN', KEYS[2]) >= tonumber(ARGV[6]) then return 'busy' end
local caller = ARGV[7] or ''
local client_limit = tonumber(ARGV[8] or '0')
if client_limit > 0 and caller ~= '' then
    local queued = redis.call('LRANGE', KEYS[2], 0, {_QUEUE_SCAN_LIMIT - 1})
    local count = 0
    for _, item in ipairs(queued) do
        local ok, job = pcall(cjson.decode, item)
        if ok and type(job) == 'table' and job.unique_id then
            local owner = redis.call('GET', '{REQUEST_CALLER_KEY_PREFIX}:' .. tostring(job.unique_id))
            if owner == caller then
                count = count + 1
                if count >= client_limit then return 'busy_client' end
            end
        end
    end
end
local stage_ttl = ARGV[9] or ARGV[4]
if KEYS[3] ~= '' then redis.call('SET', KEYS[3], 'queued', 'EX', stage_ttl) end
redis.call('LPUSH', KEYS[2], ARGV[2])
local ok, task = pcall(cjson.decode, ARGV[2])
if ok and type(task) == 'table' and task.unique_id then
    local depth = redis.call('LLEN', KEYS[2])
    local stage = {{
        request_id = tostring(task.unique_id),
        stage = 'queued',
        source = task.source,
        client = task.source,
        queue = KEYS[2],
        queued_at = task.queued_at,
        updated_at = task.queued_at,
        queue_position = depth,
        queue_depth = depth,
        cancelled = false,
    }}
    if caller ~= '' then stage.caller = caller end
    redis.call('SET', '{REQUEST_STAGE_KEY_PREFIX}:' .. tostring(task.unique_id), cjson.encode(stage), 'EX', stage_ttl)
    if caller ~= '' then
        redis.call('SET', '{REQUEST_CALLER_KEY_PREFIX}:' .. tostring(task.unique_id), caller, 'EX', stage_ttl)
    end
end
if ARGV[1] ~= '' then redis.call('SET', KEYS[1], ARGV[1] .. ARGV[3], 'EX', ARGV[4]) end
return ARGV[3]
"""
AVATAR_STATE_KEY = _KEYS["avatar_state"]
# How long fetch_response waits for the bot's LLM answer. Env-tunable so
# contract tests can shrink it.
RESPONSE_MAX_WAIT_S = float(
    os.getenv("RESPONSE_MAX_WAIT_S", str(_LIMITS["api_response_max_wait_s"]))
)

redis_client = redis.Redis(
    host=REDIS_HOST,
    port=REDIS_PORT,
    db=REDIS_DB,
    password=REDIS_PASSWORD,
    decode_responses=True,
    socket_timeout=2,
    retry=Retry(NoBackoff(), 0),
    socket_connect_timeout=2,
)

_MAX_FOLLOWUP_QUESTION_CHARS = _LIMITS["followup_question_max_chars"]
_MAX_FOLLOWUP_ANSWER_CHARS = _LIMITS["followup_answer_max_chars"]
_REQUEST_ID = re.compile(_PATTERNS["request_id"])
_ID_PATTERN = f"^{_PATTERNS['id']}$"
_MEDIA_ID_PATTERN = f"^{_PATTERNS['media_id']}$"
_MEDIA_ID_RE = re.compile(_PATTERNS["media_id"])

_PROCESS_START_MONOTONIC = time.monotonic()
_DETECTED_GIT_SHA = None


def _detect_git_sha() -> str | None:
    """Best-effort read of the checkout HEAD without spawning git."""
    repo_root = Path(__file__).resolve().parent.parent
    marker = repo_root / ".git"
    try:
        if marker.is_file():
            # Worktree/submodule pointer: "gitdir: <path>".
            line = marker.read_text(encoding="utf-8").strip()
            if not line.startswith("gitdir:"):
                return None
            git_dir = (repo_root / line.split(":", 1)[1].strip()).resolve()
        elif marker.is_dir():
            git_dir = marker
        else:
            return None
        head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
        if not head.startswith("ref:"):
            return head[:40] or None
        ref = head.split(":", 1)[1].strip()
        ref_file = git_dir / ref
        if ref_file.is_file():
            return ref_file.read_text(encoding="utf-8").strip()[:40] or None
        packed = git_dir / "packed-refs"
        if packed.is_file():
            for line in packed.read_text(encoding="utf-8").splitlines():
                if line and not line.startswith(("#", "^")):
                    sha, name = line.split(" ", 1)
                    if name.strip() == ref:
                        return sha[:40] or None
    except (OSError, ValueError):
        return None
    return None


_DETECTED_GIT_SHA = _detect_git_sha()


def _runtime_version() -> str:
    return (
        os.getenv("DORF_API_VERSION")
        or os.getenv("DORF_VERSION")
        or os.getenv("API_VERSION")
        or os.getenv("APP_VERSION")
        or app.version
    )


def _runtime_git_sha() -> str | None:
    return os.getenv("GIT_SHA") or os.getenv("DORF_GIT_SHA") or _DETECTED_GIT_SHA


class FollowUpContext(BaseModel):
    """Previous question and answer included with a follow-up."""

    model_config = ConfigDict(extra="ignore")

    question: Annotated[
        StrictStr,
        Field(
            min_length=1,
            max_length=_MAX_FOLLOWUP_QUESTION_CHARS,
            description="Previous question text.",
        ),
    ]
    answer: Annotated[
        StrictStr,
        Field(
            min_length=1,
            max_length=_MAX_FOLLOWUP_ANSWER_CHARS,
            description="Previous answer text.",
        ),
    ]

    @field_validator("question", "answer")
    @classmethod
    def _context_text_must_not_be_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Context text must not be blank")
        return value


class ProcessQueryRequest(BaseModel):
    """Request body for POST /api/process_query."""

    model_config = ConfigDict(
        extra="ignore",
        json_schema_extra={
            "examples": [
                {"query": "What is a dorf?"},
                {
                    "query": "What changed?",
                    "client": "android",
                    "language": "mr",
                    "context": {"question": "GPU load", "answer": "56 C"},
                },
            ]
        },
    )

    query: Annotated[
        StrictStr,
        Field(
            min_length=1,
            max_length=_MAX_PROMPT_CHARS,
            description="The prompt to submit. Leading and trailing whitespace is allowed but blank text is rejected.",
        ),
    ]
    client: Annotated[
        StrictStr | None,
        Field(
            default=None,
            examples=["android", "godot"],
            description="Client mode. Only the exact value 'android' uses the mobile flow; other values use the desktop flow.",
        ),
    ] = None
    context: FollowUpContext | None = Field(
        default=None,
        description="Previous question and answer for a follow-up (Android or desktop).",
    )
    language: Annotated[
        StrictStr | None,
        Field(
            default=None,
            description="Optional response language code from the shared catalog; 'auto' detects the input language.",
        ),
    ] = None
    session_id: Annotated[
        StrictStr | None,
        Field(
            default=None,
            pattern=_ID_PATTERN,
            description="Optional conversation memory scope. Letters, digits, hyphens, or underscores; 1-128 characters.",
        ),
    ] = None
    speech: bool | None = Field(
        default=None,
        description="Desktop speech preference. Set false to defer synthesis until the client requests /api/pet/requests/{id}/speech.",
    )
    attachments: Annotated[
        list[StrictStr] | None,
        Field(
            default=None,
            max_length=_MEDIA_MAX_REQUEST_ATTACHMENTS,
            description="Optional uploaded attachment IDs (up to 4) created with POST /api/attachments.",
        ),
    ] = None

    @field_validator("attachments")
    @classmethod
    def _validate_attachments(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        if len(value) > _MEDIA_MAX_REQUEST_ATTACHMENTS:
            raise ValueError(
                f"At most {_MEDIA_MAX_REQUEST_ATTACHMENTS} attachments are allowed"
            )
        seen: set[str] = set()
        for item in value:
            if not _MEDIA_ID_RE.fullmatch(item):
                raise ValueError("Invalid attachment ID")
            if item in seen:
                raise ValueError("Duplicate attachment ID")
            seen.add(item)
        return value

    @field_validator("client", mode="before")
    @classmethod
    def _non_string_client_uses_desktop(cls, value: object) -> object:
        # Preserve the legacy behavior where only the exact string "android"
        # selects mobile handling and any other client value uses the desktop path.
        if isinstance(value, str) or value is None:
            return value
        return None

    @field_validator("query")
    @classmethod
    def _query_must_not_be_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Query must not be blank")
        return value

    @field_validator("language")
    @classmethod
    def _validate_language(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            return normalize_language(value)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc


class FetchResponseRequest(BaseModel):
    """Request body for POST /api/fetch_response."""

    unique_id: Annotated[
        StrictStr,
        Field(min_length=1, description="Identifier returned by POST /api/process_query."),
    ]


class ProcessQueryResponse(BaseModel):
    """Identifier for a queued query."""

    unique_id: str


class MediaDescriptor(BaseModel):
    """Bounded metadata for one generated or attached media object."""

    id: str
    url: str
    kind: str = "image"
    mime: str = "image/png"
    bytes: int
    width: int
    height: int


class AttachmentResponse(BaseModel):
    """Metadata returned after uploading an image attachment."""

    attachment_id: str
    media_id: str
    kind: str = "image"
    mime: str
    bytes: int
    width: int
    height: int
    expires_at: int
    url: str


class AttachmentDeleteResponse(BaseModel):
    """Result of discarding an unused attachment."""

    attachment_id: str
    status: str = "deleted"
    deleted: bool = True


class FetchResponse(BaseModel):
    """A query result. Mobile results may add card, links, media, speech_on_demand, and other fields."""

    model_config = ConfigDict(extra="allow")

    response: str | None = Field(default=None, description="The generated reply text.")
    media: list[MediaDescriptor] | None = Field(
        default=None,
        description="Generated images for pet/API replies, served from /api/media/{id}.",
    )


class RequestStatusResponse(BaseModel):
    """Mobile request processing stage."""

    stage: str


class RequestStateResponse(BaseModel):
    """Unified request stage, timestamps, queue position, result, and TTS state."""

    model_config = ConfigDict(extra="allow")

    request_id: str
    stage: str
    source: str | None = None
    client: str | None = None
    caller: str | None = None
    queue: str | None = None
    queue_position: int | None = None
    queue_depth: int | None = None
    in_flight: bool = False
    queued_at: float | None = None
    started_at: float | None = None
    updated_at: float | None = None
    finished_at: float | None = None
    elapsed_seconds: float | None = None
    result_available: bool = False
    result_ready: bool = False
    result_status: str = "pending"
    tts_status: str | None = None
    tts_stage: str | None = None
    tts_updated_at: float | None = None
    tts: dict[str, object] | None = None
    cancelled: bool = False
    error: str | None = None
    effective_language: str | None = None
    language: dict[str, object] | None = None
    card: dict[str, object] | None = None


class CancelRequestResponse(BaseModel):
    """Result of server-side request cancellation."""

    request_id: str
    status: str
    stage: str = "cancelled"
    already_cancelled: bool = False
    removed: bool = False
    removed_queues: list[str] = Field(default_factory=list)
    removed_inflight: list[str] = Field(default_factory=list)


class PurgeRequestResponse(BaseModel):
    """Result of purging a request and its stored state."""

    request_id: str
    status: str = "purged"
    removed: bool = True
    removed_queues: list[str] = Field(default_factory=list)
    removed_inflight: list[str] = Field(default_factory=list)
    removed_keys: int = 0
    removed_files: int = 0


class RequestHistoryEntry(BaseModel):
    """Bounded request metadata without prompt, context, or answer text."""

    model_config = ConfigDict(extra="allow")

    request_id: str
    stage: str = "queued"
    source: str | None = None
    client: str | None = None
    caller: str | None = None
    queue: str | None = None
    cancelled: bool = False
    result_status: str = "pending"
    result_ready: bool = False
    result_available: bool = False
    tts_status: str | None = None
    queued_at: float | None = None
    started_at: float | None = None
    updated_at: float | None = None
    finished_at: float | None = None
    elapsed_seconds: float | None = None
    error: str | None = None


class RequestHistoryResponse(BaseModel):
    """Recent accepted requests, newest first."""

    requests: list[RequestHistoryEntry] = Field(default_factory=list)
    count: int = 0
    limit: int
    max_limit: int
    newest_first: bool = True


class VersionResponse(BaseModel):
    """API version and discovery metadata."""

    model_config = ConfigDict(extra="allow")

    name: str = "DORF API"
    api_version: str
    version: str
    git_sha: str | None = None
    contract_schema_version: int
    schema_version: int | None = None
    capabilities: dict[str, object] = Field(default_factory=dict)
    features: dict[str, object] = Field(default_factory=dict)
    limits: dict[str, object] = Field(default_factory=dict)
    admission: dict[str, object] = Field(default_factory=dict)
    rate_limits: dict[str, object] = Field(default_factory=dict)
    history: dict[str, object] = Field(default_factory=dict)
    media: dict[str, object] = Field(default_factory=dict)
    uptime_seconds: float
    timestamp: str


class CapabilitiesResponse(BaseModel):
    """Feature flags and limits clients use to gate optional behavior."""

    model_config = ConfigDict(extra="allow")

    api_version: str
    version: str
    contract_schema_version: int
    schema_version: int | None = None
    capabilities: dict[str, object] = Field(default_factory=dict)
    features: dict[str, object] = Field(default_factory=dict)
    limits: dict[str, object] = Field(default_factory=dict)
    admission: dict[str, object] = Field(default_factory=dict)
    rate_limits: dict[str, object] = Field(default_factory=dict)
    history: dict[str, object] = Field(default_factory=dict)
    media: dict[str, object] = Field(default_factory=dict)
    purge: dict[str, object] = Field(default_factory=dict)
    ttls: dict[str, object] = Field(default_factory=dict)
    error_codes: dict[str, int] = Field(default_factory=dict)
    clients: dict[str, object] = Field(default_factory=dict)
    request_cancel: bool = True
    unified_stages: bool = True
    streaming: bool = True
    tts_on_demand: bool = True
    request_history: bool = True
    admission_feedback: bool = True
    scoped_clients: bool = True
    language_preferences: bool = True
    translation: bool = True
    links: bool = True
    attachments: bool = True
    media_input: bool = True
    media_output: bool = True
    desktop_followup_context: bool = True
    desktop_quick_checks: bool = True
    context_clients: list[str] = Field(default_factory=lambda: ["android", "godot"])
    quick_check_clients: list[str] = Field(default_factory=lambda: ["android", "godot"])
    pet_checks: list[dict[str, object]] = Field(default_factory=list)
    languages: dict[str, object] = Field(default_factory=dict)
    max_prompt_chars: int
    queue_limit: int
    queue_limits: dict[str, int] = Field(default_factory=dict)
    models: dict[str, object] = Field(default_factory=dict)
    stages: dict[str, list[str]] = Field(default_factory=dict)
    cancel_status_codes: dict[str, int] = Field(default_factory=dict)
    purge_status_codes: dict[str, int] = Field(default_factory=dict)


class SpeechRequestResponse(BaseModel):
    """Speech scheduling acknowledgement."""

    status: str


class PetStatusResponse(BaseModel):
    """Mobile credential and worker readiness status."""

    status: str


class TtsSpeeds(BaseModel):
    """Speed-control support advertised by a TTS provider."""

    model_config = ConfigDict(extra="allow")

    supported: bool = True
    min: float | None = None
    max: float | None = None
    default: float | None = None


class TtsVoice(BaseModel):
    """Voice catalog entry for a TTS provider."""

    model_config = ConfigDict(extra="allow")

    id: str
    label: str
    language: str
    gender: str
    description: str = ""


class TtsProviderInfo(BaseModel):
    """Capabilities and voices for one TTS provider (from shared contract)."""

    model_config = ConfigDict(extra="allow")

    label: str
    description: str = ""
    languages: list[str] = Field(default_factory=list)
    speeds: TtsSpeeds = Field(default_factory=TtsSpeeds)
    speaker: bool = False
    streaming: bool = False
    formats: list[str] = Field(default_factory=lambda: ["wav"])
    voices: list[TtsVoice] = Field(default_factory=list)


class TtsVoicesResponse(BaseModel):
    """TTS providers and their available voice metadata."""

    default_provider: str
    providers: dict[str, TtsProviderInfo]


class ComponentHealth(BaseModel):
    """Common availability fields shared by every health component."""

    model_config = ConfigDict(extra="allow")

    status: str
    ok: bool | None = None
    detail: str | None = None


class RedisComponent(ComponentHealth):
    latency_ms: float | None = None


class WorkerState(BaseModel):
    ready: bool
    ttl_seconds: int | None = None
    age_seconds: float | None = None


class WorkersComponent(ComponentHealth):
    queues: dict[str, WorkerState] = Field(default_factory=dict)


class QueueState(BaseModel):
    depth: int
    limit: int | None = None


class QueuesComponent(ComponentHealth):
    items: dict[str, QueueState] = Field(default_factory=dict)


class DeadLettersComponent(ComponentHealth):
    counts: dict[str, int] = Field(default_factory=dict)
    total: int = 0


class TtsProviderState(BaseModel):
    ready: bool | None = None
    status: str
    error: str | None = None
    ttl_seconds: int | None = None


class TtsComponent(ComponentHealth):
    providers: dict[str, TtsProviderState] = Field(default_factory=dict)


class WhisperComponent(ComponentHealth):
    url: str | None = None
    latency_ms: float | None = None


class DiscordBotState(BaseModel):
    present: bool
    ttl_seconds: int | None = None
    age_seconds: float | None = None


class DiscordComponent(ComponentHealth):
    bots: dict[str, DiscordBotState] = Field(default_factory=dict)


class ModelComponent(ComponentHealth):
    url: str | None = None
    latency_ms: float | None = None


class HealthComponents(BaseModel):
    model_config = ConfigDict(extra="allow")

    redis: RedisComponent
    workers: WorkersComponent
    queues: QueuesComponent
    dead_letters: DeadLettersComponent
    tts: TtsComponent
    whisper_http: WhisperComponent
    discord: DiscordComponent
    model: ModelComponent


class HealthResponse(BaseModel):
    """API, dependency, worker, and queue health."""

    status: str
    redis: bool
    version: str
    git_sha: str | None = None
    uptime_seconds: float
    timestamp: str
    components: HealthComponents


class AvatarStateResponse(BaseModel):
    """Current Godot avatar state."""

    state: str


class ErrorResponse(BaseModel):
    """Uniform error payload returned by the API."""

    detail: str
    code: str | None = None
    request_id: str | None = None


class AdminQueueItem(BaseModel):
    """Queue depth, configured limit, and in-flight count for one queue."""

    model_config = ConfigDict(extra="allow")

    depth: int
    limit: int | None = None
    inflight: int = 0


class AdminQueuesResponse(BaseModel):
    """Admin queue depth/limit snapshot."""

    model_config = ConfigDict(extra="allow")

    redis_ok: bool = True
    queues: dict[str, AdminQueueItem] = Field(default_factory=dict)
    total_depth: int = 0
    timestamp: str | None = None


class AdminDeadLetterQueueSamples(BaseModel):
    """Bounded, redacted dead-letter samples for one queue."""

    model_config = ConfigDict(extra="allow")

    queue: str
    count: int
    returned: int = 0
    samples: list[dict[str, object]] = Field(default_factory=list)


class AdminDeadLettersResponse(BaseModel):
    """Bounded, redacted dead-letter samples."""

    model_config = ConfigDict(extra="allow")

    queue: str
    count: int
    returned: int = 0
    limit: int
    samples: list[dict[str, object]] = Field(default_factory=list)
    queues: dict[str, AdminDeadLetterQueueSamples] = Field(default_factory=dict)


class AdminDeadLetterActionRequest(BaseModel):
    """Optional JSON body with a bounded dead-letter action limit."""

    model_config = ConfigDict(extra="ignore")

    limit: Annotated[
        int | None,
        Field(default=None, ge=1, le=_ADMIN_DEADLETTER_ACTION_MAX),
    ] = None


class AdminDeadLetterActionResponse(BaseModel):
    """Result of a bounded dead-letter requeue or purge."""

    model_config = ConfigDict(extra="allow")

    queue: str
    status: str
    limit: int
    requeued: int | None = None
    purged: int | None = None
    remaining: int | None = None
    destinations: dict[str, int] = Field(default_factory=dict)
    skipped: list[dict[str, str]] = Field(default_factory=list)


class AdminConfigResponse(BaseModel):
    """Non-secret runtime configuration, capabilities, limits and personas."""

    model_config = ConfigDict(extra="allow")

    api: dict[str, object] = Field(default_factory=dict)
    capabilities: dict[str, object] = Field(default_factory=dict)
    limits: dict[str, object] = Field(default_factory=dict)
    languages: dict[str, object] = Field(default_factory=dict)
    tts: dict[str, object] = Field(default_factory=dict)
    personas: dict[str, object] = Field(default_factory=dict)
    auth: dict[str, object] = Field(default_factory=dict)
    redis: dict[str, object] = Field(default_factory=dict)
    request_history: dict[str, object] = Field(default_factory=dict)
    rate_limits: dict[str, object] = Field(default_factory=dict)
    ttls: dict[str, object] = Field(default_factory=dict)


_ERROR_CODES = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    409: "conflict",
    413: "payload_too_large",
    415: "unsupported_media_type",
    422: "unprocessable_entity",
    429: "too_many_requests",
    499: "client_disconnected",
    503: "service_unavailable",
    504: "gateway_timeout",
}

_ERROR_DESCRIPTIONS = {
    401: "Missing or invalid credentials (code: unauthorized).",
    403: "Credentials are not allowed to access this route (code: forbidden).",
    404: "Resource not found or expired (code: not_found).",
    409: "Conflict: idempotency key reuse or a request that cannot be cancelled (code: conflict).",
    413: "Request body exceeds the 128 KiB limit (code: payload_too_large) or an attachment exceeds the media size limit (code: media_too_large).",
    415: "Unsupported attachment media type (code: unsupported_media_type).",
    422: "Request validation failed (code: unprocessable_entity), or an attachment/media request is invalid (code: invalid_media/invalid_attachment).",
    429: "Per-client admission rate limit exceeded (code: rate_limited) or speech retry cooling down (code: too_many_requests); see Retry-After and rate limit headers.",
    503: "Request worker offline (code: worker_offline), queue full (code: queue_full), Redis/queue unavailable (code: queue_unavailable), or service unavailable.",
    504: "Timed out waiting for a response (code: gateway_timeout).",
}

_ADMISSION_ERROR_CODES = {
    "queue_full": 503,
    "worker_offline": 503,
    "queue_unavailable": 503,
    "rate_limited": 429,
}

_ADMISSION_RESPONSE_HEADERS = {
    "Retry-After": {
        "description": "Seconds to wait before retrying; adaptive for queue admission.",
        "schema": {"type": "string"},
    },
    "X-Queue-Depth": {
        "description": "Observed queue depth for the failed admission check.",
        "schema": {"type": "string"},
    },
    "X-Queue-Limit": {
        "description": "Effective queue limit for the failed admission check.",
        "schema": {"type": "string"},
    },
    "X-RateLimit-Limit": {
        "description": "Per-client request limit in the current window.",
        "schema": {"type": "string"},
    },
    "X-RateLimit-Remaining": {
        "description": "Remaining per-client requests in the current window.",
        "schema": {"type": "string"},
    },
    "X-RateLimit-Reset": {
        "description": "Seconds until the per-client rate limit window resets.",
        "schema": {"type": "string"},
    },
}


class APIError(HTTPException):
    """HTTP error with an explicit machine-readable ``code``."""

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
    if status_code in _ERROR_CODES:
        return _ERROR_CODES[status_code]
    try:
        return HTTPStatus(status_code).name.lower()
    except ValueError:
        return f"http_{status_code}"


def _error_document(request: Request, status_code: int, detail: str, code: str | None = None) -> dict:
    return {
        "detail": detail,
        "code": code or _error_code(status_code),
        "request_id": getattr(request.state, "request_id", None),
    }


def error_responses(*status_codes: int) -> dict:
    """OpenAPI response entries for uniform errors."""
    responses = {}
    for code in status_codes:
        entry = {
            "model": ErrorResponse,
            "description": _ERROR_DESCRIPTIONS.get(code, "Error response."),
        }
        if code in (429, 503):
            entry["headers"] = dict(_ADMISSION_RESPONSE_HEADERS)
        responses[code] = entry
    return responses


app = FastAPI(
    title="DORF API",
    version=CONTRACT["api"]["version"],
    description=(
        "FastAPI shim between the Godot desktop pet, the Android app, and the Discord bot's "
        "Redis queues. Errors keep the FastAPI `detail` field and add a stable `code` and the "
        "request's `X-Request-ID` value."
    ),
    openapi_tags=[
        {"name": "queries", "description": "Submit prompts and fetch replies."},
        {"name": "requests", "description": "Unified request stage, queue position, history, cancellation, and purge."},
        {"name": "mobile", "description": "Mobile request status and speech scheduling."},
        {"name": "tts", "description": "Synthesized speech download, providers, and voices."},
        {"name": "media", "description": "Image attachment upload and stored media serving."},
        {"name": "avatar", "description": "Godot avatar state."},
        {"name": "system", "description": "API version and capability discovery."},
        {"name": "health", "description": "Service, worker, queue, and dependency health."},
        {"name": "metrics", "description": "Optional Prometheus text-exposition metrics."},
        {"name": "admin", "description": "Token-gated operational admin endpoints."},
    ],
)


@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    supplied = request.headers.get("x-request-id")
    request_id = supplied if supplied and _REQUEST_ID.fullmatch(supplied) else uuid.uuid4().hex
    request.state.request_id = request_id
    started = time.perf_counter()
    path = request.url.path
    level = (
        logging.DEBUG
        if path in ("/api/health", "/api/status", "/metrics")
        else logging.INFO
    )
    with request_id_context(request_id):
        try:
            response = await call_next(request)
        except Exception:
            logger.exception(
                "http.request_failed method=%s path=%s elapsed_ms=%.1f",
                request.method, path, (time.perf_counter() - started) * 1000,
                extra={"request_id": request_id},
            )
            raise
        response.headers["X-Request-ID"] = request_id
        logger.log(
            level,
            "http.request method=%s path=%s status=%s elapsed_ms=%.1f",
            request.method,
            path,
            response.status_code,
            (time.perf_counter() - started) * 1000,
            extra={"request_id": request_id},
        )
        return response


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
    response = JSONResponse(
        status_code=exc.status_code,
        content=_error_document(
            request, exc.status_code, detail, getattr(exc, "code", None)
        ),
        headers=exc.headers,
    )
    request_id = getattr(request.state, "request_id", None)
    if request_id:
        response.headers["X-Request-ID"] = request_id
    return response


@app.exception_handler(RequestValidationError)
async def request_validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    errors = exc.errors()
    if errors:
        first = errors[0]
        location = ".".join(str(part) for part in first.get("loc", ()) if part != "body")
        message = first.get("msg", "Invalid request")
        detail = f"Invalid '{location}': {message}" if location else message
    else:
        detail = "Invalid request"
    response = JSONResponse(
        status_code=422,
        content=_error_document(request, 422, detail),
    )
    request_id = getattr(request.state, "request_id", None)
    if request_id:
        response.headers["X-Request-ID"] = request_id
    return response


def _effective_api_token() -> str | None:
    return DORF_API_TOKEN


def _effective_client_tokens() -> dict[str, str]:
    raw = os.getenv("DORF_CLIENT_TOKENS")
    if raw != _INITIAL_CLIENT_TOKENS_ENV:
        return _parse_client_tokens(raw)
    return CLIENT_TOKENS


def _effective_tailscale_login() -> str:
    return DORF_TAILSCALE_LOGIN


def _token_matches(supplied: str, expected: str) -> bool:
    if not supplied or not expected:
        return False
    return hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))


def _caller_for_token(token: str) -> str | None:
    if not token:
        return None
    api_token = _effective_api_token()
    if api_token and _token_matches(token, api_token):
        return "desktop"
    for label, expected in _effective_client_tokens().items():
        if _token_matches(token, expected):
            return label
    return None


def _authentication_configured() -> bool:
    return bool(
        _effective_api_token()
        or _effective_tailscale_login()
        or _effective_client_tokens()
    )


async def require_pet_access(request: Request) -> bool:
    """Return False only for the legacy unauthenticated local mode.

    The matched caller label is stored on ``request.state.caller_label`` for
    per-client quotas, stage metadata, and request history. Token values are
    never logged or returned.
    """
    token = request.headers.get("x-dorf-token") or ""
    label = _caller_for_token(token)
    if label is not None:
        request.state.caller_label = label
        request.state.authenticated = True
        return True
    tailscale_login = _effective_tailscale_login()
    if tailscale_login:
        # The local Serve proxy supplies this identity. ASGI's server address
        # comes from the accepted socket, independent of forwarded headers.
        listener = request.scope.get("server")
        logins = request.headers.getlist("tailscale-user-login")
        if listener and listener[0] in ("127.0.0.1", "::1") and logins:
            if logins == [tailscale_login]:
                request.state.caller_label = "tailscale"
                request.state.authenticated = True
                return True
            raise HTTPException(status_code=403, detail="Tailscale account not allowed")
        raise HTTPException(status_code=401, detail="Tailscale login or pet API token required")
    if _effective_api_token() or _effective_client_tokens():
        raise HTTPException(status_code=401, detail="Invalid or missing token")
    request.state.caller_label = "legacy"
    request.state.authenticated = False
    return False


def _effective_admin_token() -> str | None:
    raw = os.getenv("DORF_ADMIN_TOKEN")
    if raw != _INITIAL_ADMIN_TOKEN_ENV:
        return raw.strip() or None if raw is not None else None
    return DORF_ADMIN_TOKEN


def _admin_token_from_request(request: Request) -> str:
    authorization = request.headers.get("authorization") or ""
    if authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
        if token:
            return token
    for header in ("x-admin-token", "x-dorf-token"):
        value = (request.headers.get(header) or "").strip()
        if value:
            return value
    return ""


def _safe_audit_value(value: object, limit: int = 120) -> str:
    text = " ".join(str(value if value is not None else "").split())
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text.replace("`", "'")


def _audit_admin(
    action: str,
    target: object,
    outcome: str,
    *,
    actor: str = "admin",
    code: str | None = None,
) -> None:
    """Structured admin audit line; never accepts or logs payload content."""
    if code:
        logger.info(
            "admin.audit actor=%s action=%s target=%s outcome=%s code=%s",
            _safe_audit_value(actor, 64),
            _safe_audit_value(action, 64),
            _safe_audit_value(target, 160),
            _safe_audit_value(outcome, 64),
            _safe_audit_value(code, 64),
        )
        return
    logger.info(
        "admin.audit actor=%s action=%s target=%s outcome=%s",
        _safe_audit_value(actor, 64),
        _safe_audit_value(action, 64),
        _safe_audit_value(target, 160),
        _safe_audit_value(outcome, 64),
    )


async def require_admin_access(request: Request) -> str:
    """Require the dedicated DORF_ADMIN_TOKEN (separate from pet tokens)."""
    expected = _effective_admin_token()
    path = request.url.path
    if not expected:
        _audit_admin("auth", path, "denied_disabled", code="admin_disabled")
        raise APIError(
            503,
            "Admin API is disabled",
            code="admin_disabled",
        )
    supplied = _admin_token_from_request(request)
    if supplied and _token_matches(supplied, expected):
        request.state.caller_label = "admin"
        request.state.authenticated = True
        _audit_admin("auth", path, "authorized")
        return "admin"
    if supplied and _caller_for_token(supplied) is not None:
        _audit_admin("auth", path, "denied_forbidden", code="forbidden")
        raise APIError(403, "Admin token required", code="forbidden")
    _audit_admin(
        "auth",
        path,
        "denied_unauthorized" if supplied else "denied_missing",
        code="unauthorized",
    )
    raise APIError(
        401,
        "Invalid admin token" if supplied else "Admin token required",
        code="unauthorized",
    )


@app.get(
    "/api/avatar_state",
    tags=["avatar"],
    summary="Get the current avatar state",
    response_model=AvatarStateResponse,
    responses=error_responses(503),
)
async def avatar_state() -> AvatarStateResponse:
    """Current avatar state for the Godot pet (written by the bot to Redis).

    A missing key is idle. A failed read lets the pet keep its current state.
    """
    try:
        state = await asyncio.to_thread(redis_client.get, AVATAR_STATE_KEY)
    except redis.exceptions.RedisError as exc:
        raise HTTPException(status_code=503, detail="Avatar state unavailable") from exc
    return {"state": state if state else "idle"}


_HEALTH_HTTP_TIMEOUT_S = 0.75
_HEALTH_REDIS_TIMEOUT_S = 1.5


def _unavailable_redis_components(detail: str) -> dict:
    return {
        "redis": {
            "status": "unavailable",
            "ok": False,
            "latency_ms": None,
            "detail": detail,
        },
        "workers": {
            "status": "unavailable",
            "ok": False,
            "detail": detail,
            "queues": {},
        },
        "queues": {
            "status": "unavailable",
            "ok": False,
            "detail": detail,
            "items": {},
        },
        "dead_letters": {
            "status": "unavailable",
            "ok": False,
            "detail": detail,
            "counts": {},
            "total": 0,
        },
        "tts": {
            "status": "unavailable",
            "ok": False,
            "detail": detail,
            "providers": {},
        },
        "discord": {
            "status": "unavailable",
            "ok": False,
            "detail": detail,
            "bots": {},
        },
    }


def _unavailable_group(name: str, detail: str) -> dict:
    if name == "workers":
        return {"status": "unavailable", "ok": False, "detail": detail, "queues": {}}
    if name == "queues":
        return {"status": "unavailable", "ok": False, "detail": detail, "items": {}}
    if name == "dead_letters":
        return {"status": "unavailable", "ok": False, "detail": detail, "counts": {}, "total": 0}
    if name == "tts":
        return {"status": "unavailable", "ok": False, "detail": detail, "providers": {}}
    if name == "discord":
        return {"status": "unavailable", "ok": False, "detail": detail, "bots": {}}
    raise ValueError(f"Unknown health group: {name}")


def _collect_worker_health() -> dict:
    states = {}
    for queue in _HEALTH_CONFIG["worker_queues"]:
        key = f"{WORKER_READY_KEY_PREFIX}:{queue}"
        ttl = redis_client.ttl(key)
        if ttl == -2:
            states[queue] = {"ready": False, "ttl_seconds": None, "age_seconds": None}
            continue
        ttl_seconds = ttl if ttl > 0 else None
        age = round(max(0.0, _WORKER_READY_TTL_S - ttl), 3) if ttl >= 0 else None
        states[queue] = {"ready": True, "ttl_seconds": ttl_seconds, "age_seconds": age}
    missing = [
        queue
        for queue in _HEALTH_CONFIG["required_workers"]
        if not states.get(queue, {}).get("ready")
    ]
    ok = not missing
    detail = f"Missing worker heartbeat: {', '.join(missing)}" if missing else None
    return {
        "status": "ok" if ok else "degraded",
        "ok": ok,
        "detail": detail,
        "queues": states,
    }


def _collect_queue_health() -> dict:
    items = {}
    for queue in _HEALTH_CONFIG["queues"]:
        items[queue] = {
            "depth": int(redis_client.llen(queue)),
            "limit": _QUEUE_LIMITS.get(queue),
        }
    full = [
        queue
        for queue, state in items.items()
        if state["limit"] is not None and state["depth"] >= state["limit"]
    ]
    ok = not full
    detail = f"Queue full: {', '.join(full)}" if full else None
    return {
        "status": "ok" if ok else "degraded",
        "ok": ok,
        "detail": detail,
        "items": items,
    }


def _collect_dead_letter_health() -> dict:
    counts = {
        queue: int(redis_client.llen(queue))
        for queue in _HEALTH_CONFIG["dead_letter_queues"]
    }
    total = sum(counts.values())
    ok = total == 0
    detail = f"{total} dead-letter item(s)" if total else None
    return {
        "status": "ok" if ok else "degraded",
        "ok": ok,
        "detail": detail,
        "counts": counts,
        "total": total,
    }


def _scan_prefixed_suffixes(prefix: str) -> list[str]:
    """Discover optional readiness keys such as tts_ready:<provider>."""
    marker = f"{prefix}:"
    suffixes = []
    try:
        for key in redis_client.scan_iter(match=f"{marker}*", count=100):
            if isinstance(key, bytes):
                key = key.decode("utf-8", "replace")
            if isinstance(key, str) and key.startswith(marker):
                suffix = key[len(marker):]
                if suffix:
                    suffixes.append(suffix)
    except Exception:
        return []
    return suffixes


def _decode_marker(value: object) -> dict:
    if not isinstance(value, str):
        return {}
    try:
        decoded = json.loads(value)
    except ValueError:
        return {}
    return decoded if isinstance(decoded, dict) else {}


def _marker_time(marker: dict, field: str) -> float | None:
    value = marker.get(field)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def _collect_tts_health() -> dict:
    providers = set(_HEALTH_CONFIG["tts_providers"])
    configured = (os.getenv("TTS_PROVIDER") or "").strip()
    if configured:
        providers.add(configured)
    for prefix_name in ("tts_ready", "tts_error"):
        providers.update(_scan_prefixed_suffixes(_KEY_PREFIXES[prefix_name]))
    states = {}
    for provider in sorted(providers):
        ready_key = f"{_KEY_PREFIXES['tts_ready']}:{provider}"
        error_key = f"{_KEY_PREFIXES['tts_error']}:{provider}"
        ready_value = redis_client.get(ready_key)
        error_value = redis_client.get(error_key)
        ready_marker = _decode_marker(ready_value)
        error_marker = _decode_marker(error_value)
        ready_time = _marker_time(ready_marker, "warmed_at")
        error_time = _marker_time(error_marker, "time")
        # A ready heartbeat is short-lived; prefer it over an older error
        # marker left over until its longer TTL expires.
        prefer_error = error_value is not None and (
            ready_value is None
            or error_time is None
            or ready_time is None
            or error_time >= ready_time
        )
        if prefer_error:
            ttl = redis_client.ttl(error_key)
            error_text = (
                error_marker.get("message")
                or error_marker.get("error_type")
                or str(error_value)
            )
            states[provider] = {
                "ready": False,
                "status": "error",
                "error": str(error_text),
                "ttl_seconds": ttl if ttl > 0 else None,
            }
        elif ready_value is not None:
            ttl = redis_client.ttl(ready_key)
            states[provider] = {
                "ready": True,
                "status": "ok",
                "error": None,
                "ttl_seconds": ttl if ttl > 0 else None,
            }
        else:
            states[provider] = {
                "ready": None,
                "status": "unknown",
                "error": None,
                "ttl_seconds": None,
            }
    failed = [name for name, state in states.items() if state["status"] == "error"]
    ready = [name for name, state in states.items() if state["status"] == "ok"]
    if failed:
        return {
            "status": "degraded",
            "ok": False,
            "detail": f"TTS provider error: {', '.join(failed)}",
            "providers": states,
        }
    if ready:
        return {
            "status": "ok",
            "ok": True,
            "detail": None,
            "providers": states,
        }
    return {
        "status": "unknown",
        "ok": None,
        "detail": "No TTS readiness keys reported",
        "providers": states,
    }


def _collect_discord_health() -> dict:
    bots = {}
    names = set(_HEALTH_CONFIG["discord_bots"])
    names.update(_scan_prefixed_suffixes(_KEY_PREFIXES["discord_heartbeat"]))
    for bot in sorted(names):
        key = f"{_KEY_PREFIXES['discord_heartbeat']}:{bot}"
        value = redis_client.get(key)
        present = value is not None
        ttl = redis_client.ttl(key) if present else -2
        age = None
        if present:
            try:
                timestamp = float(value)
            except (TypeError, ValueError):
                timestamp = None
            if timestamp is not None and timestamp > 1_000_000_000:
                age = round(max(0.0, time.time() - timestamp), 3)
        bots[bot] = {
            "present": present,
            "ttl_seconds": ttl if present and ttl > 0 else None,
            "age_seconds": age,
        }
    present = [name for name, state in bots.items() if state["present"]]
    if not present:
        return {
            "status": "unknown",
            "ok": None,
            "detail": "No Discord heartbeat keys reported",
            "bots": bots,
        }
    missing = [name for name in bots if name not in present]
    detail = f"No heartbeat from: {', '.join(missing)}" if missing else None
    return {
        "status": "ok",
        "ok": True,
        "detail": detail,
        "bots": bots,
    }


def _read_redis_health() -> dict:
    started = time.perf_counter()
    try:
        redis_client.ping()
    except Exception as exc:
        return {
            "redis_ok": False,
            "components": _unavailable_redis_components(type(exc).__name__),
        }
    latency_ms = round((time.perf_counter() - started) * 1000, 3)
    components = {
        "redis": {
            "status": "ok",
            "ok": True,
            "latency_ms": latency_ms,
            "detail": None,
        }
    }
    for name, collector in (
        ("workers", _collect_worker_health),
        ("queues", _collect_queue_health),
        ("dead_letters", _collect_dead_letter_health),
        ("tts", _collect_tts_health),
        ("discord", _collect_discord_health),
    ):
        try:
            components[name] = collector()
        except Exception as exc:
            components[name] = _unavailable_group(name, type(exc).__name__)
    return {"redis_ok": True, "components": components}


async def _redis_health_snapshot() -> dict:
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(_read_redis_health),
            timeout=_HEALTH_REDIS_TIMEOUT_S,
        )
    except Exception as exc:
        return {
            "redis_ok": False,
            "components": _unavailable_redis_components(type(exc).__name__),
        }


def _probe_http(url: str, timeout: float = _HEALTH_HTTP_TIMEOUT_S) -> tuple[bool, str | None, float]:
    started = time.perf_counter()
    try:
        with urlopen(url, timeout=timeout) as response:
            status_code = getattr(response, "status", 200)
            ok = 200 <= int(status_code) < 300
            detail = None if ok else f"HTTP {status_code}"
    except Exception as exc:
        ok, detail = False, type(exc).__name__
    return ok, detail, round((time.perf_counter() - started) * 1000, 3)


async def _bounded_http_probe(url: str) -> tuple[bool, str | None, float | None]:
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(_probe_http, url),
            timeout=_HEALTH_HTTP_TIMEOUT_S + 0.75,
        )
    except Exception as exc:
        return False, type(exc).__name__, None


async def _whisper_http_health() -> dict:
    raw = (os.getenv("WHISPER_URL") or "").strip()
    if not raw:
        return {
            "status": "unconfigured",
            "ok": None,
            "url": None,
            "latency_ms": None,
            "detail": "WHISPER_URL is not set",
        }
    try:
        target = urljoin(raw, ".")
    except ValueError:
        target = raw
    ok, detail, latency_ms = await _bounded_http_probe(target)
    return {
        "status": "ok" if ok else "unavailable",
        "ok": ok,
        "url": raw,
        "latency_ms": latency_ms,
        "detail": detail,
    }


async def _model_health() -> dict:
    raw = (
        os.getenv("LMSTUDIO_URL")
        or os.getenv("LM_STUDIO_URL")
        or os.getenv("LMSTUDIO_HOST")
        or os.getenv("LLM_HOST")
        or ""
    ).strip()
    if not raw:
        return {
            "status": "unconfigured",
            "ok": None,
            "url": None,
            "latency_ms": None,
            "detail": "Model endpoint is not configured",
        }
    target = raw if raw.startswith(("http://", "https://")) else f"http://{raw}"
    trimmed = target.rstrip("/")
    if trimmed.endswith("/v1"):
        target = f"{trimmed}/models"
    elif not trimmed.endswith("/v1/models"):
        target = f"{trimmed}/v1/models"
    else:
        target = trimmed
    ok, detail, latency_ms = await _bounded_http_probe(target)
    return {
        "status": "ok" if ok else "unavailable",
        "ok": ok,
        "url": raw,
        "latency_ms": latency_ms,
        "detail": detail,
    }


async def _collect_health() -> dict:
    redis_snapshot, whisper_http, model = await asyncio.gather(
        _redis_health_snapshot(),
        _whisper_http_health(),
        _model_health(),
    )
    components = {
        **redis_snapshot["components"],
        "whisper_http": whisper_http,
        "model": model,
    }
    degraded = not redis_snapshot["redis_ok"] or any(
        component.get("ok") is False
        for name, component in components.items()
        if name != "redis"
    )
    return {
        "status": "degraded" if degraded else "ok",
        "redis": redis_snapshot["redis_ok"],
        "version": _runtime_version(),
        "git_sha": _runtime_git_sha(),
        "uptime_seconds": round(time.monotonic() - _PROCESS_START_MONOTONIC, 3),
        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "components": components,
    }


@app.get(
    "/api/health",
    tags=["health"],
    summary="Check API, workers, queues, and dependency health",
    response_model=HealthResponse,
)
@app.get(
    "/api/status",
    tags=["health"],
    summary="Check API, workers, queues, and dependency health",
    response_model=HealthResponse,
)
async def health() -> HealthResponse:
    """Deep health payload.

    ``status`` and ``redis`` are kept for existing readiness probes. The
    ``components`` map reports Redis, worker heartbeats, queue depths, dead
    letters, TTS, Whisper HTTP, Discord heartbeats, and model availability.
    """
    return await _collect_health()


# ---------------------------------------------------------------------------
# Optional Prometheus metrics (stdlib text exposition)
# ---------------------------------------------------------------------------

_METRICS_TRUTHY = {"1", "true", "yes", "on", "enabled"}
_METRICS_TOKEN_HEADERS = ("x-metrics-token", "x-dorf-token")
_METRIC_LABEL_SAFE = re.compile(r"[^A-Za-z0-9_.:/-]")


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in _METRICS_TRUTHY


def _metrics_enabled() -> bool:
    return _env_flag("METRICS_ENABLED", default=False)


def _metrics_token() -> str | None:
    raw = os.getenv("METRICS_TOKEN")
    return raw.strip() if raw and raw.strip() else None


def _supplied_metrics_token(request: Request) -> str:
    authorization = request.headers.get("authorization") or ""
    if authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
        if token:
            return token
    for header in _METRICS_TOKEN_HEADERS:
        value = (request.headers.get(header) or "").strip()
        if value:
            return value
    return ""


def _prom_escape(value: object) -> str:
    text = str(value)
    return (
        text.replace("\\", "\\\\")
        .replace("\n", "\\n")
        .replace('"', '\\"')
    )


def _prom_label_value(value: object, *, limit: int = 64) -> str:
    text = str(value if value is not None else "")
    if len(text) > limit:
        text = text[:limit]
    if not text:
        text = "unknown"
    return text


def _prom_number(value: object) -> str:
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "NaN"
    if math.isnan(number):
        return "NaN"
    if math.isinf(number):
        return "+Inf" if number > 0 else "-Inf"
    if number == int(number):
        return str(int(number))
    return f"{number:.6g}"


def _append_metric_family(
    lines: list[str],
    name: str,
    help_text: str,
    samples: list[tuple[dict[str, object], object]],
    *,
    metric_type: str = "gauge",
) -> None:
    if not samples:
        return
    lines.append(f"# HELP {name} {help_text}")
    lines.append(f"# TYPE {name} {metric_type}")
    for labels, value in samples:
        if labels:
            label_text = ",".join(
                f'{key}="{_prom_escape(val)}"'
                for key, val in sorted(labels.items())
            )
            lines.append(f"{name}{{{label_text}}} {_prom_number(value)}")
        else:
            lines.append(f"{name} {_prom_number(value)}")


def _collect_metrics_extra_sync() -> dict:
    """Read bounded request-history/avatar/marker aggregates; never raises."""
    result = {
        "request_stages": {},
        "request_results": {},
        "request_tts": {},
        "request_count": 0,
        "duration_count": 0,
        "duration_sum": 0.0,
        "avatar_state": None,
        "tts_error_markers": 0,
        "voice_stop_markers": 0,
    }
    try:
        result["avatar_state"] = redis_client.get(AVATAR_STATE_KEY)
    except Exception:
        pass

    try:
        ids = redis_client.zrevrange(
            REQUEST_HISTORY_INDEX_KEY, 0, max(0, _REQUEST_HISTORY_MAX - 1)
        )
        if ids:
            history_keys = [
                f"{REQUEST_HISTORY_KEY_PREFIX}:{request_id}" for request_id in ids
            ]
            stage_keys = [
                f"{REQUEST_STAGE_KEY_PREFIX}:{request_id}" for request_id in ids
            ]
            values = redis_client.mget([*history_keys, *stage_keys])
            count = len(ids)
            history_values = values[:count]
            stage_values = values[count:]
            for meta_raw, stage_raw in zip(history_values, stage_values):
                meta = _decode_marker(meta_raw)
                stage = _decode_marker(stage_raw)
                if not meta and not stage:
                    continue
                result["request_count"] += 1
                stage_name = str(
                    stage.get("stage") or meta.get("stage") or "unknown"
                )
                stage_name = _METRIC_LABEL_SAFE.sub("_", stage_name)[:32] or "unknown"
                result["request_stages"][stage_name] = (
                    result["request_stages"].get(stage_name, 0) + 1
                )
                result_status = str(
                    stage.get("result_status")
                    or meta.get("result_status")
                    or "pending"
                )
                if stage_name in ("ready", "failed", "cancelled") and result_status == "pending":
                    result_status = (
                        "ready" if stage_name == "ready" else stage_name
                    )
                result_status = (
                    _METRIC_LABEL_SAFE.sub("_", result_status)[:32] or "unknown"
                )
                result["request_results"][result_status] = (
                    result["request_results"].get(result_status, 0) + 1
                )
                tts_status = (
                    stage.get("tts_status")
                    or stage.get("tts_stage")
                    or meta.get("tts_status")
                )
                if isinstance(tts_status, str) and tts_status:
                    tts_name = _METRIC_LABEL_SAFE.sub("_", tts_status)[:32]
                    result["request_tts"][tts_name] = (
                        result["request_tts"].get(tts_name, 0) + 1
                    )
                elapsed = stage.get("elapsed_seconds") or meta.get("elapsed_seconds")
                if not isinstance(elapsed, (int, float)) or isinstance(elapsed, bool):
                    queued = (
                        stage.get("queued_at")
                        or meta.get("queued_at")
                        or meta.get("created_at")
                    )
                    finished = stage.get("finished_at") or meta.get("finished_at")
                    if isinstance(queued, (int, float)) and isinstance(
                        finished, (int, float)
                    ):
                        elapsed = max(0.0, float(finished) - float(queued))
                if (
                    isinstance(elapsed, (int, float))
                    and not isinstance(elapsed, bool)
                    and math.isfinite(float(elapsed))
                ):
                    result["duration_count"] += 1
                    result["duration_sum"] += max(0.0, float(elapsed))
    except Exception:
        pass

    for prefix, key in (
        (f"{PET_TTS_ERROR_KEY_PREFIX}:", "tts_error_markers"),
        ("voice_stop_before:", "voice_stop_markers"),
    ):
        try:
            count = 0
            for _ in redis_client.scan_iter(match=f"{prefix}*", count=100):
                count += 1
                if count >= 1000:
                    break
            result[key] = count
        except Exception:
            pass
    return result


def _build_metrics_text(
    snapshot: dict, extra: dict, *, started_at: float | None = None
) -> str:
    components = snapshot.get("components") or {}
    redis_ok = bool(snapshot.get("redis_ok"))
    lines: list[str] = []
    version = _runtime_version()
    git_sha = _runtime_git_sha() or "unknown"
    _append_metric_family(
        lines,
        "dorf_api_info",
        "DORF API build information.",
        [
            (
                {
                    "version": _prom_label_value(version, limit=64),
                    "git_sha": _prom_label_value(git_sha, limit=64),
                },
                1,
            )
        ],
    )
    _append_metric_family(
        lines,
        "dorf_api_uptime_seconds",
        "Seconds since the API process started.",
        [({}, max(0.0, time.monotonic() - _PROCESS_START_MONOTONIC))],
    )
    _append_metric_family(
        lines,
        "dorf_contract_schema_version",
        "Shared cross-component contract schema version.",
        [({}, CONTRACT["schema_version"])],
    )
    _append_metric_family(
        lines,
        "dorf_metrics_redis_up",
        "Whether the API can reach Redis (1 = up, 0 = down).",
        [({}, redis_ok)],
    )
    redis_component = components.get("redis") or {}
    if redis_ok and isinstance(redis_component.get("latency_ms"), (int, float)):
        _append_metric_family(
            lines,
            "dorf_redis_latency_ms",
            "Last Redis ping latency in milliseconds.",
            [({}, float(redis_component["latency_ms"]))],
        )

    queues_component = components.get("queues") or {}
    queue_items = queues_component.get("items") or {}
    queue_names = list(_HEALTH_CONFIG["queues"])
    depth_samples = []
    limit_samples = []
    for queue in queue_names:
        state = queue_items.get(queue) if isinstance(queue_items, dict) else None
        depth = state.get("depth") if isinstance(state, dict) else None
        limit = (
            state.get("limit")
            if isinstance(state, dict) and state.get("limit") is not None
            else _QUEUE_LIMITS.get(queue)
        )
        depth_samples.append(
            ({"queue": _prom_label_value(queue)}, depth if depth is not None else "NaN")
        )
        limit_samples.append(
            ({"queue": _prom_label_value(queue)}, limit if limit is not None else "NaN")
        )
    _append_metric_family(
        lines,
        "dorf_queue_depth",
        "Current queue depth by contract queue.",
        depth_samples,
    )
    _append_metric_family(
        lines,
        "dorf_queue_limit",
        "Configured queue limit by contract queue (NaN = unbounded).",
        limit_samples,
    )

    workers_component = components.get("workers") or {}
    worker_states = workers_component.get("queues") or {}
    ready_samples = []
    age_samples = []
    for queue in _HEALTH_CONFIG["worker_queues"]:
        state = worker_states.get(queue) if isinstance(worker_states, dict) else None
        ready = bool(state.get("ready")) if isinstance(state, dict) else False
        age = state.get("age_seconds") if isinstance(state, dict) else None
        ready_samples.append(({"queue": _prom_label_value(queue)}, ready))
        age_samples.append(
            (
                {"queue": _prom_label_value(queue)},
                age if isinstance(age, (int, float)) else "NaN",
            )
        )
    _append_metric_family(
        lines,
        "dorf_worker_ready",
        "Whether a required/optional queue worker heartbeat is present.",
        ready_samples,
    )
    _append_metric_family(
        lines,
        "dorf_worker_heartbeat_age_seconds",
        "Age of the latest worker heartbeat (NaN when absent).",
        age_samples,
    )

    dead_component = components.get("dead_letters") or {}
    dead_available = dead_component.get("status") != "unavailable"
    dead_counts = dead_component.get("counts") or {}
    dead_total = dead_component.get("total") if dead_available else None
    dead_samples = []
    for queue in _HEALTH_CONFIG["dead_letter_queues"]:
        count = (
            dead_counts.get(queue)
            if dead_available and isinstance(dead_counts, dict)
            else None
        )
        dead_samples.append(
            ({"queue": _prom_label_value(queue)}, count if count is not None else "NaN")
        )
    _append_metric_family(
        lines,
        "dorf_dead_letter_count",
        "Dead-letter queue lengths by queue.",
        dead_samples,
    )
    _append_metric_family(
        lines,
        "dorf_dead_letters_total",
        "Total items in dead-letter queues.",
        [({}, dead_total if dead_total is not None else "NaN")],
    )

    tts_component = components.get("tts") or {}
    tts_providers = tts_component.get("providers") or {}
    tts_ready_samples = []
    tts_error_samples = []
    if isinstance(tts_providers, dict):
        for provider, state in sorted(tts_providers.items()):
            if not isinstance(state, dict):
                continue
            status = state.get("status")
            tts_ready_samples.append(
                (
                    {"provider": _prom_label_value(provider)},
                    1 if status == "ok" else 0,
                )
            )
            tts_error_samples.append(
                (
                    {"provider": _prom_label_value(provider)},
                    1 if status == "error" else 0,
                )
            )
    _append_metric_family(
        lines,
        "dorf_tts_provider_ready",
        "Whether a TTS provider has a fresh ready marker (1/0).",
        tts_ready_samples,
    )
    _append_metric_family(
        lines,
        "dorf_tts_provider_error",
        "Whether a TTS provider is reporting an error marker (1/0).",
        tts_error_samples,
    )
    _append_metric_family(
        lines,
        "dorf_tts_error_markers",
        "Current bounded per-request pet TTS error markers.",
        [({}, extra.get("tts_error_markers", 0))],
    )

    _append_metric_family(
        lines,
        "dorf_requests_recorded",
        "Requests currently retained in the bounded request-history window.",
        [({}, extra.get("request_count", 0))],
    )
    _append_metric_family(
        lines,
        "dorf_request_stage_count",
        "Retained request-history entries by stage.",
        [
            ({"stage": _prom_label_value(stage, limit=32)}, count)
            for stage, count in sorted(extra.get("request_stages", {}).items())
        ],
    )
    _append_metric_family(
        lines,
        "dorf_request_result_count",
        "Retained request-history entries by result status.",
        [
            ({"result_status": _prom_label_value(status, limit=32)}, count)
            for status, count in sorted(extra.get("request_results", {}).items())
        ],
    )
    _append_metric_family(
        lines,
        "dorf_request_tts_count",
        "Retained request-history entries by TTS status.",
        [
            ({"tts_status": _prom_label_value(status, limit=32)}, count)
            for status, count in sorted(extra.get("request_tts", {}).items())
        ],
    )
    _append_metric_family(
        lines,
        "dorf_request_duration_seconds_count",
        "Number of retained requests with a recorded duration.",
        [({}, extra.get("duration_count", 0))],
    )
    _append_metric_family(
        lines,
        "dorf_request_duration_seconds_sum",
        "Sum of recorded request durations in seconds.",
        [({}, extra.get("duration_sum", 0.0))],
    )

    avatar_state = extra.get("avatar_state")
    if not isinstance(avatar_state, str) or not avatar_state.strip():
        avatar_state = "idle"
    avatar_state = _METRIC_LABEL_SAFE.sub("_", avatar_state.strip())[:32] or "idle"
    _append_metric_family(
        lines,
        "dorf_avatar_state",
        "Current avatar state marker (1 for the active state).",
        [({"state": _prom_label_value(avatar_state)}, 1)],
    )
    _append_metric_family(
        lines,
        "dorf_avatar_active",
        "Whether the desktop avatar is in a non-idle state.",
        [({}, 0 if avatar_state == "idle" else 1)],
    )
    _append_metric_family(
        lines,
        "dorf_voice_stop_markers",
        "Current voice stop-before watermark markers.",
        [({}, extra.get("voice_stop_markers", 0))],
    )

    discord_component = components.get("discord") or {}
    discord_bots = discord_component.get("bots") or {}
    discord_present = []
    discord_age = []
    if isinstance(discord_bots, dict):
        for bot, state in sorted(discord_bots.items()):
            if not isinstance(state, dict):
                continue
            present = bool(state.get("present"))
            age = state.get("age_seconds")
            discord_present.append(
                ({"bot": _prom_label_value(bot)}, 1 if present else 0)
            )
            discord_age.append(
                (
                    {"bot": _prom_label_value(bot)},
                    age if isinstance(age, (int, float)) else "NaN",
                )
            )
    _append_metric_family(
        lines,
        "dorf_discord_heartbeat_present",
        "Whether a Discord bot heartbeat is present (1/0).",
        discord_present,
    )
    _append_metric_family(
        lines,
        "dorf_discord_heartbeat_age_seconds",
        "Age of the latest Discord heartbeat (NaN when unknown).",
        discord_age,
    )
    return "\n".join(lines) + "\n"


@app.get(
    "/metrics",
    tags=["metrics"],
    summary="Prometheus text-exposition metrics (when METRICS_ENABLED=true)",
    responses={
        200: {
            "description": "Prometheus text exposition.",
            "content": {"text/plain": {"schema": {"type": "string"}}},
        },
        **error_responses(401, 404),
    },
)
async def metrics(request: Request) -> Response:
    """Expose safe operational metrics without prompts, answers, or tokens."""
    if not _metrics_enabled():
        raise APIError(404, "Metrics endpoint is disabled", code="not_found")
    expected = _metrics_token()
    if expected:
        supplied = _supplied_metrics_token(request)
        if not supplied or not _token_matches(supplied, expected):
            raise APIError(
                401,
                "Metrics token required",
                code="unauthorized",
                headers={"WWW-Authenticate": "Bearer"},
            )
    snapshot = await _redis_health_snapshot()
    try:
        extra = await asyncio.wait_for(
            asyncio.to_thread(_collect_metrics_extra_sync),
            timeout=_HEALTH_REDIS_TIMEOUT_S,
        )
    except Exception:
        extra = {}
    text = _build_metrics_text(snapshot, extra)
    return Response(
        content=text,
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )


# ---------------------------------------------------------------------------
# Admin API (dedicated DORF_ADMIN_TOKEN)
# ---------------------------------------------------------------------------

def _decode_deadletter(raw: object) -> dict | None:
    if isinstance(raw, bytes):
        text = raw.decode("utf-8", "replace")
    elif isinstance(raw, str):
        text = raw
    else:
        return None
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _deadletter_redacted_sample(raw: object) -> dict:
    if isinstance(raw, bytes):
        text = raw.decode("utf-8", "replace")
    elif isinstance(raw, str):
        text = raw
    else:
        text = ""
    size = len(text.encode("utf-8", "replace"))
    record = _decode_deadletter(raw)
    if record is None:
        return {"redacted": True, "format": "unparseable", "bytes": size}
    sample: dict[str, object] = {"redacted": True, "bytes": size}
    safe_tokens = (
        "stage",
        "dead_reason",
        "error_type",
        "provider",
        "voice",
        "persona",
        "source",
    )
    for key in safe_tokens:
        value = record.get(key)
        if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", value):
            sample[key] = value
    for key in ("unique_id", "trace_id"):
        value = record.get(key)
        if isinstance(value, str) and _IDEMPOTENCY_KEY.fullmatch(value):
            sample[key] = value
    if isinstance(record.get("queue"), str) and record["queue"] in _ALL_QUEUE_NAMES:
        sample["queue"] = record["queue"]
    attempt = record.get("attempt")
    if type(attempt) is int and 1 <= attempt <= 1000:
        sample["attempt"] = attempt
    timestamp = record.get("time") or record.get("ts")
    if isinstance(timestamp, (int, float)) and not isinstance(timestamp, bool):
        sample["time"] = round(float(timestamp), 3)
    sample["has_payload"] = "raw" in record or any(
        key in record
        for key in (
            "message",
            "response",
            "prompt",
            "question",
            "answer",
            "context",
            "text",
            "payload",
        )
    )
    safe_keys = {
        "queue", "stage", "dead_reason", "error_type", "provider", "voice",
        "persona", "source", "time", "ts", "attempt", "unique_id", "trace_id",
    }
    sample["fields_redacted"] = max(0, len(record) - len(safe_keys & set(record)))
    return sample


def _strip_deadletter_fields(record: dict) -> dict:
    cleaned = dict(record)
    for key in ("dead_reason", "last_error"):
        cleaned.pop(key, None)
    if "attempt" in cleaned:
        cleaned["attempt"] = 1
    return cleaned


def _persona_for_queue(queue: str, persona: object = None) -> str:
    value = str(persona or "").strip().lower()
    if value in ("nic", "derf"):
        return value
    if queue in (
        _QUEUES["nic_audio"],
        _QUEUES["nic_playback"],
        _QUEUES["nic_response"],
        _QUEUES["voice_nic_response"],
        _QUEUES["voice_control_nic"],
    ):
        return "nic"
    return "derf"


def _requeue_target(raw: object, dead_queue: str) -> tuple[str, str]:
    if isinstance(raw, bytes):
        raw_text = raw.decode("utf-8", "replace")
    elif isinstance(raw, str):
        raw_text = raw
    else:
        raise ValueError("unparseable_record")
    record = _decode_deadletter(raw_text)
    if dead_queue == _QUEUES["whisper_dead"]:
        if record is None:
            return _QUEUES["whisper"], raw_text
        cleaned = _strip_deadletter_fields(record)
        cleaned.pop("attempt", None)
        return _QUEUES["whisper"], json.dumps(cleaned)

    if dead_queue == _QUEUES["voice_response_dead"]:
        if record is None:
            raise ValueError("unparseable_record")
        inner_raw = record.get("raw")
        inner = _decode_deadletter(inner_raw) if isinstance(inner_raw, str) else inner_raw if isinstance(inner_raw, dict) else None
        persona = (inner or {}).get("persona") if isinstance(inner, dict) else None
        persona = persona or record.get("persona")
        explicit = record.get("queue")
        if inner_raw is not None:
            if not isinstance(inner_raw, str):
                inner_raw = json.dumps(inner_raw)
            if isinstance(explicit, str) and explicit:
                if explicit not in _RESPONSE_DEST_QUEUES:
                    raise ValueError("invalid_destination")
                destination = explicit
            elif "started_at_us" in record and (
                "guild_id" in record or "channel_id" in record
            ):
                destination = (
                    _QUEUES["voice_nic_response"]
                    if _persona_for_queue(dead_queue, persona) == "nic"
                    else _QUEUES["voice_response"]
                )
            else:
                destination = (
                    _QUEUES["nic_response"]
                    if _persona_for_queue(dead_queue, persona) == "nic"
                    else _QUEUES["derf_response"]
                )
            return destination, inner_raw
        cleaned = _strip_deadletter_fields(record)
        if isinstance(explicit, str) and explicit:
            if explicit not in _RESPONSE_DEST_QUEUES:
                raise ValueError("invalid_destination")
            destination = explicit
        elif "started_at_us" in record and (
            "guild_id" in record or "channel_id" in record
        ):
            destination = (
                _QUEUES["voice_nic_response"]
                if _persona_for_queue(dead_queue, persona) == "nic"
                else _QUEUES["voice_response"]
            )
        else:
            destination = (
                _QUEUES["nic_response"]
                if _persona_for_queue(dead_queue, persona) == "nic"
                else _QUEUES["derf_response"]
            )
        return destination, json.dumps(cleaned)

    if dead_queue == _QUEUES["voice_speech_dead"]:
        if record is None or "raw" not in record:
            raise ValueError("missing_payload")
        inner_raw = record.get("raw")
        inner = _decode_deadletter(inner_raw) if isinstance(inner_raw, str) else inner_raw if isinstance(inner_raw, dict) else None
        persona = (inner or {}).get("persona") if isinstance(inner, dict) else None
        persona = persona or record.get("persona")
        if persona is not None:
            persona = str(persona).strip().lower()
            if persona not in ("derf", "nic"):
                raise ValueError("unknown_persona")
        explicit = record.get("queue")
        if isinstance(explicit, str) and explicit:
            if explicit not in _SPEECH_DEST_QUEUES:
                raise ValueError("invalid_destination")
            destination = explicit
            expected = _persona_for_queue(destination)
            if persona is not None and expected != persona:
                raise ValueError("persona_mismatch")
        else:
            if persona not in ("derf", "nic"):
                raise ValueError("missing_persona")
            stage = str(record.get("stage") or "").strip().lower()
            if stage == "playback" or (
                isinstance(inner, dict) and "opus_path" in inner
            ):
                destination = (
                    _QUEUES["nic_playback"]
                    if persona == "nic"
                    else _QUEUES["playback"]
                )
            elif stage == "control":
                destination = (
                    _QUEUES["voice_control_nic"]
                    if persona == "nic"
                    else _QUEUES["voice_control_derf"]
                )
            else:
                destination = (
                    _QUEUES["nic_audio"] if persona == "nic" else _QUEUES["audio"]
                )
        if isinstance(inner, dict):
            cleaned = dict(inner)
            if "attempt" in cleaned:
                cleaned["attempt"] = 1
            payload = json.dumps(cleaned)
        elif isinstance(inner_raw, str):
            payload = inner_raw
        else:
            payload = json.dumps(inner_raw)
        return destination, payload

    raise ValueError("unknown_queue")


_ALL_QUEUE_NAMES = frozenset(_QUEUES.values())


def _admin_queues_sync() -> dict:
    names = sorted(_ALL_QUEUE_NAMES)
    queues = {}
    total_depth = 0
    for queue in names:
        depth = int(redis_client.llen(queue))
        inflight = int(redis_client.llen(f"{queue}:inflight"))
        limit = _QUEUE_LIMITS.get(queue)
        queues[queue] = {
            "depth": depth,
            "limit": limit,
            "inflight": inflight,
        }
        total_depth += depth
    return {
        "redis_ok": True,
        "queues": queues,
        "total_depth": total_depth,
        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }


def _admin_deadletters_sync(queue: str | None, limit: int) -> dict:
    queues = [queue] if queue is not None else list(_DEAD_LETTER_QUEUES)
    queues_payload = {}
    combined_samples = []
    total_count = 0
    for name in queues:
        count = int(redis_client.llen(name))
        raws = redis_client.lrange(name, 0, limit - 1)
        samples = []
        for index, raw in enumerate(raws or [], start=1):
            sample = _deadletter_redacted_sample(raw)
            sample["index"] = index
            sample["queue"] = name
            samples.append(sample)
        queues_payload[name] = {
            "queue": name,
            "count": count,
            "returned": len(samples),
            "samples": samples,
        }
        total_count += count
        combined_samples.extend(samples)
    combined_samples = combined_samples[:limit]
    return {
        "queue": queue or "all",
        "count": total_count,
        "returned": len(combined_samples),
        "limit": limit,
        "samples": combined_samples,
        "queues": queues_payload,
    }


def _admin_requeue_sync(queue: str, limit: int) -> dict:
    raws = redis_client.lrange(queue, 0, limit - 1) or []
    requeued = 0
    skipped = []
    destinations: dict[str, int] = {}
    for raw in raws:
        try:
            destination, payload = _requeue_target(raw, queue)
        except ValueError as exc:
            skipped.append({"reason": str(exc)[:64]})
            continue
        if not redis_client.lrem(queue, 1, raw):
            skipped.append({"reason": "changed"})
            continue
        redis_client.lpush(destination, payload)
        requeued += 1
        destinations[destination] = destinations.get(destination, 0) + 1
    remaining = int(redis_client.llen(queue))
    return {
        "queue": queue,
        "status": "ok",
        "limit": limit,
        "requeued": requeued,
        "remaining": remaining,
        "destinations": destinations,
        "skipped": skipped,
    }


def _admin_purge_sync(queue: str, limit: int) -> dict:
    depth = int(redis_client.llen(queue))
    to_remove = min(depth, limit)
    if to_remove > 0:
        redis_client.ltrim(queue, to_remove, -1)
    remaining = int(redis_client.llen(queue))
    return {
        "queue": queue,
        "status": "ok",
        "limit": limit,
        "purged": to_remove,
        "remaining": remaining,
    }


def _read_personas_summary() -> dict:
    import tomllib

    repo_root = Path(__file__).resolve().parent.parent
    default_path = repo_root / "client" / "bot" / "personas.toml"
    override = (os.getenv("DORF_PERSONA_CONFIG") or "").strip()
    paths = [default_path]
    if override:
        paths.append(Path(override).expanduser())
    merged: dict[str, dict] = {}
    for path in paths:
        try:
            with path.open("rb") as handle:
                data = tomllib.load(handle)
        except (OSError, ValueError, tomllib.TOMLDecodeError):
            continue
        personas = data.get("personas")
        if isinstance(personas, dict):
            for name, values in personas.items():
                if isinstance(values, dict):
                    merged.setdefault(str(name), {}).update(values)
    allowed = (
        "prompt",
        "voice",
        "model",
        "timeout_s",
        "max_spoken_chars",
        "session_mode",
        "workspace",
        "label",
        "generation",
    )
    summary = {}
    for name, values in sorted(merged.items()):
        entry = {}
        for key in allowed:
            value = values.get(key)
            if key == "generation" and isinstance(value, dict):
                entry["generation"] = {
                    k: v
                    for k, v in value.items()
                    if k in ("temperature", "max_tokens")
                    and isinstance(v, (int, float))
                    and not isinstance(v, bool)
                }
            elif value is None or isinstance(value, (str, int, float, bool)):
                entry[key] = value
        summary[name] = entry
    return summary


def _admin_config_summary() -> dict:
    caps, limits = _capabilities_values()
    providers = {}
    configured_providers = _TTS_CONFIG.get("providers")
    if isinstance(configured_providers, dict):
        for name, info in configured_providers.items():
            if not isinstance(info, dict):
                continue
            providers[name] = {
                "label": str(info.get("label") or name),
                "description": str(info.get("description") or ""),
                "languages": list(info.get("languages") or []),
                "speaker": bool(info.get("speaker", False)),
                "streaming": bool(info.get("streaming", False)),
                "formats": list(info.get("formats") or []),
                "voice_count": len(info.get("voices") or []),
            }
    return {
        "api": {
            "name": app.title,
            "version": _runtime_version(),
            "git_sha": _runtime_git_sha(),
            "contract_schema_version": CONTRACT["schema_version"],
            "uptime_seconds": round(time.monotonic() - _PROCESS_START_MONOTONIC, 3),
        },
        "capabilities": caps,
        "limits": limits,
        "languages": {
            "default": _LANGUAGES_DEFAULT,
            "catalog": [dict(entry) for entry in _LANGUAGE_CATALOG],
        },
        "tts": {
            "default_provider": str(_TTS_CONFIG.get("default_provider") or "kokoro"),
            "providers": providers,
        },
        "personas": _read_personas_summary(),
        "auth": {
            "api_token_configured": bool(_effective_api_token()),
            "client_tokens_configured": len(_effective_client_tokens()),
            "tailscale_configured": bool(_effective_tailscale_login()),
            "admin_token_configured": bool(_effective_admin_token()),
            "metrics_enabled": _metrics_enabled(),
            "metrics_token_configured": bool(_metrics_token()),
        },
        "redis": {
            "host": REDIS_HOST,
            "port": REDIS_PORT,
            "db": REDIS_DB,
            "password_configured": bool(REDIS_PASSWORD),
        },
        "request_history": _history_payload(),
        "rate_limits": _rate_limits_payload(),
        "ttls": _ttl_values(),
    }


def _validate_admin_deadletter_queue(queue: str) -> str:
    if queue not in _DEAD_LETTER_QUEUES:
        raise APIError(422, "Unknown dead-letter queue", code="invalid_queue")
    return queue


@app.get(
    "/api/admin/queues",
    tags=["admin"],
    summary="Admin: queue depths and limits",
    response_model=AdminQueuesResponse,
    responses=error_responses(401, 403, 422, 503),
)
async def admin_queues(_: str = Depends(require_admin_access)) -> AdminQueuesResponse:
    """Return depths, limits, and in-flight counts for contract queues."""
    try:
        payload = await asyncio.to_thread(_admin_queues_sync)
    except redis.exceptions.RedisError as exc:
        _audit_admin("queues.list", "queues", "error", code="queue_unavailable")
        raise APIError(503, "Queue store unavailable", code="queue_unavailable") from exc
    except Exception as exc:
        _audit_admin("queues.list", "queues", "error", code="internal_error")
        raise APIError(503, "Queue store unavailable", code="queue_unavailable") from exc
    _audit_admin("queues.list", "queues", "ok")
    return payload


@app.get(
    "/api/admin/deadletters",
    tags=["admin"],
    summary="Admin: bounded, redacted dead-letter samples",
    response_model=AdminDeadLettersResponse,
    responses=error_responses(401, 403, 422, 503),
)
async def admin_deadletters(
    queue: str | None = Query(
        default=None,
        pattern=f"^{_PATTERNS['id']}$",
        description="Optional dead-letter queue name; omit for all.",
    ),
    limit: int = Query(
        default=_ADMIN_DEADLETTER_SAMPLE_DEFAULT,
        ge=1,
        le=_ADMIN_DEADLETTER_SAMPLE_MAX,
        description="Maximum redacted samples per queue.",
    ),
    _: str = Depends(require_admin_access),
) -> AdminDeadLettersResponse:
    """List bounded dead-letter counts and redacted metadata samples."""
    audit_target = queue if queue in _DEAD_LETTER_QUEUES else "invalid"
    try:
        if queue is not None:
            _validate_admin_deadletter_queue(queue)
        payload = await asyncio.to_thread(_admin_deadletters_sync, queue, limit)
    except APIError as exc:
        _audit_admin(
            "deadletters.list", audit_target, "error", code=exc.code or "error"
        )
        raise
    except redis.exceptions.RedisError as exc:
        _audit_admin(
            "deadletters.list", audit_target, "error", code="queue_unavailable"
        )
        raise APIError(503, "Queue store unavailable", code="queue_unavailable") from exc
    except Exception as exc:
        _audit_admin("deadletters.list", audit_target, "error", code="queue_unavailable")
        raise APIError(503, "Queue store unavailable", code="queue_unavailable") from exc
    _audit_admin("deadletters.list", audit_target, "ok")
    return payload


@app.post(
    "/api/admin/deadletters/{queue}/requeue",
    tags=["admin"],
    summary="Admin: bounded dead-letter requeue",
    response_model=AdminDeadLetterActionResponse,
    responses=error_responses(401, 403, 422, 503),
)
async def admin_deadletters_requeue(
    queue: str = PathParam(..., pattern=_ID_PATTERN, description="Dead-letter queue name."),
    limit: int = Query(
        default=_ADMIN_DEADLETTER_ACTION_DEFAULT,
        ge=1,
        le=_ADMIN_DEADLETTER_ACTION_MAX,
        description="Maximum dead-letter items to process.",
    ),
    body: AdminDeadLetterActionRequest | None = None,
    _: str = Depends(require_admin_access),
) -> AdminDeadLetterActionResponse:
    """Move up to ``limit`` valid dead letters to their mapped work queues."""
    if body is not None and body.limit is not None:
        limit = body.limit
    audit_target = queue if queue in _DEAD_LETTER_QUEUES else "invalid"
    try:
        _validate_admin_deadletter_queue(queue)
        payload = await asyncio.to_thread(_admin_requeue_sync, queue, limit)
    except APIError as exc:
        _audit_admin(
            "deadletters.requeue", audit_target, "error", code=exc.code or "error"
        )
        raise
    except redis.exceptions.RedisError as exc:
        _audit_admin(
            "deadletters.requeue", audit_target, "error", code="queue_unavailable"
        )
        raise APIError(503, "Queue store unavailable", code="queue_unavailable") from exc
    except Exception as exc:
        _audit_admin(
            "deadletters.requeue", audit_target, "error", code="queue_unavailable"
        )
        raise APIError(503, "Queue store unavailable", code="queue_unavailable") from exc
    _audit_admin("deadletters.requeue", audit_target, "ok")
    return payload


@app.post(
    "/api/admin/deadletters/{queue}/purge",
    tags=["admin"],
    summary="Admin: bounded dead-letter purge",
    response_model=AdminDeadLetterActionResponse,
    responses=error_responses(401, 403, 422, 503),
)
async def admin_deadletters_purge(
    queue: str = PathParam(..., pattern=_ID_PATTERN, description="Dead-letter queue name."),
    limit: int = Query(
        default=_ADMIN_DEADLETTER_ACTION_DEFAULT,
        ge=1,
        le=_ADMIN_DEADLETTER_ACTION_MAX,
        description="Maximum dead-letter items to remove from the head.",
    ),
    body: AdminDeadLetterActionRequest | None = None,
    _: str = Depends(require_admin_access),
) -> AdminDeadLetterActionResponse:
    """Remove up to ``limit`` dead letters from one queue."""
    if body is not None and body.limit is not None:
        limit = body.limit
    audit_target = queue if queue in _DEAD_LETTER_QUEUES else "invalid"
    try:
        _validate_admin_deadletter_queue(queue)
        payload = await asyncio.to_thread(_admin_purge_sync, queue, limit)
    except APIError as exc:
        _audit_admin(
            "deadletters.purge", audit_target, "error", code=exc.code or "error"
        )
        raise
    except redis.exceptions.RedisError as exc:
        _audit_admin(
            "deadletters.purge", audit_target, "error", code="queue_unavailable"
        )
        raise APIError(503, "Queue store unavailable", code="queue_unavailable") from exc
    except Exception as exc:
        _audit_admin("deadletters.purge", audit_target, "error", code="queue_unavailable")
        raise APIError(503, "Queue store unavailable", code="queue_unavailable") from exc
    _audit_admin("deadletters.purge", audit_target, "ok")
    return payload


@app.get(
    "/api/admin/config",
    tags=["admin"],
    summary="Admin: non-secret configuration, limits, capabilities and personas",
    response_model=AdminConfigResponse,
    responses=error_responses(401, 403, 503),
)
async def admin_config(_: str = Depends(require_admin_access)) -> AdminConfigResponse:
    """Return a safe summary without tokens, passwords, prompts or payloads."""
    payload = await asyncio.to_thread(_admin_config_summary)
    _audit_admin("config.read", "config", "ok")
    return payload


def require_mobile_configuration() -> None:
    if not _authentication_configured():
        raise HTTPException(status_code=503, detail="Pet authentication is not configured")


async def require_mobile_access(_: bool = Depends(require_pet_access)) -> None:
    require_mobile_configuration()


@app.get(
    "/api/pet/status",
    tags=["mobile"],
    summary="Check mobile access and reply workers",
    response_model=PetStatusResponse,
    responses=error_responses(401, 403, 503),
)
async def pet_status(_: None = Depends(require_mobile_access)) -> PetStatusResponse:
    """Check mobile credentials and reply-queue readiness without submitting work."""
    required = list(_HEALTH_CONFIG["required_workers"])
    try:
        active = await asyncio.to_thread(
            redis_client.exists,
            *(f"{WORKER_READY_KEY_PREFIX}:{queue}" for queue in required),
        )
    except redis.exceptions.RedisError as exc:
        raise HTTPException(status_code=503, detail="The request queue is unavailable") from exc
    if active != len(required):
        raise HTTPException(status_code=503, detail="The request queue is unavailable")
    return {"status": "ok"}


def generate_unique_id() -> str:
    """uuid4, matching the bot side (md5-of-query collided on repeats)."""
    return uuid.uuid4().hex


def _adaptive_retry_after(depth: int | None, limit: int | None) -> int:
    """Clamp Retry-After between the configured bounds based on queue pressure."""
    low = max(1, _ADMISSION_RETRY_AFTER_MIN_S)
    high = max(low, _ADMISSION_RETRY_AFTER_MAX_S)
    if depth is None or not limit or limit <= 0:
        return low
    ratio = max(0.0, min(1.0, float(depth) / float(limit)))
    value = int(round(low + (high - low) * ratio))
    return max(low, min(high, value))


def _admission_headers(
    *,
    retry_after: int,
    depth: int | None,
    limit: int | None,
    rate_limit: int | None = None,
    rate_remaining: int | None = None,
    rate_reset: int | None = None,
) -> dict[str, str]:
    headers = {
        "Retry-After": str(max(1, int(retry_after))),
        "X-Queue-Depth": str(max(0, int(depth or 0))),
        "X-Queue-Limit": str(max(0, int(limit or 0))),
    }
    if rate_limit is not None:
        headers["X-RateLimit-Limit"] = str(max(0, int(rate_limit)))
    if rate_remaining is not None:
        headers["X-RateLimit-Remaining"] = str(max(0, int(rate_remaining)))
    if rate_reset is not None:
        headers["X-RateLimit-Reset"] = str(max(0, int(rate_reset)))
    return headers


def _raise_admission_error(
    status_code: int,
    code: str,
    detail: str,
    *,
    retry_after: int,
    depth: int | None,
    limit: int | None,
    rate_limit: int | None = None,
    rate_remaining: int | None = None,
    rate_reset: int | None = None,
) -> None:
    raise APIError(
        status_code,
        detail,
        code=code,
        headers=_admission_headers(
            retry_after=retry_after,
            depth=depth,
            limit=limit,
            rate_limit=rate_limit,
            rate_remaining=rate_remaining,
            rate_reset=rate_reset,
        ),
    )


def _queue_depth_sync(queue: str) -> int | None:
    try:
        return int(redis_client.llen(queue))
    except Exception:
        return None


def _client_queue_depth_sync(queue: str, caller: str) -> int | None:
    if not caller:
        return None
    try:
        items = redis_client.lrange(queue, 0, _QUEUE_SCAN_LIMIT - 1)
        ids = []
        for item in items or []:
            try:
                job = json.loads(item)
            except (TypeError, ValueError):
                continue
            if isinstance(job, dict) and job.get("unique_id") is not None:
                ids.append(str(job["unique_id"]))
        if not ids:
            return 0
        owners = redis_client.mget(
            [f"{REQUEST_CALLER_KEY_PREFIX}:{request_id}" for request_id in ids]
        )
        return sum(1 for owner in owners if owner == caller)
    except Exception:
        return None


async def _enforce_client_rate_limit(caller: str, queue: str) -> None:
    """Fixed-window per-caller limit backed by Redis INCR/EXPIRE.

    Redis failures fail closed with the queue-unavailable code instead of
    admitting unbounded work while Redis is unhealthy.
    """
    if _CLIENT_RATE_LIMIT_PER_MINUTE <= 0:
        return
    queue_limit = _queue_limit(queue)
    key = f"{CLIENT_RATE_KEY_PREFIX}:{caller}"
    try:
        count = await asyncio.to_thread(redis_client.incr, key)
        if int(count) == 1:
            await asyncio.to_thread(redis_client.expire, key, _CLIENT_RATE_WINDOW_S)
        ttl = await asyncio.to_thread(redis_client.ttl, key)
        if ttl is None or int(ttl) < 0:
            await asyncio.to_thread(redis_client.expire, key, _CLIENT_RATE_WINDOW_S)
            ttl = _CLIENT_RATE_WINDOW_S
    except redis.exceptions.RedisError as exc:
        _raise_admission_error(
            503,
            "queue_unavailable",
            "Request queue is unavailable",
            retry_after=_ADMISSION_RETRY_AFTER_MIN_S,
            depth=0,
            limit=queue_limit,
        )
        raise AssertionError("unreachable") from exc
    count = int(count)
    ttl_seconds = max(0, int(ttl))
    if count > _CLIENT_RATE_LIMIT_PER_MINUTE:
        depth = await asyncio.to_thread(_queue_depth_sync, queue)
        reset_after = max(1, ttl_seconds or _CLIENT_RATE_WINDOW_S)
        retry_after = max(
            _ADMISSION_RETRY_AFTER_MIN_S,
            min(_ADMISSION_RETRY_AFTER_MAX_S, reset_after),
        )
        _raise_admission_error(
            429,
            "rate_limited",
            "Request rate limit exceeded",
            retry_after=retry_after,
            depth=depth,
            limit=queue_limit,
            rate_limit=_CLIENT_RATE_LIMIT_PER_MINUTE,
            rate_remaining=0,
            rate_reset=reset_after,
        )


def _record_request_history_sync(entry: dict) -> None:
    request_id = entry["request_id"]
    key = f"{REQUEST_HISTORY_KEY_PREFIX}:{request_id}"
    score = float(entry.get("queued_at") or time.time())
    redis_client.set(key, json.dumps(entry), ex=_REQUEST_HISTORY_TTL_S)
    redis_client.zadd(REQUEST_HISTORY_INDEX_KEY, {request_id: score})
    overflow = redis_client.zrange(
        REQUEST_HISTORY_INDEX_KEY, 0, -(_REQUEST_HISTORY_MAX + 1)
    )
    if overflow:
        redis_client.zremrangebyrank(REQUEST_HISTORY_INDEX_KEY, 0, len(overflow) - 1)
        redis_client.delete(
            *(f"{REQUEST_HISTORY_KEY_PREFIX}:{item}" for item in overflow)
        )
    redis_client.expire(REQUEST_HISTORY_INDEX_KEY, _REQUEST_HISTORY_TTL_S)


async def _record_request_history(
    request_id: str,
    *,
    source: str | None,
    caller: str | None,
    queue: str,
    queued_at: float,
) -> None:
    entry = {
        "request_id": request_id,
        "stage": "queued",
        "source": source,
        "client": source,
        "caller": caller,
        "queue": queue,
        "queued_at": queued_at,
        "updated_at": queued_at,
        "created_at": time.time(),
        "cancelled": False,
    }
    try:
        await asyncio.to_thread(_record_request_history_sync, entry)
    except Exception:
        logger.warning(
            "request_history.write_failed request_id=%s", request_id, exc_info=True
        )


def _update_request_history_cancel_sync(request_id: str, now: float) -> None:
    key = f"{REQUEST_HISTORY_KEY_PREFIX}:{request_id}"
    raw = redis_client.get(key)
    if raw is None:
        return
    entry = _decode_marker(raw)
    if not entry:
        return
    entry.update(
        {
            "stage": "cancelled",
            "cancelled": True,
            "cancel_reason": "user_cancelled",
            "updated_at": now,
            "finished_at": now,
        }
    )
    redis_client.set(key, json.dumps(entry), ex=_REQUEST_HISTORY_TTL_S)


async def _update_request_history_cancel(request_id: str, now: float) -> None:
    try:
        await asyncio.to_thread(_update_request_history_cancel_sync, request_id, now)
    except Exception:
        logger.warning(
            "request_history.cancel_update_failed request_id=%s",
            request_id,
            exc_info=True,
        )


def _merge_history_entry(request_id: str, meta: dict, state: dict | None) -> dict:
    if state is not None:
        source = state.get("source")
        client = state.get("client")
        queue = state.get("queue")
        stage = state.get("stage", meta.get("stage", "queued"))
        cancelled = bool(state.get("cancelled"))
        result_status = state.get("result_status", "pending")
        result_ready = bool(state.get("result_ready"))
        result_available = bool(state.get("result_available"))
        tts_status = state.get("tts_status")
        queued_at = state.get("queued_at")
        started_at = state.get("started_at")
        updated_at = state.get("updated_at")
        finished_at = state.get("finished_at")
        elapsed_seconds = state.get("elapsed_seconds")
        error = state.get("error")
    else:
        source = meta.get("source")
        client = meta.get("client") or source
        queue = meta.get("queue")
        stage = meta.get("stage", "queued")
        cancelled = bool(meta.get("cancelled"))
        result_status = meta.get("result_status", "pending")
        result_ready = bool(meta.get("result_ready"))
        result_available = bool(meta.get("result_available"))
        tts_status = meta.get("tts_status")
        queued_at = meta.get("queued_at")
        started_at = meta.get("started_at")
        updated_at = meta.get("updated_at")
        finished_at = meta.get("finished_at")
        elapsed_seconds = meta.get("elapsed_seconds")
        error = meta.get("error")
    return {
        "request_id": request_id,
        "stage": stage,
        "source": source,
        "client": client,
        "caller": (state or {}).get("caller") or meta.get("caller"),
        "queue": queue,
        "cancelled": cancelled,
        "result_status": result_status,
        "result_ready": result_ready,
        "result_available": result_available,
        "tts_status": tts_status,
        "queued_at": queued_at,
        "started_at": started_at,
        "updated_at": updated_at,
        "finished_at": finished_at,
        "elapsed_seconds": elapsed_seconds,
        "error": error,
    }


def _list_request_history_sync(limit: int) -> list[dict]:
    ids = redis_client.zrevrange(REQUEST_HISTORY_INDEX_KEY, 0, limit - 1)
    if not ids:
        return []
    keys = [f"{REQUEST_HISTORY_KEY_PREFIX}:{request_id}" for request_id in ids]
    raws = redis_client.mget(keys)
    entries = []
    for request_id, raw in zip(ids, raws, strict=True):
        meta = _decode_marker(raw)
        if not meta:
            continue
        state = _read_request_state(request_id)
        entries.append(_merge_history_entry(request_id, meta, state))
    return entries


def _append_request_event_sync(request_id: str, event_type: str, **fields) -> dict | None:
    """Append one bounded SSE event to the request event log."""
    if (
        not _IDEMPOTENCY_KEY.fullmatch(request_id)
        or event_type not in ("stage", "text_delta", "text_final", "tts_ready", "error")
    ):
        return None
    list_key = f"{REQUEST_EVENT_KEY_PREFIX}:{request_id}"
    seq_key = f"{REQUEST_EVENT_SEQ_KEY_PREFIX}:{request_id}"
    try:
        seq = redis_client.incr(seq_key)
        event = {
            "id": int(seq),
            "type": event_type,
            "request_id": request_id,
            "timestamp": time.time(),
            **fields,
        }
        redis_client.rpush(list_key, json.dumps(event))
        redis_client.ltrim(list_key, -_REQUEST_EVENT_MAX, -1)
        redis_client.expire(list_key, _REQUEST_EVENT_TTL_S)
        redis_client.expire(seq_key, _REQUEST_EVENT_TTL_S)
        return event
    except Exception as exc:
        logger.warning(
            "request_events.write_failed request_id=%s type=%s error=%s",
            request_id,
            event_type,
            type(exc).__name__,
        )
        return None


def _read_request_events_sync(request_id: str) -> list[dict]:
    list_key = f"{REQUEST_EVENT_KEY_PREFIX}:{request_id}"
    raw_items = redis_client.lrange(list_key, 0, -1) or []
    events = []
    for raw in raw_items:
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "replace")
        try:
            event = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if not isinstance(event, dict):
            continue
        seq = event.get("id")
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1:
            continue
        if not isinstance(event.get("type"), str):
            continue
        events.append(event)
    events.sort(key=lambda item: item["id"])
    return events


def _sse_payload(event: dict) -> str:
    event_id = event.get("id")
    lines = []
    if isinstance(event_id, int) and event_id > 0:
        lines.append(f"id: {event_id}")
    event_type = event.get("type") or "error"
    lines.append(f"event: {event_type}")
    lines.append("data: " + json.dumps(event, separators=(",", ":")))
    return "\n".join(lines) + "\n\n"


def _stage_event_from_state(state: dict) -> dict:
    event = {"type": "stage", "request_id": state.get("request_id")}
    for key in (
        "stage", "source", "client", "caller", "queue", "queue_position",
        "queue_depth", "queued_at", "started_at", "updated_at", "finished_at",
        "elapsed_seconds", "cancelled", "cancel_reason", "error",
        "tts_status", "tts_stage", "tts_updated_at",
    ):
        if key in state and state[key] is not None:
            event[key] = state[key]
    return event


async def _sse_event_stream(request_id: str, request: Request, cursor: int):
    """Stream bounded request events until terminal completion or timeout."""
    last_id = max(0, int(cursor))
    started = time.monotonic()
    last_output = started
    emitted_stage = None
    emitted_tts_ready = False
    emitted_error = False
    initialized = False
    try:
        while True:
            if await request.is_disconnected():
                return
            try:
                events = await asyncio.to_thread(_read_request_events_sync, request_id)
            except redis.exceptions.RedisError as exc:
                yield _sse_payload({
                    "type": "error",
                    "request_id": request_id,
                    "code": "storage_unavailable",
                    "message": "Request events unavailable",
                    "error_type": type(exc).__name__,
                })
                return
            if not initialized:
                for event in events:
                    if event["id"] > last_id:
                        break
                    event_type = event.get("type")
                    if event_type == "stage":
                        emitted_stage = event.get("stage")
                    elif event_type == "tts_ready":
                        emitted_tts_ready = True
                    elif event_type == "error":
                        emitted_error = True
                initialized = True
            for event in events:
                if event["id"] <= last_id:
                    continue
                yield _sse_payload(event)
                last_id = event["id"]
                last_output = time.monotonic()
                event_type = event.get("type")
                if event_type == "stage":
                    emitted_stage = event.get("stage")
                elif event_type == "tts_ready":
                    emitted_tts_ready = True
                elif event_type == "error":
                    emitted_error = True

            try:
                state = await asyncio.to_thread(_read_request_state, request_id)
            except redis.exceptions.RedisError as exc:
                yield _sse_payload({
                    "type": "error",
                    "request_id": request_id,
                    "code": "storage_unavailable",
                    "message": "Request state unavailable",
                    "error_type": type(exc).__name__,
                })
                return
            if state is None:
                yield _sse_payload({
                    "type": "error",
                    "request_id": request_id,
                    "code": "request_expired",
                    "message": "Request expired or unknown",
                })
                return

            stage = state.get("stage")
            tts_status = state.get("tts_status")
            if stage and stage != emitted_stage:
                snapshot = _stage_event_from_state(state)
                yield _sse_payload(snapshot)
                emitted_stage = stage
                last_output = time.monotonic()

            if tts_status == "tts_ready" and not emitted_tts_ready:
                yield _sse_payload({
                    "type": "tts_ready",
                    "request_id": request_id,
                    "status": "tts_ready",
                    "url": f"/api/tts/{request_id}",
                })
                emitted_tts_ready = True
                last_output = time.monotonic()

            if stage in ("ready", "failed", "cancelled"):
                if stage in ("failed", "cancelled") and not emitted_error:
                    code = state.get("error") or (
                        "cancelled" if stage == "cancelled" else "request_failed"
                    )
                    message = (
                        "Request cancelled"
                        if stage == "cancelled"
                        else "Request failed"
                    )
                    yield _sse_payload({
                        "type": "error",
                        "request_id": request_id,
                        "code": code,
                        "message": message,
                    })
                    emitted_error = True
                    last_output = time.monotonic()
                # A ready desktop reply may still be synthesizing speech; keep
                # the stream open for its bounded tts_ready/tts_failed outcome.
                if not (stage == "ready" and tts_status in ("tts_queued", "tts_generating")):
                    return

            elapsed = time.monotonic() - started
            if elapsed >= _STREAM_MAX_WAIT_S:
                yield _sse_payload({
                    "type": "error",
                    "request_id": request_id,
                    "code": "stream_timeout",
                    "message": "Timed out waiting for request events",
                })
                return
            now = time.monotonic()
            if now - last_output >= max(0.001, _STREAM_HEARTBEAT_S):
                yield ": heartbeat\n\n"
                last_output = now
            await asyncio.sleep(max(0.001, min(_STREAM_POLL_S, _STREAM_MAX_WAIT_S)))
    except asyncio.CancelledError:
        raise


# ---------------------------------------------------------------------------
# Image attachments and stored media
# ---------------------------------------------------------------------------

def _media_directory() -> Path:
    return media_utils.resolve_media_dir()


def _media_metadata_valid(meta: object, media_id: str) -> bool:
    if not isinstance(meta, dict):
        return False
    identity = meta.get("media_id")
    if identity is None:
        identity = meta.get("id")
    if identity != media_id:
        return False
    attachment_id = meta.get("attachment_id")
    if attachment_id is not None and attachment_id != media_id:
        return False
    if meta.get("kind") != "image":
        return False
    if meta.get("mime") not in _MEDIA_MIME_TYPES:
        return False
    if meta.get("ext") not in media_utils.ALLOWED_EXTENSIONS:
        return False
    size = meta.get("bytes")
    if not isinstance(size, int) or isinstance(size, bool) or not (0 < size <= _MEDIA_MAX_BYTES):
        return False
    for field in ("width", "height"):
        value = meta.get(field)
        if (
            not isinstance(value, int)
            or isinstance(value, bool)
            or not (0 < value <= _MEDIA_MAX_DIMENSION)
        ):
            return False
    expires_at = meta.get("expires_at")
    if not isinstance(expires_at, (int, float)) or isinstance(expires_at, bool):
        return False
    return expires_at > 0


def _load_media_meta_sync(
    media_id: str, *, prefixes: tuple[str, ...] | None = None
) -> dict | None:
    if not isinstance(media_id, str) or not _MEDIA_ID_RE.fullmatch(media_id):
        return None
    now = time.time()
    search = prefixes or (MEDIA_KEY_PREFIX, ATTACHMENT_KEY_PREFIX)
    for prefix in search:
        key = f"{prefix}:{media_id}"
        raw = redis_client.get(key)
        if raw is None:
            continue
        meta = _decode_marker(raw)
        if not _media_metadata_valid(meta, media_id):
            try:
                redis_client.delete(key)
            except redis.exceptions.RedisError:
                pass
            continue
        if float(meta.get("expires_at", 0)) <= now:
            try:
                redis_client.delete(key)
            except redis.exceptions.RedisError:
                pass
            media_utils.delete_media_file(
                _media_directory(), media_id, str(meta.get("ext"))
            )
            continue
        return meta
    return None


def _store_attachment_sync(meta: dict, data: bytes) -> None:
    media_id = str(meta["media_id"])
    ext = str(meta["ext"])
    media_utils.write_media_atomic(_media_directory(), media_id, ext, data)
    try:
        redis_client.set(
            f"{ATTACHMENT_KEY_PREFIX}:{media_id}",
            json.dumps(meta),
            ex=_MEDIA_ATTACHMENT_TTL_S,
        )
    except Exception:
        media_utils.delete_media_file(_media_directory(), media_id, ext)
        raise


def _count_caller_attachments_sync(owner: str) -> int:
    now = time.time()
    count = 0
    for index, key in enumerate(
        redis_client.scan_iter(match=f"{ATTACHMENT_KEY_PREFIX}:*", count=100)
    ):
        if index >= 500:
            break
        raw = redis_client.get(key)
        meta = _decode_marker(raw)
        if (
            meta.get("owner") == owner
            and isinstance(meta.get("expires_at"), (int, float))
            and float(meta["expires_at"]) > now
        ):
            count += 1
            if count >= _MEDIA_ATTACHMENT_MAX_PER_CALLER:
                break
    return count


def _resolve_attachments_sync(
    attachment_ids: list[str], owner: str
) -> list[dict]:
    descriptors: list[dict] = []
    for attachment_id in attachment_ids:
        meta = _load_media_meta_sync(
            attachment_id, prefixes=(ATTACHMENT_KEY_PREFIX,)
        )
        if meta is None or meta.get("owner") != owner:
            raise media_utils.MediaValidationError(
                "Attachment is missing, expired, or not owned by this caller",
                code="invalid_attachment",
                status_code=422,
            )
        if not media_utils.media_file_exists(
            _media_directory(),
            attachment_id,
            str(meta["ext"]),
            max_bytes=_MEDIA_MAX_BYTES,
        ):
            raise media_utils.MediaValidationError(
                "Attachment is missing, expired, or not owned by this caller",
                code="invalid_attachment",
                status_code=422,
            )
        descriptors.append(
            {
                "attachment_id": attachment_id,
                "media_id": attachment_id,
                "kind": "image",
                "mime": str(meta["mime"]),
                "bytes": int(meta["bytes"]),
                "width": int(meta["width"]),
                "height": int(meta["height"]),
                "name": str(meta.get("name") or f"image.{meta['ext']}"),
                "expires_at": int(meta["expires_at"]),
            }
        )
    return descriptors


def _delete_media_id_sync(media_id: str) -> tuple[int, int]:
    if not _MEDIA_ID_RE.fullmatch(media_id):
        return 0, 0
    removed_keys = 0
    removed_files = 0
    ext: str | None = None
    for prefix in (MEDIA_KEY_PREFIX, ATTACHMENT_KEY_PREFIX):
        key = f"{prefix}:{media_id}"
        raw = redis_client.get(key)
        if raw is None:
            continue
        meta = _decode_marker(raw)
        candidate = meta.get("ext")
        if candidate in media_utils.ALLOWED_EXTENSIONS:
            ext = str(candidate)
        removed_keys += int(redis_client.delete(key) or 0)
    if ext is not None:
        removed_files += media_utils.delete_media_file(
            _media_directory(), media_id, ext
        )
    else:
        for candidate in sorted(media_utils.ALLOWED_EXTENSIONS):
            removed_files += media_utils.delete_media_file(
                _media_directory(), media_id, candidate
            )
    return removed_keys, removed_files


def _cleanup_request_media_sync(
    request_id: str, known_ids: list[str] | None = None
) -> tuple[int, int]:
    media_ids = {
        media_id
        for media_id in (known_ids or [])
        if isinstance(media_id, str) and _MEDIA_ID_RE.fullmatch(media_id)
    }
    try:
        for index, key in enumerate(
            redis_client.scan_iter(match=f"{MEDIA_KEY_PREFIX}:*", count=100)
        ):
            if index >= _MEDIA_SWEEP_LIMIT:
                break
            if isinstance(key, bytes):
                key = key.decode("utf-8", "replace")
            if not isinstance(key, str):
                continue
            raw = redis_client.get(key)
            meta = _decode_marker(raw)
            if meta.get("request_id") != request_id:
                continue
            suffix = key.split(":", 1)[1] if ":" in key else ""
            if _MEDIA_ID_RE.fullmatch(suffix):
                media_ids.add(suffix)
    except Exception:
        pass
    removed_keys = 0
    removed_files = 0
    for media_id in sorted(media_ids):
        try:
            keys, files = _delete_media_id_sync(media_id)
        except Exception:
            continue
        removed_keys += keys
        removed_files += files
    return removed_keys, removed_files


def _sweep_media_files_sync() -> int:
    directory = _media_directory()
    files = media_utils.iter_media_files(directory, limit=_MEDIA_SWEEP_LIMIT)
    if not files:
        return 0
    cutoff = time.time() - _MEDIA_SWEEP_GRACE_S
    candidates = []
    for path, media_id, ext in files:
        try:
            info = path.stat(follow_symlinks=False)
        except OSError:
            continue
        if info.st_mtime <= cutoff:
            candidates.append((path, media_id, ext))
    if not candidates:
        return 0
    keys: list[str] = []
    for _path, media_id, _ext in candidates:
        keys.append(f"{MEDIA_KEY_PREFIX}:{media_id}")
        keys.append(f"{ATTACHMENT_KEY_PREFIX}:{media_id}")
    raws = redis_client.mget(keys)
    removed = 0
    for index, (path, _media_id, _ext) in enumerate(candidates):
        if raws[index * 2] is not None or raws[index * 2 + 1] is not None:
            continue
        try:
            path.unlink(missing_ok=True)
            removed += 1
        except OSError:
            continue
    return removed


def _media_payload() -> dict:
    return {
        "enabled": True,
        "input": True,
        "output": True,
        "vision": _MEDIA_VISION,
        "max_bytes": _MEDIA_MAX_BYTES,
        "max_dimension": _MEDIA_MAX_DIMENSION,
        "max_request_attachments": _MEDIA_MAX_REQUEST_ATTACHMENTS,
        "max_attachments_per_caller": _MEDIA_ATTACHMENT_MAX_PER_CALLER,
        "attachment_ttl_s": _MEDIA_ATTACHMENT_TTL_S,
        "output_ttl_s": _MEDIA_OUTPUT_TTL_S,
        "mime_types": list(_MEDIA_MIME_TYPES),
        "kinds": list(_MEDIA_CONFIG.get("kinds") or ["image"]),
        "endpoints": dict(_MEDIA_ENDPOINTS),
        "status_codes": {
            "uploaded": 201,
            "deleted": 200,
            "invalid_media": 422,
            "invalid_attachment": 422,
            "unsupported_media_type": 415,
            "media_too_large": 413,
            "attachment_limit": 429,
            "unknown": 404,
            "unavailable": 503,
        },
    }


@app.post(
    "/api/attachments",
    status_code=201,
    tags=["media"],
    summary="Upload an image attachment",
    response_model=AttachmentResponse,
    responses=error_responses(400, 401, 403, 413, 415, 422, 429, 503),
)
async def upload_attachment(
    request: Request,
    _: bool = Depends(require_pet_access),
) -> AttachmentResponse:
    """Accept raw image bytes and store bounded metadata plus an atomic file."""
    content_type = request.headers.get("content-type")
    try:
        mime = media_utils.normalize_mime(content_type)
    except media_utils.MediaValidationError as exc:
        raise APIError(exc.status_code, exc.detail, code=exc.code) from exc
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > _MEDIA_MAX_BYTES:
                raise APIError(
                    413,
                    "Image attachment exceeds the size limit",
                    code="media_too_large",
                )
        except ValueError:
            pass
    data = bytearray()
    try:
        async for chunk in request.stream():
            if len(data) + len(chunk) > _MEDIA_MAX_BYTES:
                raise APIError(
                    413,
                    "Image attachment exceeds the size limit",
                    code="media_too_large",
                )
            data.extend(chunk)
    except ClientDisconnect as exc:
        raise APIError(400, "Client disconnected", code="bad_request") from exc
    try:
        mime, ext, width, height = media_utils.parse_image(
            bytes(data),
            content_type,
            max_bytes=_MEDIA_MAX_BYTES,
            max_dimension=_MEDIA_MAX_DIMENSION,
        )
    except media_utils.MediaValidationError as exc:
        raise APIError(exc.status_code, exc.detail, code=exc.code) from exc
    caller_label = getattr(request.state, "caller_label", "legacy")
    try:
        existing = await asyncio.to_thread(
            _count_caller_attachments_sync, caller_label
        )
    except redis.exceptions.RedisError as exc:
        raise APIError(503, "Media store unavailable", code="media_unavailable") from exc
    if existing >= _MEDIA_ATTACHMENT_MAX_PER_CALLER:
        raise APIError(
            429,
            "Attachment limit reached; discard unused attachments or wait for expiry",
            code="attachment_limit",
            headers={"Retry-After": "60"},
        )
    media_id = uuid.uuid4().hex
    now = time.time()
    expires_at = int(now) + _MEDIA_ATTACHMENT_TTL_S
    name = media_utils.sanitize_filename(request.headers.get("x-file-name"), mime)
    meta = {
        "attachment_id": media_id,
        "media_id": media_id,
        "kind": "image",
        "mime": mime,
        "bytes": len(data),
        "width": width,
        "height": height,
        "ext": ext,
        "name": name,
        "owner": caller_label,
        "created_at": now,
        "expires_at": expires_at,
    }
    try:
        await asyncio.to_thread(_store_attachment_sync, meta, bytes(data))
    except media_utils.MediaValidationError as exc:
        raise APIError(exc.status_code, exc.detail, code=exc.code) from exc
    except redis.exceptions.RedisError as exc:
        raise APIError(503, "Media store unavailable", code="media_unavailable") from exc
    try:
        await asyncio.to_thread(_sweep_media_files_sync)
    except Exception:
        pass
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


@app.delete(
    "/api/attachments/{attachment_id}",
    tags=["media"],
    summary="Discard an unused image attachment",
    response_model=AttachmentDeleteResponse,
    responses=error_responses(401, 403, 404, 422, 503),
)
async def delete_attachment(
    request: Request,
    attachment_id: str = PathParam(..., pattern=_MEDIA_ID_PATTERN),
    _: bool = Depends(require_pet_access),
) -> AttachmentDeleteResponse:
    """Remove an unused attachment owned by the caller."""
    caller_label = getattr(request.state, "caller_label", "legacy")
    try:
        meta = await asyncio.to_thread(
            _load_media_meta_sync,
            attachment_id,
            prefixes=(ATTACHMENT_KEY_PREFIX,),
        )
    except redis.exceptions.RedisError as exc:
        raise APIError(503, "Media store unavailable", code="media_unavailable") from exc
    if meta is None or meta.get("owner") != caller_label:
        raise APIError(404, "Attachment not found or expired", code="not_found")
    try:
        await asyncio.to_thread(_delete_media_id_sync, attachment_id)
    except redis.exceptions.RedisError as exc:
        raise APIError(503, "Media store unavailable", code="media_unavailable") from exc
    return {"attachment_id": attachment_id, "status": "deleted", "deleted": True}


@app.get(
    "/api/media/{media_id}",
    tags=["media"],
    summary="Download a stored image attachment or generated image",
    responses={
        200: {
            "description": "Stored image bytes.",
            "content": {"image/*": {"schema": {"type": "string", "format": "binary"}}},
        },
        **error_responses(401, 403, 404, 422, 503),
    },
)
async def get_media(
    media_id: str = PathParam(..., pattern=_MEDIA_ID_PATTERN),
    _: bool = Depends(require_pet_access),
):
    """Serve an image with its validated MIME type and no path disclosure."""
    try:
        meta = await asyncio.to_thread(_load_media_meta_sync, media_id)
    except redis.exceptions.RedisError as exc:
        raise APIError(503, "Media store unavailable", code="media_unavailable") from exc
    if meta is None:
        try:
            await asyncio.to_thread(_sweep_media_files_sync)
        except Exception:
            pass
        raise APIError(404, "Media not found or expired", code="not_found")
    ext = str(meta["ext"])
    mime = str(meta["mime"])
    try:
        data = await asyncio.to_thread(
            media_utils.read_media_file,
            _media_directory(),
            media_id,
            ext,
            max_bytes=_MEDIA_MAX_BYTES,
        )
    except redis.exceptions.RedisError as exc:
        raise APIError(503, "Media store unavailable", code="media_unavailable") from exc
    if data is None:
        try:
            await asyncio.to_thread(
                redis_client.delete,
                f"{MEDIA_KEY_PREFIX}:{media_id}",
                f"{ATTACHMENT_KEY_PREFIX}:{media_id}",
            )
        except redis.exceptions.RedisError:
            pass
        raise APIError(404, "Media not found or expired", code="not_found")
    return Response(
        content=data,
        media_type=mime,
        headers={
            "Content-Disposition": f'inline; filename="{media_id}.{ext}"',
            "Cache-Control": "private, max-age=300",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.post(
    "/api/process_query",
    tags=["queries"],
    summary="Submit a query",
    response_model=ProcessQueryResponse,
    responses=error_responses(401, 403, 409, 413, 422, 429, 503),
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {"$ref": "#/components/schemas/ProcessQueryRequest"},
                }
            },
        }
    },
)
async def process_query(request: Request, authenticated: bool = Depends(require_pet_access)) -> ProcessQueryResponse:
    body = bytearray()
    try:
        async for chunk in request.stream():
            if len(body) + len(chunk) > _MAX_QUERY_BODY_BYTES:
                raise HTTPException(status_code=413, detail="Request body is too large")
            body.extend(chunk)
        query = json.loads(body)
    except (ValueError, RecursionError, ClientDisconnect) as exc:
        raise HTTPException(status_code=422, detail="Expected a JSON request object") from exc
    if not isinstance(query, dict):
        raise HTTPException(status_code=422, detail="Expected a JSON request object")
    text = query.get("query")
    if not isinstance(text, str) or not text.strip():
        raise HTTPException(status_code=422, detail="Missing 'query' string field")
    if len(text) > _MAX_PROMPT_CHARS:
        raise HTTPException(status_code=422, detail="Query exceeds 4000 characters")
    retry_key = request.headers.get("idempotency-key")
    if retry_key is not None and not _IDEMPOTENCY_KEY.fullmatch(retry_key):
        raise HTTPException(status_code=422, detail="Invalid Idempotency-Key")

    unique_id = generate_unique_id()
    generated_id = unique_id
    mobile = query.get("client") == "android"
    if mobile:
        require_mobile_configuration()
    try:
        validated = ProcessQueryRequest.model_validate(query)
    except ValidationError as exc:
        locations = {
            str(part)
            for error in exc.errors()
            for part in error.get("loc", ())
        }
        if "language" in locations:
            detail = "Unsupported language"
        elif "attachments" in locations or query.get("attachments") is not None:
            detail = "Invalid attachments"
        elif "context" in locations or query.get("context") is not None:
            detail = "Invalid follow-up context"
        else:
            detail = "Invalid query request"
        raise HTTPException(status_code=422, detail=detail) from exc
    caller_label = getattr(request.state, "caller_label", "legacy")
    attachment_ids = list(validated.attachments or [])
    descriptors: list[dict] = []
    if attachment_ids:
        try:
            descriptors = await asyncio.to_thread(
                _resolve_attachments_sync, attachment_ids, caller_label
            )
        except media_utils.MediaValidationError as exc:
            raise APIError(exc.status_code, exc.detail, code=exc.code) from exc
        except redis.exceptions.RedisError as exc:
            raise APIError(
                503, "Media store unavailable", code="media_unavailable"
            ) from exc
    task = {"unique_id": unique_id, "message": validated.query, "source": "android" if mobile else "godot"}
    if authenticated:
        task["allow_diagnostics"] = True
    context = validated.context
    if context is not None:
        task["context"] = {"question": context.question, "answer": context.answer}
    if validated.session_id is not None:
        task["session_id"] = validated.session_id
    if validated.language is not None:
        task["language"] = validated.language
    if validated.speech is False:
        task["speech"] = False
    if descriptors:
        task["attachments"] = descriptors
    quick_check = (
        context is None
        and not descriptors
        and text.strip().casefold() in PET_CHECKS
    )
    if quick_check and (mobile or authenticated):
        queue = PET_CHECK_QUEUE
    elif mobile:
        queue = ANDROID_RESPONSE_QUEUE
    else:
        queue = DESKTOP_RESPONSE_QUEUE
    queue_limit = _queue_limit(queue)
    await _enforce_client_rate_limit(caller_label, queue)
    queued = time.time()
    task.update(queued_at=queued, deadline=queued + _RESPONSE_JOB_DEADLINE_S)
    payload = json.dumps(task)
    identity = [text, task["context"]] if context is not None else text
    legacy_identity = identity
    if validated.session_id is not None:
        identity = (
            [*identity, validated.session_id]
            if isinstance(identity, list)
            else [identity, validated.session_id]
        )
    if validated.language is not None:
        identity = (
            [*identity, validated.language]
            if isinstance(identity, list)
            else [identity, validated.language]
        )
    if validated.speech is False:
        identity = (
            [*identity, "speech", False]
            if isinstance(identity, list)
            else [identity, "speech", False]
        )
    if descriptors:
        identity = (
            [*identity, "attachments", attachment_ids]
            if isinstance(identity, list)
            else [identity, "attachments", attachment_ids]
        )
    digest = legacy_digest = ""
    if retry_key is not None:
        digest = sha256(json.dumps([task["source"], identity]).encode("ascii")).hexdigest()
        legacy_digest = sha256(json.dumps(legacy_identity).encode("ascii")).hexdigest()
    try:
        unique_id = await asyncio.to_thread(
            redis_client.eval, _QUEUE_IDEMPOTENT_QUERY, 4,
            f"{PET_SUBMISSION_KEY_PREFIX}:{retry_key}" if retry_key is not None else "", queue,
            f"{PET_STAGE_KEY_PREFIX}:{unique_id}" if mobile else "",
            f"{WORKER_READY_KEY_PREFIX}:{queue}",
            digest, payload, unique_id, _SUBMISSION_TTL_S, legacy_digest, queue_limit,
            caller_label, _CLIENT_QUEUE_LIMIT, _REQUEST_STAGE_TTL_S,
        )
    except redis.exceptions.RedisError as error:
        raise APIError(
            503,
            "Request queue is unavailable",
            code="queue_unavailable",
            headers=_admission_headers(
                retry_after=_ADMISSION_RETRY_AFTER_MIN_S,
                depth=0,
                limit=queue_limit,
            ),
        ) from error
    if unique_id == "offline":
        depth = await asyncio.to_thread(_queue_depth_sync, queue)
        retry_after = _adaptive_retry_after(depth, queue_limit)
        _raise_admission_error(
            503,
            "worker_offline",
            "Request worker unavailable",
            retry_after=retry_after,
            depth=depth,
            limit=queue_limit,
        )
    if unique_id in ("busy", "busy_client"):
        if unique_id == "busy_client" and _CLIENT_QUEUE_LIMIT > 0:
            depth = await asyncio.to_thread(
                _client_queue_depth_sync, queue, caller_label
            )
            limit = _CLIENT_QUEUE_LIMIT
        else:
            depth = await asyncio.to_thread(_queue_depth_sync, queue)
            limit = queue_limit
        retry_after = _adaptive_retry_after(depth, limit)
        _raise_admission_error(
            503,
            "queue_full",
            "Request queue is full",
            retry_after=retry_after,
            depth=depth,
            limit=limit,
        )
    if not unique_id:
        raise HTTPException(
            status_code=409, detail="Idempotency-Key already used for a different query"
        )
    if unique_id == generated_id:
        await _record_request_history(
            unique_id,
            source=task["source"],
            caller=caller_label,
            queue=queue,
            queued_at=queued,
        )
        await asyncio.to_thread(
            _append_request_event_sync,
            unique_id,
            "stage",
            stage="queued",
            source=task["source"],
            client=task["source"],
            caller=caller_label,
            queue=queue,
            queued_at=queued,
            updated_at=queued,
            cancelled=False,
        )
    return {"unique_id": unique_id}


@app.post(
    "/api/fetch_response",
    tags=["queries"],
    summary="Fetch a query response",
    response_model=FetchResponse,
    response_model_exclude_unset=True,
    responses=error_responses(401, 422, 503, 504),
)
async def get_result(
    body: FetchResponseRequest,
    request: Request,
    _: bool = Depends(require_pet_access),
) -> dict:
    return await poll_redis_for_key(body.unique_id, request=request)


_REQUEST_STAGES = _API_CONFIG.get("request_stages") or [
    "queued", "working", "checking_services", "checking_gpu",
    "generating", "ready", "failed", "cancelled",
]
_TTS_STAGES = _API_CONFIG.get("tts_stages") or [
    "tts_queued", "tts_generating", "tts_ready", "tts_failed", "tts_cancelled",
]


def _number(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def _normalize_tts_status(value: object) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    if value in ("queued", "generating", "ready", "failed", "cancelled"):
        return f"tts_{value}"
    return value


def _bounded_list_scan(list_key: str, request_id: str) -> tuple[int, int | None, bool]:
    """Return (depth, zero-based index, found) without unbounded LRANGE reads."""
    depth = int(redis_client.llen(list_key))
    items = redis_client.lrange(list_key, 0, _QUEUE_SCAN_LIMIT - 1)
    for index, item in enumerate(items):
        try:
            job = json.loads(item)
        except (TypeError, ValueError):
            continue
        if isinstance(job, dict) and str(job.get("unique_id")) == request_id:
            return depth, index, True
    return depth, None, False


def _read_request_state(request_id: str) -> dict | None:
    values = redis_client.mget([
        f"{REQUEST_STAGE_KEY_PREFIX}:{request_id}",
        f"{PET_STAGE_KEY_PREFIX}:{request_id}",
        f"{PET_RESULT_KEY_PREFIX}:{request_id}",
        f"{PET_RESPONSE_KEY_PREFIX}:{request_id}",
        f"{RESPONSE_KEY_PREFIX}:{request_id}",
        f"{PET_TTS_KEY_PREFIX}:{request_id}",
        f"{PET_TTS_REQUESTED_KEY_PREFIX}:{request_id}",
        f"{REQUEST_CANCEL_KEY_PREFIX}:{request_id}",
    ])
    (
        request_stage_raw, pet_stage, pet_result, pet_response, legacy_response,
        pet_tts, tts_requested, cancel_marker,
    ) = values
    stage_data = _decode_marker(request_stage_raw) if request_stage_raw else {}
    if not isinstance(stage_data, dict):
        stage_data = {}
    cancel_marker_present = cancel_marker is not None
    stage = stage_data.get("stage") if isinstance(stage_data.get("stage"), str) else None
    if not stage and isinstance(pet_stage, str) and pet_stage:
        stage = pet_stage
    if not stage and cancel_marker_present:
        stage = "cancelled"

    stage_cancelled = stage == "cancelled" or stage_data.get("cancelled") is True or cancel_marker_present
    result_available = any(value is not None for value in (pet_result, pet_response, legacy_response))
    result_status = "pending"
    if pet_result is not None:
        parsed = _decode_marker(pet_result)
        if parsed:
            if parsed.get("cancelled") is True:
                result_status = "cancelled"
            else:
                response_text = parsed.get("response")
                result_status = "ready" if isinstance(response_text, str) and response_text.strip() else "failed"
        else:
            result_status = "ready" if str(pet_result).strip() else "failed"
    elif pet_response is not None:
        text = pet_response if isinstance(pet_response, str) else str(pet_response)
        if text.strip():
            result_status = "ready"
        elif stage_cancelled:
            result_status = "cancelled"
        else:
            result_status = "failed"
    elif legacy_response is not None:
        text = legacy_response if isinstance(legacy_response, str) else str(legacy_response)
        result_status = "ready" if text.strip() else "failed"

    if result_status == "cancelled":
        stage = "cancelled"
        stage_cancelled = True
    elif stage_cancelled:
        stage = "cancelled"
    elif result_status == "ready":
        stage = "ready"
    elif result_status == "failed":
        stage = "failed"
    if not stage:
        if result_status != "pending":
            stage = result_status
        else:
            return None

    source = stage_data.get("source") or stage_data.get("client")
    if not isinstance(source, str) or not source:
        if pet_stage is not None or pet_result is not None:
            source = "android"
        elif pet_response is not None or legacy_response is not None:
            source = "godot"
        else:
            source = None
    queue_name = stage_data.get("queue") if isinstance(stage_data.get("queue"), str) else None
    queued_at = _number(stage_data.get("queued_at"))
    started_at = _number(stage_data.get("started_at"))
    updated_at = _number(stage_data.get("updated_at"))
    finished_at = _number(stage_data.get("finished_at"))
    elapsed_seconds = None
    start = queued_at if queued_at is not None else started_at
    if start is not None:
        end = finished_at if finished_at is not None else time.time()
        elapsed_seconds = round(max(0.0, end - start), 3)

    queue_position = None
    queue_depth = None
    in_flight = False
    if stage == "queued" and result_status != "ready":
        candidates = [queue_name] if queue_name else list(_RESPONSE_WORK_QUEUES)
        for candidate in candidates:
            if not candidate:
                continue
            depth, index, found = _bounded_list_scan(candidate, request_id)
            if found:
                queue_name = candidate
                queue_depth = depth
                queue_position = depth - index
                break
            if candidate == queue_name:
                queue_depth = depth
    if queue_name and stage not in ("ready", "failed", "cancelled"):
        if queue_depth is None:
            queue_depth = int(redis_client.llen(queue_name))
        if stage == "queued":
            in_flight = bool(_bounded_list_scan(f"{queue_name}:inflight", request_id)[2])
        else:
            in_flight = bool(_bounded_list_scan(f"{queue_name}:inflight", request_id)[2])
    elif stage not in ("queued", "ready", "failed", "cancelled"):
        for candidate in _RESPONSE_WORK_QUEUES:
            if _bounded_list_scan(f"{candidate}:inflight", request_id)[2]:
                queue_name = candidate
                in_flight = True
                break

    tts_status = _normalize_tts_status(stage_data.get("tts_status") or stage_data.get("tts_stage"))
    if pet_tts is not None:
        if pet_tts == "failed":
            tts_status = "tts_failed"
        else:
            tts_status = "tts_ready"
    elif tts_status is None:
        if tts_requested is not None:
            tts_status = "tts_queued"
        elif _bounded_list_scan(PET_TTS_QUEUE, request_id)[2] or _bounded_list_scan(
            f"{PET_TTS_QUEUE}:inflight", request_id
        )[2]:
            tts_status = "tts_queued"
    tts_updated_at = _number(stage_data.get("tts_updated_at"))
    cancelled = stage_cancelled or stage == "cancelled" or result_status == "cancelled"
    error = stage_data.get("error")
    if not isinstance(error, str) or not error:
        error = None
    caller = stage_data.get("caller")
    if not isinstance(caller, str) or not caller:
        caller = None
    language_meta = (
        stage_data.get("language")
        if isinstance(stage_data.get("language"), dict)
        else None
    )
    effective_language = stage_data.get("effective_language")
    if not isinstance(effective_language, str) or not effective_language:
        effective_language = (
            language_meta.get("target_language")
            if isinstance(language_meta, dict)
            else None
        )
        if not isinstance(effective_language, str) or not effective_language:
            effective_language = None
    card_meta = (
        stage_data.get("card") if isinstance(stage_data.get("card"), dict) else None
    )
    payload = {
        "request_id": request_id,
        "stage": stage,
        "source": source,
        "client": source,
        "caller": caller,
        "queue": queue_name,
        "queue_position": queue_position,
        "queue_depth": queue_depth,
        "in_flight": in_flight,
        "queued_at": queued_at,
        "started_at": started_at,
        "updated_at": updated_at,
        "finished_at": finished_at,
        "elapsed_seconds": elapsed_seconds,
        "result_available": result_available,
        "result_ready": result_status == "ready",
        "result_status": result_status,
        "tts_status": tts_status,
        "tts_stage": tts_status,
        "tts_updated_at": tts_updated_at,
        "tts": (
            {"status": tts_status, "updated_at": tts_updated_at}
            if tts_status is not None else None
        ),
        "cancelled": cancelled,
        "error": error,
        "effective_language": effective_language,
        "language": language_meta,
        "card": card_meta,
    }
    return payload


def _ttl_values() -> dict:
    return {
        "response_ttl_s": _RESPONSE_TTL_S,
        "request_stage_ttl_s": _REQUEST_STAGE_TTL_S,
        "request_cancel_ttl_s": _REQUEST_CANCEL_TTL_S,
        "pet_tts_ttl_s": _PET_TTS_TTL_S,
        "pet_tts_retry_cooldown_s": _PET_TTS_RETRY_COOLDOWN_S,
        "request_history_ttl_s": _REQUEST_HISTORY_TTL_S,
        "request_event_ttl_s": _REQUEST_EVENT_TTL_S,
        "media_attachment_ttl_s": _MEDIA_ATTACHMENT_TTL_S,
        "media_output_ttl_s": _MEDIA_OUTPUT_TTL_S,
    }


def _rate_limits_payload() -> dict:
    return {
        "per_client_per_minute": _CLIENT_RATE_LIMIT_PER_MINUTE,
        "requests_per_minute": _CLIENT_RATE_LIMIT_PER_MINUTE,
        "window_s": _CLIENT_RATE_WINDOW_S,
        "enabled": _CLIENT_RATE_LIMIT_PER_MINUTE > 0,
        "client_queue_limit": _CLIENT_QUEUE_LIMIT,
        "adaptive_retry_after": {
            "min_s": _ADMISSION_RETRY_AFTER_MIN_S,
            "max_s": _ADMISSION_RETRY_AFTER_MAX_S,
        },
        "headers": [
            "Retry-After",
            "X-Queue-Depth",
            "X-Queue-Limit",
            "X-RateLimit-Limit",
            "X-RateLimit-Remaining",
            "X-RateLimit-Reset",
        ],
    }


def _history_payload() -> dict:
    return {
        "enabled": True,
        "endpoint": "/api/requests",
        "ttl_s": _REQUEST_HISTORY_TTL_S,
        "max": _REQUEST_HISTORY_MAX,
        "max_entries": _REQUEST_HISTORY_MAX,
        "list_limit_max": _REQUEST_HISTORY_LIST_LIMIT_MAX,
        "limit_max": _REQUEST_HISTORY_LIST_LIMIT_MAX,
        "metadata_only": True,
        "newest_first": True,
    }


def _admission_payload() -> dict:
    return {
        "codes": dict(_ADMISSION_ERROR_CODES),
        "error_codes": dict(_ADMISSION_ERROR_CODES),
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
            "min_s": _ADMISSION_RETRY_AFTER_MIN_S,
            "max_s": _ADMISSION_RETRY_AFTER_MAX_S,
            "adaptive": True,
        },
    }


def _purge_payload() -> dict:
    return {
        "enabled": True,
        "delete_terminal_method": "DELETE",
        "delete_terminal_path": "/api/requests/{request_id}",
        "endpoints": [
            "DELETE /api/requests/{request_id}/purge",
            "POST /api/requests/{request_id}/purge",
        ],
        "status_codes": {"purged": 200, "invalid": 422, "unknown": 404, "unavailable": 503},
        "cleans": [
            "pet_result", "pet_response", "response", "request_stage", "pet_stage",
            "request_cancel", "pet_tts", "pet_tts_requested", "pet_tts_error",
            "request_history", "request_caller", "queues", "inflight", "pet_wav",
            "request_event", "request_event_seq", "api_media", "api_media_files",
        ],
    }


def _capabilities_values() -> tuple[dict, dict]:
    configured = _API_CONFIG.get("capabilities")
    caps: dict[str, object] = {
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
        "source_queues": True,
    }
    if isinstance(configured, dict):
        caps.update(configured)
    caps.setdefault("context_clients", ["android", "godot"])
    caps.setdefault("quick_check_clients", ["android", "godot"])
    limits = {
        "max_prompt_chars": _MAX_PROMPT_CHARS,
        "queue_limit": _QUEUE_LIMIT,
        "queue_limits": dict(_QUEUE_LIMITS),
        "query_body_max_bytes": _MAX_QUERY_BODY_BYTES,
        "followup_question_max_chars": _MAX_FOLLOWUP_QUESTION_CHARS,
        "followup_answer_max_chars": _MAX_FOLLOWUP_ANSWER_CHARS,
        "response_job_deadline_s": _RESPONSE_JOB_DEADLINE_S,
        "response_ttl_s": _RESPONSE_TTL_S,
        "request_stage_ttl_s": _REQUEST_STAGE_TTL_S,
        "request_cancel_ttl_s": _REQUEST_CANCEL_TTL_S,
        "pet_tts_ttl_s": _PET_TTS_TTL_S,
        "pet_tts_retry_cooldown_s": _PET_TTS_RETRY_COOLDOWN_S,
        "request_history_ttl_s": _REQUEST_HISTORY_TTL_S,
        "request_history_max": _REQUEST_HISTORY_MAX,
        "request_history_list_limit_max": _REQUEST_HISTORY_LIST_LIMIT_MAX,
        "request_event_max": _REQUEST_EVENT_MAX,
        "request_event_ttl_s": _REQUEST_EVENT_TTL_S,
        "stream_heartbeat_s": _STREAM_HEARTBEAT_S,
        "stream_max_wait_s": _STREAM_MAX_WAIT_S,
        "client_rate_limit_per_minute": _CLIENT_RATE_LIMIT_PER_MINUTE,
        "client_rate_window_s": _CLIENT_RATE_WINDOW_S,
        "client_queue_limit": _CLIENT_QUEUE_LIMIT,
        "admission_retry_after_min_s": _ADMISSION_RETRY_AFTER_MIN_S,
        "admission_retry_after_max_s": _ADMISSION_RETRY_AFTER_MAX_S,
        "client_response_wait_max_s": _LIMITS["client_response_wait_max_s"],
        "api_response_max_wait_s": _LIMITS["api_response_max_wait_s"],
        "admin_deadletter_sample_default": _ADMIN_DEADLETTER_SAMPLE_DEFAULT,
        "admin_deadletter_sample_max": _ADMIN_DEADLETTER_SAMPLE_MAX,
        "admin_deadletter_action_default": _ADMIN_DEADLETTER_ACTION_DEFAULT,
        "admin_deadletter_action_max": _ADMIN_DEADLETTER_ACTION_MAX,
        "media_max_bytes": _MEDIA_MAX_BYTES,
        "media_max_dimension": _MEDIA_MAX_DIMENSION,
        "media_max_request_attachments": _MEDIA_MAX_REQUEST_ATTACHMENTS,
        "media_attachment_ttl_s": _MEDIA_ATTACHMENT_TTL_S,
        "media_attachment_max_per_caller": _MEDIA_ATTACHMENT_MAX_PER_CALLER,
        "media_output_ttl_s": _MEDIA_OUTPUT_TTL_S,
    }
    return caps, limits


def _capabilities_payload() -> dict:
    caps, limits = _capabilities_values()
    version = _runtime_version()
    providers = sorted((_TTS_CONFIG.get("providers") or {}).keys())
    return {
        "api_version": version,
        "version": version,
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
            "enabled": bool(caps.get("streaming", True)),
            "transport": "sse" if caps.get("streaming", True) else None,
            "endpoint": "/api/requests/{request_id}/events",
            "aliases": ["/api/v1/requests/{request_id}/events"],
            "events": list(_STREAM_EVENTS),
            "heartbeat_s": _STREAM_HEARTBEAT_S,
            "max_wait_s": _STREAM_MAX_WAIT_S,
            "reconnect": {"last_event_id": True, "since_query": True},
            "content_type": "text/event-stream",
        },
        "ttls": _ttl_values(),
        "error_codes": dict(_ADMISSION_ERROR_CODES),
        "clients": {
            "scoped_tokens": True,
            "named_token_count": len(_effective_client_tokens()),
            "default_caller_labels": list(_CALLER_LABELS),
        },
        "request_cancel": bool(caps.get("request_cancel", True)),
        "unified_stages": bool(caps.get("unified_stages", True)),
        "streaming": bool(caps.get("streaming", True)),
        "tts_on_demand": bool(caps.get("tts_on_demand", True)),
        "request_history": bool(caps.get("request_history", True)),
        "admission_feedback": bool(caps.get("admission_feedback", True)),
        "scoped_clients": bool(caps.get("scoped_clients", True)),
        "language_preferences": bool(caps.get("language_preferences", True)),
        "translation": bool(caps.get("translation", True)),
        "links": bool(caps.get("links", True)),
        "attachments": bool(caps.get("attachments", True)),
        "media_input": bool(caps.get("media_input", True)),
        "media_output": bool(caps.get("media_output", True)),
        "desktop_followup_context": bool(caps.get("desktop_followup_context", True)),
        "desktop_quick_checks": bool(caps.get("desktop_quick_checks", True)),
        "source_queues": bool(caps.get("source_queues", True)),
        "queue_sources": dict(_QUEUE_SOURCES),
        "context_clients": list(caps.get("context_clients") or ["android", "godot"]),
        "quick_check_clients": list(
            caps.get("quick_check_clients") or ["android", "godot"]
        ),
        "pet_checks": [dict(check) for check in CONTRACT.get("pet_checks") or []],
        "languages": {
            "default": _LANGUAGES_DEFAULT,
            "catalog": [dict(entry) for entry in _LANGUAGE_CATALOG],
        },
        "max_prompt_chars": _MAX_PROMPT_CHARS,
        "queue_limit": _QUEUE_LIMIT,
        "queue_limits": dict(_QUEUE_LIMITS),
        "models": {
            "tts": providers,
            "default_tts_provider": str(_TTS_CONFIG.get("default_provider") or "kokoro"),
        },
        "stages": {"request": list(_REQUEST_STAGES), "tts": list(_TTS_STAGES)},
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
    }


def _decode_lua_text(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return "" if value is None else str(value)


@app.get(
    "/api/version",
    tags=["system"],
    summary="Get API version and build metadata",
    response_model=VersionResponse,
)
@app.get(
    "/api/v1/version",
    tags=["system"],
    summary="Get API version and build metadata (v1 alias)",
    response_model=VersionResponse,
)
async def version() -> VersionResponse:
    """Return version, git SHA, contract schema, and advertised features."""
    caps, limits = _capabilities_values()
    version_value = _runtime_version()
    return {
        "name": "DORF API",
        "api_version": version_value,
        "version": version_value,
        "git_sha": _runtime_git_sha(),
        "contract_schema_version": CONTRACT["schema_version"],
        "schema_version": CONTRACT["schema_version"],
        "capabilities": caps,
        "features": caps,
        "limits": limits,
        "admission": _admission_payload(),
        "rate_limits": _rate_limits_payload(),
        "history": _history_payload(),
        "media": _media_payload(),
        "uptime_seconds": round(time.monotonic() - _PROCESS_START_MONOTONIC, 3),
        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }


@app.get(
    "/api/capabilities",
    tags=["system"],
    summary="List API capabilities and limits",
    response_model=CapabilitiesResponse,
)
@app.get(
    "/api/v1/capabilities",
    tags=["system"],
    summary="List API capabilities and limits (v1 alias)",
    response_model=CapabilitiesResponse,
)
async def capabilities() -> CapabilitiesResponse:
    """Advertise feature flags and limits so clients can gate new behavior."""
    return _capabilities_payload()


@app.get(
    "/api/requests",
    tags=["requests"],
    summary="List recent request metadata, newest first",
    response_model=RequestHistoryResponse,
    responses=error_responses(401, 403, 422, 503),
)
async def list_requests(
    limit: int = Query(
        default=20,
        ge=1,
        le=_REQUEST_HISTORY_LIST_LIMIT_MAX,
        description="Maximum number of recent request metadata entries to return.",
    ),
    _: bool = Depends(require_pet_access),
) -> RequestHistoryResponse:
    """Return bounded metadata for recent accepted requests.

    Entries never include prompt, follow-up context, or answer text. Live stage,
    result, and TTS state is merged from the request's current Redis keys. Recent
    requests are ordered newest first and bounded by the contract history limit.
    """
    try:
        entries = await asyncio.to_thread(_list_request_history_sync, limit)
    except redis.exceptions.RedisError as exc:
        raise HTTPException(status_code=503, detail="Response store unavailable") from exc
    return {
        "requests": entries,
        "count": len(entries),
        "limit": limit,
        "max_limit": _REQUEST_HISTORY_LIST_LIMIT_MAX,
        "newest_first": True,
    }


@app.get(
    "/api/requests/{request_id}",
    tags=["requests"],
    summary="Get unified request stage, timing, queue position, and TTS state",
    response_model=RequestStateResponse,
    responses=error_responses(401, 403, 404, 422, 503),
)
async def unified_request_status(
    request_id: str = PathParam(
        ...,
        pattern=_ID_PATTERN,
        description="Request identifier returned by POST /api/process_query.",
    ),
    _: bool = Depends(require_pet_access),
) -> RequestStateResponse:
    if not _IDEMPOTENCY_KEY.fullmatch(request_id):
        raise HTTPException(status_code=422, detail="Invalid request ID")
    try:
        state = await asyncio.to_thread(_read_request_state, request_id)
    except redis.exceptions.RedisError as exc:
        raise HTTPException(status_code=503, detail="Response store unavailable") from exc
    if state is None:
        raise HTTPException(status_code=404, detail="Request expired or unknown")
    return state


@app.get(
    "/api/requests/{request_id}/events",
    tags=["requests"],
    summary="Stream request stage, text, TTS, and error events (SSE)",
    responses={
        200: {
            "description": "Server-sent event stream.",
            "content": {"text/event-stream": {"schema": {"type": "string"}}},
        },
        **error_responses(401, 403, 404, 422, 503),
    },
)
@app.get(
    "/api/v1/requests/{request_id}/events",
    tags=["requests"],
    summary="Stream request events (v1 alias, SSE)",
    include_in_schema=False,
)
async def request_events(
    request: Request,
    request_id: str = PathParam(
        ...,
        pattern=_ID_PATTERN,
        description="Request identifier returned by POST /api/process_query.",
    ),
    since: int = Query(
        default=0,
        ge=0,
        description="Return events with an ID greater than this cursor.",
    ),
    _: bool = Depends(require_pet_access),
):
    """Stream ``stage``, ``text_delta``, ``text_final``, ``tts_ready``/``error``.

    Reconnect with ``Last-Event-ID`` or ``?since=``. The stream ends at a
    terminal reply/failure/cancellation (after pending TTS completes), emits
    heartbeat comments while waiting, and is bounded by ``STREAM_MAX_WAIT_S``.
    """
    if not _IDEMPOTENCY_KEY.fullmatch(request_id):
        raise HTTPException(status_code=422, detail="Invalid request ID")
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
    try:
        state = await asyncio.to_thread(_read_request_state, request_id)
    except redis.exceptions.RedisError as exc:
        raise HTTPException(status_code=503, detail="Response store unavailable") from exc
    if state is None:
        raise HTTPException(status_code=404, detail="Request expired or unknown")
    return StreamingResponse(
        _sse_event_stream(request_id, request, cursor),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


async def _cancel_request_impl(
    request_id: str, *, purge_terminal: bool = False
) -> CancelRequestResponse | PurgeRequestResponse:
    if not _IDEMPOTENCY_KEY.fullmatch(request_id):
        raise HTTPException(status_code=422, detail="Invalid request ID")
    now = time.time()
    marker_payload = json.dumps({
        "request_id": request_id,
        "cancelled_at": now,
        "reason": "user_cancelled",
    })
    mobile_result = json.dumps({"response": "", "cancelled": True, "speech_on_demand": True})
    keys = [
        f"{REQUEST_STAGE_KEY_PREFIX}:{request_id}",
        f"{PET_STAGE_KEY_PREFIX}:{request_id}",
        f"{PET_RESULT_KEY_PREFIX}:{request_id}",
        f"{PET_RESPONSE_KEY_PREFIX}:{request_id}",
        f"{RESPONSE_KEY_PREFIX}:{request_id}",
        f"{REQUEST_CANCEL_KEY_PREFIX}:{request_id}",
        f"{PET_TTS_REQUESTED_KEY_PREFIX}:{request_id}",
        *_REQUEST_SCAN_QUEUES,
        *(f"{queue}:inflight" for queue in _REQUEST_SCAN_QUEUES),
    ]
    arguments = [
        request_id,
        str(now),
        str(_REQUEST_CANCEL_TTL_S),
        str(_REQUEST_STAGE_TTL_S),
        str(_RESPONSE_TTL_S),
        marker_payload,
        mobile_result,
        "",
        str(_QUEUE_SCAN_LIMIT),
        str(len(_REQUEST_SCAN_QUEUES)),
        *_REQUEST_SCAN_QUEUES,
    ]
    try:
        outcome = await asyncio.to_thread(
            redis_client.eval, _CANCEL_REQUEST, len(keys), *keys, *arguments
        )
    except redis.exceptions.RedisError as exc:
        raise HTTPException(status_code=503, detail="Request queue is unavailable") from exc
    if isinstance(outcome, (list, tuple)):
        status = _decode_lua_text(outcome[0]) if outcome else ""
        removed_queues_text = _decode_lua_text(outcome[1]) if len(outcome) > 1 else ""
        removed_inflight_text = _decode_lua_text(outcome[2]) if len(outcome) > 2 else ""
    else:
        status = _decode_lua_text(outcome)
        removed_queues_text = ""
        removed_inflight_text = ""
    if status == "unknown":
        raise HTTPException(status_code=404, detail="Request expired or unknown")
    if status in ("ready", "finished"):
        if purge_terminal:
            return await _purge_request_impl(request_id)
        raise HTTPException(status_code=409, detail="Request already completed or not cancellable")
    if status == "already_cancelled":
        return {
            "request_id": request_id,
            "status": "already_cancelled",
            "stage": "cancelled",
            "already_cancelled": True,
            "removed": False,
            "removed_queues": [],
            "removed_inflight": [],
        }
    if status != "cancelled":
        raise HTTPException(status_code=503, detail="Request cancellation unavailable")
    await _update_request_history_cancel(request_id, now)
    removed_queues = [item for item in removed_queues_text.split(",") if item]
    removed_inflight = [item for item in removed_inflight_text.split(",") if item]
    try:
        state = await asyncio.to_thread(_read_request_state, request_id)
    except redis.exceptions.RedisError:
        state = None
    cancel_fields = {
        "stage": "cancelled",
        "cancelled": True,
        "cancel_reason": "user_cancelled",
        "finished_at": now,
        "error": None,
    }
    if state is not None:
        for key in ("source", "client", "queue", "queued_at", "started_at", "tts_status"):
            if state.get(key) is not None:
                cancel_fields[key] = state[key]
    await asyncio.to_thread(
        _append_request_event_sync,
        request_id,
        "error",
        code="cancelled",
        message="Request cancelled",
    )
    await asyncio.to_thread(
        _append_request_event_sync, request_id, "stage", **cancel_fields
    )
    return {
        "request_id": request_id,
        "status": "accepted",
        "stage": "cancelled",
        "already_cancelled": False,
        "removed": bool(removed_queues or removed_inflight),
        "removed_queues": removed_queues,
        "removed_inflight": removed_inflight,
    }


@app.post(
    "/api/requests/{request_id}/cancel",
    status_code=202,
    tags=["requests"],
    summary="Cancel a pending request",
    response_model=CancelRequestResponse,
    responses=error_responses(401, 403, 404, 409, 422, 503),
)
async def cancel_request(
    request_id: str = PathParam(
        ...,
        pattern=_ID_PATTERN,
        description="Request identifier returned by POST /api/process_query.",
    ),
    _: bool = Depends(require_pet_access),
) -> CancelRequestResponse:
    """Atomically cancel queued/in-flight work without overwriting a ready result.

    The first cancellation returns HTTP 202. Repeating it returns HTTP 202 with
    ``status='already_cancelled'``. A ready or finished request returns HTTP 409;
    an unknown or expired ID returns HTTP 404.
    """
    return await _cancel_request_impl(request_id)


@app.delete(
    "/api/requests/{request_id}",
    status_code=202,
    tags=["requests"],
    summary="Cancel pending work or purge a completed request",
    response_model=CancelRequestResponse | PurgeRequestResponse,
    responses=error_responses(401, 403, 404, 409, 422, 503),
)
async def delete_request(
    response: Response,
    request_id: str = PathParam(
        ...,
        pattern=_ID_PATTERN,
        description="Request identifier returned by POST /api/process_query.",
    ),
    _: bool = Depends(require_pet_access),
):
    """Cancel pending/in-flight requests and purge completed ones.

    Pending or already-cancelled requests keep the R1 cancellation semantics
    (HTTP 202). Ready or failed terminal requests are purged and return HTTP 200
    with ``status='purged'``. Use ``/purge`` to explicitly purge any state.
    """
    result = await _cancel_request_impl(request_id, purge_terminal=True)
    if isinstance(result, PurgeRequestResponse):
        response.status_code = 200
    return result


@app.delete(
    "/api/requests/{request_id}/purge",
    tags=["requests"],
    summary="Purge a request and its stored result, stage, TTS, and history",
    response_model=PurgeRequestResponse,
    responses=error_responses(401, 403, 404, 422, 503),
)
@app.post(
    "/api/requests/{request_id}/purge",
    tags=["requests"],
    summary="Purge a request and its stored result, stage, TTS, and history",
    response_model=PurgeRequestResponse,
    responses=error_responses(401, 403, 404, 422, 503),
)
async def purge_request(
    request_id: str = PathParam(
        ...,
        pattern=_ID_PATTERN,
        description="Request identifier returned by POST /api/process_query.",
    ),
    _: bool = Depends(require_pet_access),
) -> PurgeRequestResponse:
    """Remove all stored state for one request, including its pet WAV file."""
    return await _purge_request_impl(request_id)


@app.post(
    "/api/pet/requests/{request_id}/cancel",
    status_code=202,
    tags=["requests", "mobile"],
    summary="Cancel a pending mobile request",
    response_model=CancelRequestResponse,
    responses=error_responses(401, 403, 404, 409, 422, 503),
)
async def cancel_pet_request(
    request_id: str = PathParam(
        ...,
        pattern=_ID_PATTERN,
        description="Request identifier returned by POST /api/process_query.",
    ),
    _: None = Depends(require_mobile_access),
) -> CancelRequestResponse:
    """Mobile-path alias with the same auth rules as mobile request status/speech."""
    return await _cancel_request_impl(request_id)


@app.get(
    "/api/pet/requests/{request_id}",
    tags=["mobile"],
    summary="Get a mobile request stage",
    response_model=RequestStatusResponse,
    responses=error_responses(401, 403, 404, 422, 503),
)
async def request_status(
    request_id: str = PathParam(
        ...,
        pattern=_ID_PATTERN,
        description="Request identifier returned by POST /api/process_query.",
    ),
    _: None = Depends(require_mobile_access),
) -> RequestStatusResponse:
    if not _IDEMPOTENCY_KEY.fullmatch(request_id):
        raise HTTPException(status_code=422, detail="Invalid request ID")
    try:
        result, stage, rich_stage = await asyncio.to_thread(
            redis_client.mget,
            [
                f"{PET_RESULT_KEY_PREFIX}:{request_id}",
                f"{PET_STAGE_KEY_PREFIX}:{request_id}",
                f"{REQUEST_STAGE_KEY_PREFIX}:{request_id}",
            ],
        )
    except redis.exceptions.RedisError as exc:
        raise HTTPException(status_code=503, detail="Response store unavailable") from exc
    if result is not None:
        try:
            data = json.loads(result)
        except (TypeError, ValueError):
            data = {}
        if isinstance(data, dict) and data.get("cancelled") is True:
            return {"stage": "cancelled"}
        response_text = data.get("response", "") if isinstance(data, dict) else ""
        return {"stage": "ready" if isinstance(response_text, str) and response_text.strip() else "failed"}
    if stage is not None:
        return {"stage": stage}
    if rich_stage is not None:
        parsed = _decode_marker(rich_stage)
        rich_value = parsed.get("stage") if isinstance(parsed, dict) else None
        if isinstance(rich_value, str) and rich_value:
            return {"stage": rich_value}
    raise HTTPException(status_code=404, detail="Request expired or unknown")


_REQUEST_SPEECH = f"""
local mobile_raw = redis.call('GET', KEYS[1])
local text = nil
if mobile_raw then
    local ok, decoded = pcall(cjson.decode, mobile_raw)
    if ok and type(decoded) == 'table' and type(decoded.response) == 'string' then
        text = decoded.response
    end
else
    local desktop_raw = redis.call('GET', KEYS[5])
    if desktop_raw then
        local ok, decoded = pcall(cjson.decode, desktop_raw)
        if ok and type(decoded) == 'table' and type(decoded.response) == 'string' then
            text = decoded.response
        else
            text = desktop_raw
        end
    end
end
if not text or not string.find(text, '%S') then return 0 end
local cached = redis.call('GET', KEYS[2])
if cached then
    -- Recheck the value atomically. A concurrent Replay may already have
    -- queued a replacement or a worker may have published a fresh WAV.
    local generation = redis.call('GET', KEYS[3]) or ''
    if cached ~= ARGV[3] or generation ~= ARGV[4] then return 1 end
    if cached == 'failed' and redis.call('TTL', KEYS[2]) > {_PET_TTS_TTL_S} - {_PET_TTS_RETRY_COOLDOWN_S} then return -1 end
    redis.call('DEL', KEYS[2], KEYS[3])
end
if redis.call('SET', KEYS[3], ARGV[5], 'EX', {_PET_TTS_TTL_S}, 'NX') then
    local stage_key = '{REQUEST_STAGE_KEY_PREFIX}:' .. ARGV[1]
    local stage_raw = redis.call('GET', stage_key)
    local speech_language = ''
    if stage_raw then
        local ok, stage = pcall(cjson.decode, stage_raw)
        if ok and type(stage) == 'table' then
            local lang = nil
            if type(stage['language']) == 'table' then
                lang = stage['language']['speech_language']
                if (not lang or lang == '') then
                    local target = stage['language']['target_language']
                    if type(target) == 'string' and target ~= 'auto' and target ~= 'en' and not string.match(target, '^en%-') then
                        lang = target
                    end
                end
            end
            if (not lang or lang == '') then
                local eff = stage['effective_language']
                if type(eff) == 'string' and eff ~= '' and eff ~= 'auto' and eff ~= 'en' and not string.match(eff, '^en%-') then
                    lang = eff
                end
            end
            if type(lang) == 'string' and lang ~= '' and lang ~= 'auto' then
                speech_language = lang
            end
        end
    end
    local job = {{unique_id=ARGV[1], response=text, expires_at=tonumber(ARGV[2]), attempt=ARGV[5]}}
    if speech_language ~= '' then job['language'] = speech_language end
    redis.call('LPUSH', KEYS[4], cjson.encode(job))
    if stage_raw then
        local ok, stage = pcall(cjson.decode, stage_raw)
        if ok and type(stage) == 'table' then
            local now = redis.call('TIME')
            local stamp = tonumber(now[1]) + tonumber(now[2]) / 1000000
            stage['tts_status'] = 'tts_queued'
            stage['tts_stage'] = 'tts_queued'
            stage['tts_updated_at'] = stamp
            stage['updated_at'] = stamp
            redis.call('SET', stage_key, cjson.encode(stage), 'EX', {_REQUEST_STAGE_TTL_S})
        end
    end
end
return 1
"""

_CANCEL_REQUEST = """
local uid = ARGV[1]
local now = tonumber(ARGV[2])
local cancel_ttl = tonumber(ARGV[3])
local stage_ttl = tonumber(ARGV[4])
local result_ttl = tonumber(ARGV[5])
local marker = ARGV[6]
local mobile_result = ARGV[7]
local desktop_result = ARGV[8]
local scan_limit = tonumber(ARGV[9])
local queue_count = tonumber(ARGV[10])
local tts_queue_name = ARGV[10 + queue_count]

local function decode(value)
    if not value or value == false then return nil end
    local ok, parsed = pcall(cjson.decode, value)
    if ok and type(parsed) == 'table' then return parsed end
    return nil
end

local raw_stage = redis.call('GET', KEYS[1])
local stage = decode(raw_stage)
local pet_stage = redis.call('GET', KEYS[2])
if pet_stage == false then pet_stage = nil end
local marker_exists = redis.call('EXISTS', KEYS[6]) == 1
if (stage and (stage.stage == 'cancelled' or stage.cancelled == true))
    or pet_stage == 'cancelled' or marker_exists then
    return {'already_cancelled', '', ''}
end

local ready_key = ''
for i = 3, 5 do
    if redis.call('EXISTS', KEYS[i]) == 1 then
        ready_key = KEYS[i]
        break
    end
end
if ready_key ~= '' then
    local decoded = decode(redis.call('GET', ready_key))
    if ready_key == KEYS[3] and decoded and decoded.cancelled == true then
        return {'already_cancelled', '', ''}
    end
    if stage and (stage.stage == 'ready' or stage.stage == 'failed') then
        return {'finished', stage.stage, ''}
    end
    return {'ready', ready_key, ''}
end
if stage and (stage.stage == 'ready' or stage.stage == 'failed') then
    return {'finished', stage.stage, ''}
end
if pet_stage == 'ready' or pet_stage == 'failed' then
    return {'finished', pet_stage, ''}
end

local removed_queued = {}
local removed_inflight = {}
local found_source = nil
local function scan_remove(list_key, label, destination)
    if not list_key or list_key == '' then return false end
    local items = redis.call('LRANGE', list_key, 0, scan_limit - 1)
    for _, item in ipairs(items) do
        local job = decode(item)
        if job and tostring(job.unique_id) == uid then
            if not found_source and job.source then found_source = tostring(job.source) end
            if redis.call('LREM', list_key, 0, item) > 0 then
                table.insert(destination, label)
                return true
            end
        end
    end
    return false
end

for i = 1, queue_count do
    local queue_name = ARGV[10 + i]
    scan_remove(KEYS[7 + i], queue_name, removed_queued)
    scan_remove(KEYS[7 + queue_count + i], queue_name .. ':inflight', removed_inflight)
end

local any_removed = #removed_queued > 0 or #removed_inflight > 0
if not stage and not pet_stage and not any_removed then
    return {'unknown', '', ''}
end

local source = (stage and stage.source) or found_source
local mobile = source == 'android' or (not source and pet_stage ~= nil)
if not stage then
    stage = { request_id = uid, queued_at = now }
end
local removed_tts = false
for _, label in ipairs(removed_queued) do
    if label == tts_queue_name then removed_tts = true end
end
for _, label in ipairs(removed_inflight) do
    if label == tts_queue_name .. ':inflight' then removed_tts = true end
end
stage.request_id = uid
stage.stage = 'cancelled'
stage.cancelled = true
if not stage.source then
    stage.source = source or (mobile and 'android' or 'godot')
end
stage.client = stage.source
if not stage.queued_at then stage.queued_at = now end
stage.updated_at = now
stage.finished_at = now
stage.cancelled_at = now
stage.cancel_reason = 'user_cancelled'
stage.queue_position = nil
stage.queue_depth = nil
if stage.error ~= nil and stage.error ~= cjson.null and stage.error ~= '' then stage.error = nil end
if removed_tts or (stage.tts_status and stage.tts_status ~= 'tts_ready') then
    stage.tts_status = 'tts_cancelled'
    stage.tts_stage = 'tts_cancelled'
    stage.tts_updated_at = now
end
redis.call('SET', KEYS[1], cjson.encode(stage), 'EX', stage_ttl)
redis.call('SET', KEYS[2], 'cancelled', 'EX', stage_ttl)
redis.call('SET', KEYS[6], marker, 'EX', cancel_ttl)
if removed_tts then redis.call('DEL', KEYS[7]) end
if mobile then
    redis.call('SET', KEYS[3], mobile_result, 'EX', result_ttl)
else
    redis.call('SET', KEYS[4], desktop_result, 'EX', result_ttl)
end
return {
    'cancelled',
    table.concat(removed_queued, ','),
    table.concat(removed_inflight, ','),
}
"""

_PURGE_REQUEST = """
local uid = ARGV[1]
local scan_limit = tonumber(ARGV[2])
local queue_count = tonumber(ARGV[3])

local function decode(value)
    if not value or value == false then return nil end
    local ok, parsed = pcall(cjson.decode, value)
    if ok and type(parsed) == 'table' then return parsed end
    return nil
end

local removed_queued = {}
local removed_inflight = {}
local function scan_remove(list_key, label, destination)
    if not list_key or list_key == '' then return false end
    local items = redis.call('LRANGE', list_key, 0, scan_limit - 1)
    for _, item in ipairs(items) do
        local job = decode(item)
        if job and tostring(job.unique_id) == uid then
            if redis.call('LREM', list_key, 0, item) > 0 then
                table.insert(destination, label)
                return true
            end
        end
    end
    return false
end

for i = 1, queue_count do
    local queue_name = ARGV[3 + i]
    scan_remove(KEYS[12 + i], queue_name, removed_queued)
    scan_remove(KEYS[12 + queue_count + i], queue_name .. ':inflight', removed_inflight)
end

local exists = false
for i = 1, 11 do
    if redis.call('EXISTS', KEYS[i]) == 1 then exists = true end
end
if redis.call('ZSCORE', KEYS[12], uid) then exists = true end
if not exists and #removed_queued == 0 and #removed_inflight == 0 then
    return {'unknown', '', '', '0', ''}
end

local pet_tts = redis.call('GET', KEYS[6])
if pet_tts == false then pet_tts = '' end

local deleted = 0
for i = 1, 11 do
    deleted = deleted + redis.call('DEL', KEYS[i])
end
redis.call('ZREM', KEYS[12], uid)
return {
    'purged',
    table.concat(removed_queued, ','),
    table.concat(removed_inflight, ','),
    tostring(deleted),
    pet_tts,
}
"""


def _pet_audio_directory() -> Path:
    return Path(os.getenv("AUDIO_OUTPUT_DIR", "output")).resolve() / "pet-speech"


def _safe_pet_audio_files(request_id: str, stored_value: object) -> list[Path]:
    if not _IDEMPOTENCY_KEY.fullmatch(request_id):
        return []
    directory = _pet_audio_directory()
    try:
        if directory.is_symlink():
            return []
    except OSError:
        return []
    candidates = [directory / f"pet_{request_id}.wav"]
    if isinstance(stored_value, str) and stored_value and stored_value != "failed":
        try:
            candidate = Path(stored_value)
            if not candidate.is_absolute():
                candidate = Path.cwd() / candidate
            resolved = candidate.resolve(strict=False)
            if resolved.parent == directory:
                candidates.append(resolved)
        except OSError:
            pass
    files: list[Path] = []
    seen: set[str] = set()
    for path in candidates:
        try:
            if path.is_symlink():
                continue
            metadata = path.stat(follow_symlinks=False)
            if not S_ISREG(metadata.st_mode):
                continue
            if path.parent.resolve() != directory:
                continue
            key = str(path)
            if key in seen:
                continue
            seen.add(key)
            files.append(path)
        except OSError:
            continue
    return files


def _delete_pet_audio_files(request_id: str, stored_value: object) -> int:
    removed = 0
    for path in _safe_pet_audio_files(request_id, stored_value):
        try:
            path.unlink(missing_ok=True)
            removed += 1
        except OSError:
            logger.warning(
                "request_purge.wav_unlink_failed request_id=%s", request_id, exc_info=True
            )
    return removed


async def _purge_request_impl(request_id: str) -> PurgeRequestResponse:
    if not _IDEMPOTENCY_KEY.fullmatch(request_id):
        raise HTTPException(status_code=422, detail="Invalid request ID")
    result_media_ids: list[str] = []
    try:
        result_raws = await asyncio.to_thread(
            redis_client.mget,
            [
                f"{PET_RESULT_KEY_PREFIX}:{request_id}",
                f"{PET_RESPONSE_KEY_PREFIX}:{request_id}",
                f"{RESPONSE_KEY_PREFIX}:{request_id}",
            ],
        )
    except redis.exceptions.RedisError:
        result_raws = []
    for raw in result_raws or []:
        parsed = _decode_marker(raw) if isinstance(raw, str) else {}
        media_items = parsed.get("media") if isinstance(parsed, dict) else None
        if not isinstance(media_items, list):
            continue
        for item in media_items:
            if not isinstance(item, dict):
                continue
            media_id = item.get("id")
            if isinstance(media_id, str) and _MEDIA_ID_RE.fullmatch(media_id):
                result_media_ids.append(media_id)
    keys = [
        f"{REQUEST_STAGE_KEY_PREFIX}:{request_id}",
        f"{PET_STAGE_KEY_PREFIX}:{request_id}",
        f"{PET_RESULT_KEY_PREFIX}:{request_id}",
        f"{PET_RESPONSE_KEY_PREFIX}:{request_id}",
        f"{RESPONSE_KEY_PREFIX}:{request_id}",
        f"{PET_TTS_KEY_PREFIX}:{request_id}",
        f"{PET_TTS_REQUESTED_KEY_PREFIX}:{request_id}",
        f"{PET_TTS_ERROR_KEY_PREFIX}:{request_id}",
        f"{REQUEST_CANCEL_KEY_PREFIX}:{request_id}",
        f"{REQUEST_HISTORY_KEY_PREFIX}:{request_id}",
        f"{REQUEST_CALLER_KEY_PREFIX}:{request_id}",
        REQUEST_HISTORY_INDEX_KEY,
        *_REQUEST_SCAN_QUEUES,
        *(f"{queue}:inflight" for queue in _REQUEST_SCAN_QUEUES),
    ]
    arguments = [
        request_id,
        str(_QUEUE_SCAN_LIMIT),
        str(len(_REQUEST_SCAN_QUEUES)),
        *_REQUEST_SCAN_QUEUES,
    ]
    try:
        outcome = await asyncio.to_thread(
            redis_client.eval, _PURGE_REQUEST, len(keys), *keys, *arguments
        )
    except redis.exceptions.RedisError as exc:
        raise APIError(
            503,
            "Request queue is unavailable",
            code="queue_unavailable",
            headers=_admission_headers(
                retry_after=_ADMISSION_RETRY_AFTER_MIN_S,
                depth=0,
                limit=_QUEUE_LIMIT,
            ),
        ) from exc
    if isinstance(outcome, (list, tuple)):
        status = _decode_lua_text(outcome[0]) if outcome else ""
        removed_queues_text = _decode_lua_text(outcome[1]) if len(outcome) > 1 else ""
        removed_inflight_text = _decode_lua_text(outcome[2]) if len(outcome) > 2 else ""
        deleted_text = _decode_lua_text(outcome[3]) if len(outcome) > 3 else "0"
        pet_tts_value = outcome[4] if len(outcome) > 4 else ""
    else:
        status = _decode_lua_text(outcome)
        removed_queues_text = ""
        removed_inflight_text = ""
        deleted_text = "0"
        pet_tts_value = ""
    if status == "unknown":
        raise HTTPException(status_code=404, detail="Request expired or unknown")
    if status != "purged":
        raise HTTPException(status_code=503, detail="Request purge unavailable")
    try:
        deleted_keys = int(deleted_text)
    except (TypeError, ValueError):
        deleted_keys = 0
    removed_files = await asyncio.to_thread(
        _delete_pet_audio_files, request_id, pet_tts_value
    )
    removed_media_keys = 0
    try:
        removed_media_keys, removed_media_files = await asyncio.to_thread(
            _cleanup_request_media_sync, request_id, result_media_ids
        )
        removed_files += removed_media_files
    except Exception:
        logger.warning(
            "request_purge.media_cleanup_failed request_id=%s", request_id
        )
    try:
        await asyncio.to_thread(
            redis_client.delete,
            f"{REQUEST_EVENT_KEY_PREFIX}:{request_id}",
            f"{REQUEST_EVENT_SEQ_KEY_PREFIX}:{request_id}",
        )
    except redis.exceptions.RedisError:
        logger.warning(
            "request_purge.event_cleanup_failed request_id=%s", request_id
        )
    return PurgeRequestResponse(
        request_id=request_id,
        status="purged",
        removed=True,
        removed_queues=[item for item in removed_queues_text.split(",") if item],
        removed_inflight=[item for item in removed_inflight_text.split(",") if item],
        removed_keys=deleted_keys + removed_media_keys,
        removed_files=removed_files,
    )


def _valid_wav(path: Path) -> bool:
    try:
        if not path.is_file():
            return False
        with wave.open(str(path)) as wav:
            frames = wav.getnframes()
            if not frames:
                return False
            wav.setpos(frames - 1)
            return len(wav.readframes(1)) == wav.getsampwidth() * wav.getnchannels()
    except (EOFError, OSError, wave.Error):
        return False


@app.post(
    "/api/pet/requests/{request_id}/speech",
    status_code=202,
    tags=["mobile"],
    summary="Schedule speech for a saved reply",
    response_model=SpeechRequestResponse,
    responses=error_responses(401, 403, 404, 422, 429, 503),
)
async def request_speech(
    request_id: str = PathParam(
        ...,
        pattern=_ID_PATTERN,
        description="Request identifier returned by POST /api/process_query.",
    ),
    _: bool = Depends(require_pet_access),
) -> SpeechRequestResponse:
    if not _IDEMPOTENCY_KEY.fullmatch(request_id):
        raise HTTPException(status_code=422, detail="Invalid request ID")
    key = f"{PET_TTS_KEY_PREFIX}:{request_id}"
    try:
        marker = f"{PET_TTS_REQUESTED_KEY_PREFIX}:{request_id}"
        cached, generation = await asyncio.to_thread(redis_client.mget, [key, marker])
        stale = ""
        if cached and (cached == "failed" or not await asyncio.to_thread(_valid_wav, Path(cached))):
            stale = cached
        available = await asyncio.to_thread(
            redis_client.eval, _REQUEST_SPEECH, 5, f"{PET_RESULT_KEY_PREFIX}:{request_id}", key,
            marker, PET_TTS_QUEUE, f"{PET_RESPONSE_KEY_PREFIX}:{request_id}",
            request_id, int(time.time()) + _PET_TTS_TTL_S,
            stale, generation or "", uuid.uuid4().hex,
        )
    except redis.exceptions.RedisError as exc:
        raise HTTPException(status_code=503, detail="Speech queue unavailable") from exc
    if available == -1:
        raise HTTPException(status_code=429, detail="Speech retry cooling down", headers={"Retry-After": "15"})
    if not available:
        raise HTTPException(status_code=404, detail="No saved reply")
    return {"status": "accepted"}


def _tts_voices_payload() -> dict:
    providers = {}
    configured = _TTS_CONFIG.get("providers")
    if isinstance(configured, dict):
        for name, info in configured.items():
            if not isinstance(info, dict):
                continue
            entry = dict(info)
            entry.setdefault("label", name)
            providers[name] = entry
    return {
        "default_provider": str(_TTS_CONFIG.get("default_provider") or "kokoro"),
        "providers": providers,
    }


@app.get(
    "/api/tts/voices",
    tags=["tts"],
    summary="List TTS providers, capabilities, and voices",
    response_model=TtsVoicesResponse,
    responses=error_responses(401, 403, 503),
)
async def get_tts_voices(_: bool = Depends(require_pet_access)) -> TtsVoicesResponse:
    """Return provider capabilities and voice metadata from the shared contract.

    Uses the same authentication as /api/tts/{unique_id}; legacy local mode
    without DORF_API_TOKEN or Tailscale login remains open.
    """
    return _tts_voices_payload()


@app.get(
    "/api/tts/{unique_id}",
    tags=["tts"],
    summary="Download synthesized speech",
    responses={
        200: {
            "description": "WAV audio for the query.",
            "content": {"audio/wav": {"schema": {"type": "string", "format": "binary"}}},
        },
        **error_responses(401, 403, 404, 422, 503),
    },
)
async def get_tts(
    unique_id: str = PathParam(
        ...,
        description="Query identifier returned by POST /api/process_query. Kept permissive so unknown IDs return 404 with X-Dorf-TTS-State.",
    ),
    _: bool = Depends(require_pet_access),
):
    """Serve the WAV or describe its state in the X-Dorf-TTS-State header."""
    try:
        wav_path = await asyncio.to_thread(
            redis_client.get, f"{PET_TTS_KEY_PREFIX}:{unique_id}"
        )
    except redis.exceptions.RedisError as exc:
        raise HTTPException(status_code=503, detail="Speech status unavailable") from exc
    if not wav_path or wav_path == "failed":
        state = "failed" if wav_path == "failed" else "pending"
        raise HTTPException(
            status_code=404, detail="No TTS for this query", headers={"X-Dorf-TTS-State": state}
        )
    path = Path(wav_path)
    if not await asyncio.to_thread(_valid_wav, path):
        raise HTTPException(
            status_code=404,
            detail="No TTS for this query",
            headers={"X-Dorf-TTS-State": "unavailable"},
        )
    return FileResponse(path, media_type="audio/wav")


async def poll_redis_for_key(
    key: str,
    *,
    request: Request | None = None,
    poll_interval_s: float = 0.5,
    max_wait_s: float | None = None,
) -> dict:
    """Read a pet result until its TTL, with a bounded wait for publication."""
    if max_wait_s is None:
        max_wait_s = RESPONSE_MAX_WAIT_S
    keys = [
        f"{PET_RESULT_KEY_PREFIX}:{key}",
        f"{PET_RESPONSE_KEY_PREFIX}:{key}",
        f"{RESPONSE_KEY_PREFIX}:{key}",
    ]
    try:
        async with asyncio.timeout(max_wait_s):
            while True:
                if request is not None and await request.is_disconnected():
                    raise HTTPException(status_code=499, detail="Client disconnected")
                mobile, response, legacy = await asyncio.to_thread(redis_client.mget, keys)
                if mobile is not None:
                    return json.loads(mobile)
                if response is None and legacy is not None:
                    # Only spend another round trip when a consumable result exists.
                    response = await asyncio.to_thread(redis_client.getdel, keys[2])
                if response is not None:
                    return {"response": response}
                await asyncio.sleep(poll_interval_s)
    except TimeoutError as exc:
        raise HTTPException(status_code=504, detail="Timed out waiting for a response") from exc
    except redis.exceptions.RedisError as exc:
        raise HTTPException(status_code=503, detail="Response store unavailable") from exc


_OPENAPI_MODELS = (
    FollowUpContext,
    ProcessQueryRequest,
    FetchResponseRequest,
    ProcessQueryResponse,
    FetchResponse,
    MediaDescriptor,
    AttachmentResponse,
    AttachmentDeleteResponse,
    RequestStatusResponse,
    RequestStateResponse,
    CancelRequestResponse,
    PurgeRequestResponse,
    RequestHistoryEntry,
    RequestHistoryResponse,
    SpeechRequestResponse,
    PetStatusResponse,
    VersionResponse,
    CapabilitiesResponse,
    TtsSpeeds,
    TtsVoice,
    TtsProviderInfo,
    TtsVoicesResponse,
    HealthResponse,
    AvatarStateResponse,
    ErrorResponse,
    AdminQueueItem,
    AdminQueuesResponse,
    AdminDeadLetterQueueSamples,
    AdminDeadLettersResponse,
    AdminDeadLetterActionRequest,
    AdminDeadLetterActionResponse,
    AdminConfigResponse,
)


def custom_openapi() -> dict:
    if app.openapi_schema:
        return app.openapi_schema
    schema = get_openapi(
        title=app.title,
        version=app.version,
        description=app.description,
        routes=app.routes,
        tags=app.openapi_tags,
    )
    components = schema.setdefault("components", {}).setdefault("schemas", {})
    for model in _OPENAPI_MODELS:
        model_schema = model.model_json_schema(ref_template="#/components/schemas/{model}")
        for name, definition in model_schema.pop("$defs", {}).items():
            components.setdefault(name, definition)
        components.setdefault(model.__name__, model_schema)
    app.openapi_schema = schema
    return schema


app.openapi = custom_openapi
