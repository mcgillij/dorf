import asyncio
import json
import logging
import os
import re
import time
import uuid
import wave
from datetime import datetime, timezone
from hashlib import sha256
from http import HTTPStatus
from pathlib import Path
from typing import Annotated
from urllib.parse import urljoin
from urllib.request import urlopen

import redis
from redis.backoff import NoBackoff
from redis.retry import Retry
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Path as PathParam, Request
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.utils import get_openapi
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictStr, ValidationError, field_validator, model_validator
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import ClientDisconnect

from contract import CONTRACT
from log_config import request_id_context, setup_logging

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
DORF_TAILSCALE_LOGIN = os.getenv("DORF_TAILSCALE_LOGIN", "").strip()

_QUEUES = CONTRACT["queues"]
_KEY_PREFIXES = CONTRACT["key_prefixes"]
_KEYS = CONTRACT["keys"]
_PATTERNS = CONTRACT["patterns"]
_LIMITS = CONTRACT["limits"]
_QUEUE_LIMITS = CONTRACT["queue_limits"]
_HEALTH_CONFIG = CONTRACT["health"]
_TTS_CONFIG = CONTRACT.get("tts") or {}

RESPONSE_QUEUE = _QUEUES["response"]
PET_CHECK_QUEUE = _QUEUES["pet_check"]
PET_TTS_QUEUE = _QUEUES["pet_tts"]
# These requests do not need a model and should never wait behind generation.
PET_CHECKS = {check["id"] for check in CONTRACT["pet_checks"]}
RESPONSE_KEY_PREFIX = _KEY_PREFIXES["response"]
PET_RESPONSE_KEY_PREFIX = _KEY_PREFIXES["pet_response"]
PET_RESULT_KEY_PREFIX = _KEY_PREFIXES["pet_result"]
PET_STAGE_KEY_PREFIX = _KEY_PREFIXES["pet_stage"]
PET_TTS_KEY_PREFIX = _KEY_PREFIXES["pet_tts"]
PET_SUBMISSION_KEY_PREFIX = _KEY_PREFIXES["pet_submission"]
PET_TTS_REQUESTED_KEY_PREFIX = _KEY_PREFIXES["pet_tts_requested"]
REQUEST_STAGE_KEY_PREFIX = _KEY_PREFIXES["request_stage"]
REQUEST_CANCEL_KEY_PREFIX = _KEY_PREFIXES["request_cancel"]
WORKER_READY_KEY_PREFIX = _KEY_PREFIXES["worker_ready"]
_SUBMISSION_TTL_S = _LIMITS["submission_ttl_s"]
_QUEUE_LIMIT = _LIMITS["queue_limit"]
_MAX_PROMPT_CHARS = _LIMITS["prompt_max_chars"]
_MAX_QUERY_BODY_BYTES = _LIMITS["query_body_max_bytes"]
_PET_TTS_TTL_S = _LIMITS["pet_tts_ttl_s"]
_PET_TTS_RETRY_COOLDOWN_S = _LIMITS["pet_tts_retry_cooldown_s"]
_RESPONSE_JOB_DEADLINE_S = _LIMITS["response_job_deadline_s"]
_RESPONSE_TTL_S = _LIMITS["response_ttl_s"]
_REQUEST_STAGE_TTL_S = _LIMITS["request_stage_ttl_s"]
_REQUEST_CANCEL_TTL_S = _LIMITS["request_cancel_ttl_s"]
_WORKER_READY_TTL_S = _LIMITS["worker_ready_ttl_s"]
_API_CONFIG = CONTRACT.get("api") or {}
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
if KEYS[3] ~= '' then redis.call('SET', KEYS[3], 'queued', 'EX', ARGV[4]) end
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
    redis.call('SET', '{REQUEST_STAGE_KEY_PREFIX}:' .. tostring(task.unique_id), cjson.encode(stage), 'EX', ARGV[4])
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
    """Previous mobile question and answer included with a follow-up."""

    model_config = ConfigDict(extra="ignore")

    question: Annotated[
        StrictStr,
        Field(max_length=_MAX_FOLLOWUP_QUESTION_CHARS, description="Previous question text."),
    ]
    answer: Annotated[
        StrictStr,
        Field(max_length=_MAX_FOLLOWUP_ANSWER_CHARS, description="Previous answer text."),
    ]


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
        description="Previous question and answer. Requires client='android'.",
    )
    session_id: Annotated[
        StrictStr | None,
        Field(
            default=None,
            pattern=_ID_PATTERN,
            description="Optional conversation memory scope. Letters, digits, hyphens, or underscores; 1-128 characters.",
        ),
    ] = None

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

    @model_validator(mode="after")
    def _context_requires_android(self) -> "ProcessQueryRequest":
        if self.context is not None and self.client != "android":
            raise ValueError("Follow-up context requires client='android'")
        return self


