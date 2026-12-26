import asyncio
import json
import os
import re
import time
import uuid
import wave
from hashlib import sha256
from http import HTTPStatus
from pathlib import Path
from typing import Annotated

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

# Load the api/.env that lives next to this file so the service is not
# CWD-sensitive (running `uvicorn main:app` from the repo root previously
# loaded the root .env and missed REDIS_* entirely).
load_dotenv(Path(__file__).resolve().parent / ".env")

REDIS_HOST = os.getenv("REDIS_HOST", "localhost")
REDIS_PORT = int(os.getenv("REDIS_PORT", "6379"))
REDIS_PASSWORD = os.getenv("REDIS_PASSWORD") or None
REDIS_DB = int(os.getenv("REDIS_DB", "0"))

# Optional shared secret: the Godot client sends it as the X-Dorf-Token
# header. Mobile clients use the identity supplied by Tailscale Serve.
DORF_API_TOKEN = os.getenv("DORF_API_TOKEN") or None
DORF_TAILSCALE_LOGIN = os.getenv("DORF_TAILSCALE_LOGIN", "").strip()

RESPONSE_QUEUE = "response_queue"
PET_CHECK_QUEUE = "pet_check_queue"
# Keep in sync with bot.tools.pet_cards.CHECKS. These requests do not need
# a model and should never wait behind generation.
PET_CHECKS = {"gpu load", "service health"}
RESPONSE_KEY_PREFIX = "response"
PET_RESPONSE_KEY_PREFIX = "pet_response"
_SUBMISSION_TTL_S = 3600
_QUEUE_LIMIT = 8  # Keep response_queue in sync with client/bot/processing.py.
_MAX_PROMPT_CHARS = 4000
_MAX_QUERY_BODY_BYTES = 128 * 1024
_IDEMPOTENCY_KEY = re.compile(r"[A-Za-z0-9_-]{1,128}")
_QUEUE_IDEMPOTENT_QUERY = """
local previous = ARGV[1] ~= '' and redis.call('GET', KEYS[1])
if previous then
    local digest = string.sub(previous, 1, 64)
    local id = string.sub(previous, 65)
    if digest == ARGV[1] then return id end
    -- Older requests store the old digest without their client mode. Only
    -- mobile submissions atomically wrote a stage key with the same TTL.
    if digest == ARGV[5] then
        local mobile = redis.call('EXISTS', 'pet_stage:' .. id, 'pet_result:' .. id) > 0
        if mobile == (KEYS[3] ~= '') then return id end
    end
    return ''
end
if redis.call('EXISTS', KEYS[4]) == 0 then return 'offline' end
if redis.call('LLEN', KEYS[2]) >= tonumber(ARGV[6]) then return 'busy' end
if KEYS[3] ~= '' then redis.call('SET', KEYS[3], 'queued', 'EX', ARGV[4]) end
redis.call('LPUSH', KEYS[2], ARGV[2])
if ARGV[1] ~= '' then redis.call('SET', KEYS[1], ARGV[1] .. ARGV[3], 'EX', ARGV[4]) end
return ARGV[3]
"""
AVATAR_STATE_KEY = "avatar_state"
# How long fetch_response waits for the bot's LLM answer. Env-tunable so
# contract tests can shrink it.
RESPONSE_MAX_WAIT_S = float(os.getenv("RESPONSE_MAX_WAIT_S", "125"))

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

_MAX_FOLLOWUP_QUESTION_CHARS = 1000
_MAX_FOLLOWUP_ANSWER_CHARS = 4000
_REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{1,128}")
_ID_PATTERN = r"^[A-Za-z0-9_-]{1,128}$"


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


class SpeechRequestResponse(BaseModel):
    """Speech scheduling acknowledgement."""

    status: str


class PetStatusResponse(BaseModel):
    """Mobile credential and worker readiness status."""

    status: str


class HealthResponse(BaseModel):
    """API and Redis health."""

    status: str
    redis: bool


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
    409: "Idempotency key was already used for a different query.",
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
        {"name": "mobile", "description": "Mobile request status and speech scheduling."},
        {"name": "tts", "description": "Synthesized speech download."},
        {"name": "avatar", "description": "Godot avatar state."},
        {"name": "health", "description": "Service and Redis health."},
    ],
)


@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    supplied = request.headers.get("x-request-id")
    request_id = supplied if supplied and _REQUEST_ID.fullmatch(supplied) else uuid.uuid4().hex
    request.state.request_id = request_id
    response = await call_next(request)
    response.headers["X-Request-ID"] = request_id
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


@app.get(
    "/api/health",
    tags=["health"],
    summary="Check API and Redis health",
    response_model=HealthResponse,
)
async def health() -> HealthResponse:
    try:
        redis_ok = bool(await asyncio.to_thread(redis_client.ping))
    except Exception:
        redis_ok = False
    return {"status": "ok", "redis": redis_ok}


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
        active = await asyncio.to_thread(redis_client.exists, f"worker_ready:{RESPONSE_QUEUE}", f"worker_ready:{PET_CHECK_QUEUE}")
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
    task.update(queued_at=queued, deadline=queued + 120)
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
            f"pet_submission:{retry_key}" if retry_key is not None else "", queue,
            f"pet_stage:{unique_id}" if mobile else "", f"worker_ready:{queue}",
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
        result, stage = await asyncio.to_thread(
            redis_client.mget, [f"pet_result:{request_id}", f"pet_stage:{request_id}"]
        )
    except redis.exceptions.RedisError as exc:
        raise HTTPException(status_code=503, detail="Response store unavailable") from exc
    if result is not None:
        return {"stage": "ready" if json.loads(result)["response"].strip() else "failed"}
    if stage is None:
        raise HTTPException(status_code=404, detail="Request expired or unknown")
    return {"stage": stage}


_REQUEST_SPEECH = """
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
    if cached == 'failed' and redis.call('TTL', KEYS[2]) > 600 - 15 then return -1 end
    redis.call('DEL', KEYS[2], KEYS[3])
end
if redis.call('SET', KEYS[3], ARGV[5], 'EX', 600, 'NX') then
    redis.call('LPUSH', KEYS[4], cjson.encode({unique_id=ARGV[1], response=text, expires_at=tonumber(ARGV[2]), attempt=ARGV[5]}))
end
return 1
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
    key = f"pet_tts:{request_id}"
    try:
        marker = f"pet_tts_requested:{request_id}"
        cached, generation = await asyncio.to_thread(redis_client.mget, [key, marker])
        stale = ""
        if cached and (cached == "failed" or not await asyncio.to_thread(_valid_wav, Path(cached))):
            stale = cached
        available = await asyncio.to_thread(
            redis_client.eval, _REQUEST_SPEECH, 4, f"pet_result:{request_id}", key,
            marker, "pet_tts_queue", request_id, int(time.time()) + 600, stale, generation or "", uuid.uuid4().hex,
        )
    except redis.exceptions.RedisError as exc:
        raise HTTPException(status_code=503, detail="Speech queue unavailable") from exc
    if available == -1:
        raise HTTPException(status_code=429, detail="Speech retry cooling down", headers={"Retry-After": "15"})
    if not available:
        raise HTTPException(status_code=404, detail="No saved mobile reply")
    return {"status": "accepted"}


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
            redis_client.get, f"pet_tts:{unique_id}"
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
    keys = [f"pet_result:{key}", f"{PET_RESPONSE_KEY_PREFIX}:{key}", f"{RESPONSE_KEY_PREFIX}:{key}"]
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
    SpeechRequestResponse,
    PetStatusResponse,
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