class FetchResponseRequest(BaseModel):
    """Request body for POST /api/fetch_response."""

    unique_id: Annotated[
        StrictStr,
        Field(min_length=1, description="Identifier returned by POST /api/process_query."),
    ]


class ProcessQueryResponse(BaseModel):
    """Identifier for a queued query."""

    unique_id: str


class FetchResponse(BaseModel):
    """A query result. Mobile results may add card, speech_on_demand, and other fields."""

    model_config = ConfigDict(extra="allow")

    response: str | None = Field(default=None, description="The generated reply text.")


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


class CancelRequestResponse(BaseModel):
    """Result of server-side request cancellation."""

    request_id: str
    status: str
    stage: str = "cancelled"
    already_cancelled: bool = False
    removed: bool = False
    removed_queues: list[str] = Field(default_factory=list)
    removed_inflight: list[str] = Field(default_factory=list)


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
    request_cancel: bool = True
    unified_stages: bool = True
    streaming: bool = False
    tts_on_demand: bool = True
    max_prompt_chars: int
    queue_limit: int
    queue_limits: dict[str, int] = Field(default_factory=dict)
    models: dict[str, object] = Field(default_factory=dict)
    stages: dict[str, list[str]] = Field(default_factory=dict)
    cancel_status_codes: dict[str, int] = Field(default_factory=dict)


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


_ERROR_CODES = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    409: "conflict",
    413: "payload_too_large",
    422: "unprocessable_entity",
    429: "too_many_requests",
    499: "client_disconnected",
    503: "service_unavailable",
    504: "gateway_timeout",
}

_ERROR_DESCRIPTIONS = {
    401: "Missing or invalid credentials.",
    403: "Credentials are not allowed to access this route.",
    404: "Resource not found or expired.",
    409: "Conflict: idempotency key reuse or a request that cannot be cancelled.",
    413: "Request body exceeds the 128 KiB limit.",
    422: "Request validation failed.",
    429: "Speech retry is cooling down; see Retry-After.",
    503: "Redis or the request worker is unavailable.",
    504: "Timed out waiting for a response.",
}


def _error_code(status_code: int) -> str:
    if status_code in _ERROR_CODES:
        return _ERROR_CODES[status_code]
    try:
        return HTTPStatus(status_code).name.lower()
    except ValueError:
        return f"http_{status_code}"


def _error_document(request: Request, status_code: int, detail: str) -> dict:
    return {
        "detail": detail,
        "code": _error_code(status_code),
        "request_id": getattr(request.state, "request_id", None),
    }


def error_responses(*status_codes: int) -> dict:
    """OpenAPI response entries for uniform errors."""
    return {
        code: {
            "model": ErrorResponse,
            "description": _ERROR_DESCRIPTIONS.get(code, "Error response."),
        }
        for code in status_codes
    }


app = FastAPI(
    title="DORF API",
    version="0.1.0",
    description=(
        "FastAPI shim between the Godot desktop pet, the Android app, and the Discord bot's "
        "Redis queues. Errors keep the FastAPI `detail` field and add a stable `code` and the "
        "request's `X-Request-ID` value."
    ),
    openapi_tags=[
        {"name": "queries", "description": "Submit prompts and fetch replies."},
        {"name": "requests", "description": "Unified request stage, queue position, and cancellation."},
        {"name": "mobile", "description": "Mobile request status and speech scheduling."},
        {"name": "tts", "description": "Synthesized speech download, providers, and voices."},
        {"name": "avatar", "description": "Godot avatar state."},
        {"name": "system", "description": "API version and capability discovery."},
        {"name": "health", "description": "Service, worker, queue, and dependency health."},
    ],
)


@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    supplied = request.headers.get("x-request-id")
    request_id = supplied if supplied and _REQUEST_ID.fullmatch(supplied) else uuid.uuid4().hex
    request.state.request_id = request_id
    started = time.perf_counter()
    path = request.url.path
    level = logging.DEBUG if path in ("/api/health", "/api/status") else logging.INFO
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
        content=_error_document(request, exc.status_code, detail),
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


async def require_pet_access(request: Request) -> bool:
    """Return False only for the legacy unauthenticated local mode."""
    if DORF_API_TOKEN and request.headers.get("x-dorf-token") == DORF_API_TOKEN:
        return True
    if DORF_TAILSCALE_LOGIN:
        # The local Serve proxy supplies this identity. ASGI's server address
        # comes from the accepted socket, independent of forwarded headers.
        listener = request.scope.get("server")
        logins = request.headers.getlist("tailscale-user-login")
        if listener and listener[0] in ("127.0.0.1", "::1") and logins:
            if logins == [DORF_TAILSCALE_LOGIN]:
                return True
            raise HTTPException(status_code=403, detail="Tailscale account not allowed")
        raise HTTPException(status_code=401, detail="Tailscale login or pet API token required")
    if DORF_API_TOKEN:
        raise HTTPException(status_code=401, detail="Invalid or missing token")
    return False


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


def require_mobile_configuration() -> None:
    if not (DORF_API_TOKEN or DORF_TAILSCALE_LOGIN):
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
    """Check mobile credentials and queue readiness without submitting work."""
    try:
        active = await asyncio.to_thread(
            redis_client.exists,
            f"{WORKER_READY_KEY_PREFIX}:{RESPONSE_QUEUE}",
            f"{WORKER_READY_KEY_PREFIX}:{PET_CHECK_QUEUE}",
        )
    except redis.exceptions.RedisError as exc:
        raise HTTPException(status_code=503, detail="The request queue is unavailable") from exc
    if active != 2:
        raise HTTPException(status_code=503, detail="The request queue is unavailable")
    return {"status": "ok"}


def generate_unique_id() -> str:
    """uuid4, matching the bot side (md5-of-query collided on repeats)."""
    return uuid.uuid4().hex


@app.post(
    "/api/process_query",
    tags=["queries"],
    summary="Submit a query",
    response_model=ProcessQueryResponse,
    responses=error_responses(401, 403, 409, 413, 422, 503),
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
    mobile = query.get("client") == "android"
    if mobile:
        require_mobile_configuration()
    try:
        validated = ProcessQueryRequest.model_validate(query)
    except ValidationError as exc:
        detail = "Invalid follow-up context" if query.get("context") is not None else "Invalid query request"
        raise HTTPException(status_code=422, detail=detail) from exc
    task = {"unique_id": unique_id, "message": validated.query, "source": "android" if mobile else "godot"}
    if authenticated:
        task["allow_diagnostics"] = True
    context = validated.context
    if context is not None:
        task["context"] = {"question": context.question, "answer": context.answer}
    if validated.session_id is not None:
        task["session_id"] = validated.session_id
    queued = time.time()
    task.update(queued_at=queued, deadline=queued + _RESPONSE_JOB_DEADLINE_S)
    queue = PET_CHECK_QUEUE if mobile and not context and text.strip().casefold() in PET_CHECKS else RESPONSE_QUEUE
    payload = json.dumps(task)
    identity = [text, task["context"]] if context is not None else text
    legacy_identity = identity
    if validated.session_id is not None:
        identity = (
            [*identity, validated.session_id]
            if isinstance(identity, list)
            else [identity, validated.session_id]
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
            digest, payload, unique_id, _SUBMISSION_TTL_S, legacy_digest, _QUEUE_LIMIT,
        )
    except redis.exceptions.RedisError as error:
        raise HTTPException(status_code=503, detail="Request queue is unavailable") from error
    if unique_id in ("offline", "busy"):
        detail = "Request worker unavailable" if unique_id == "offline" else "Request queue is full"
        raise HTTPException(status_code=503, detail=detail, headers={"Retry-After": "5"})
    if not unique_id:
        raise HTTPException(
            status_code=409, detail="Idempotency-Key already used for a different query"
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
        candidates = [queue_name] if queue_name else [RESPONSE_QUEUE, PET_CHECK_QUEUE]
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
        for candidate in (RESPONSE_QUEUE, PET_CHECK_QUEUE):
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
    payload = {
        "request_id": request_id,
        "stage": stage,
        "source": source,
        "client": source,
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
    }
    return payload


def _capabilities_values() -> tuple[dict, dict]:
    configured = _API_CONFIG.get("capabilities")
    caps: dict[str, object] = {
        "request_cancel": True,
        "unified_stages": True,
        "stage_timestamps": True,
        "queue_position": True,
        "tts_states": True,
        "tts_on_demand": True,
        "streaming": False,
    }
    if isinstance(configured, dict):
        caps.update(configured)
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
        "client_response_wait_max_s": _LIMITS["client_response_wait_max_s"],
        "api_response_max_wait_s": _LIMITS["api_response_max_wait_s"],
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
        "request_cancel": bool(caps.get("request_cancel", True)),
        "unified_stages": bool(caps.get("unified_stages", True)),
        "streaming": bool(caps.get("streaming", False)),
        "tts_on_demand": bool(caps.get("tts_on_demand", True)),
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
    caps, _ = _capabilities_values()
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


async def _cancel_request_impl(request_id: str) -> CancelRequestResponse:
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
        RESPONSE_QUEUE,
        PET_CHECK_QUEUE,
        PET_TTS_QUEUE,
        f"{RESPONSE_QUEUE}:inflight",
        f"{PET_CHECK_QUEUE}:inflight",
        f"{PET_TTS_QUEUE}:inflight",
        f"{REQUEST_CANCEL_KEY_PREFIX}:{request_id}",
        f"{PET_TTS_REQUESTED_KEY_PREFIX}:{request_id}",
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
        RESPONSE_QUEUE,
        PET_CHECK_QUEUE,
        PET_TTS_QUEUE,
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
    removed_queues = [item for item in removed_queues_text.split(",") if item]
    removed_inflight = [item for item in removed_inflight_text.split(",") if item]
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
@app.delete(
    "/api/requests/{request_id}",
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
local value = redis.call('GET', KEYS[1])
if not value then return 0 end
local text = cjson.decode(value).response
if not string.find(text, '%S') then return 0 end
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
    redis.call('LPUSH', KEYS[4], cjson.encode({{unique_id=ARGV[1], response=text, expires_at=tonumber(ARGV[2]), attempt=ARGV[5]}}))
    local stage_key = '{REQUEST_STAGE_KEY_PREFIX}:' .. ARGV[1]
    local stage_raw = redis.call('GET', stage_key)
    if stage_raw then
        local ok, stage = pcall(cjson.decode, stage_raw)
        if ok and type(stage) == 'table' then
            local now = redis.call('TIME')
            local stamp = tonumber(now[1]) + tonumber(now[2]) / 1000000
            stage['tts_status'] = 'tts_queued'
            stage['tts_stage'] = 'tts_queued'
            stage['tts_updated_at'] = stamp
            stage['updated_at'] = stamp
            redis.call('SET', stage_key, cjson.encode(stage), 'EX', {_RESPONSE_TTL_S})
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
local response_queue_name = ARGV[10]
local check_queue_name = ARGV[11]
local tts_queue_name = ARGV[12]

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
local marker_exists = redis.call('EXISTS', KEYS[12]) == 1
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

scan_remove(KEYS[6], response_queue_name, removed_queued)
scan_remove(KEYS[7], check_queue_name, removed_queued)
scan_remove(KEYS[8], tts_queue_name, removed_queued)
scan_remove(KEYS[9], response_queue_name .. ':inflight', removed_inflight)
scan_remove(KEYS[10], check_queue_name .. ':inflight', removed_inflight)
scan_remove(KEYS[11], tts_queue_name .. ':inflight', removed_inflight)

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
redis.call('SET', KEYS[12], marker, 'EX', cancel_ttl)
if removed_tts then redis.call('DEL', KEYS[13]) end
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
    summary="Schedule speech for a saved mobile reply",
    response_model=SpeechRequestResponse,
    responses=error_responses(401, 403, 404, 422, 429, 503),
)
async def request_speech(
    request_id: str = PathParam(
        ...,
        pattern=_ID_PATTERN,
        description="Request identifier returned by POST /api/process_query.",
    ),
    _: None = Depends(require_mobile_access),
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
            redis_client.eval, _REQUEST_SPEECH, 4, f"{PET_RESULT_KEY_PREFIX}:{request_id}", key,
            marker, PET_TTS_QUEUE, request_id, int(time.time()) + _PET_TTS_TTL_S,
            stale, generation or "", uuid.uuid4().hex,
        )
    except redis.exceptions.RedisError as exc:
        raise HTTPException(status_code=503, detail="Speech queue unavailable") from exc
    if available == -1:
        raise HTTPException(status_code=429, detail="Speech retry cooling down", headers={"Retry-After": "15"})
    if not available:
        raise HTTPException(status_code=404, detail="No saved mobile reply")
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
    RequestStatusResponse,
    RequestStateResponse,
    CancelRequestResponse,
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
