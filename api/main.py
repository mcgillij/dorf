import asyncio
import json
import os
import re
import uuid
import time
import wave
from hashlib import sha256
from pathlib import Path

import redis
from redis.backoff import NoBackoff
from redis.retry import Retry
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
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

app = FastAPI()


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


@app.get("/api/avatar_state")
async def avatar_state() -> dict:
    """Current avatar state for the Godot pet (written by the bot to Redis).

    A missing key is idle. A failed read lets the pet keep its current state.
    """
    try:
        state = await asyncio.to_thread(redis_client.get, AVATAR_STATE_KEY)
    except redis.exceptions.RedisError as exc:
        raise HTTPException(status_code=503, detail="Avatar state unavailable") from exc
    return {"state": state if state else "idle"}


@app.get("/api/health")
async def health() -> dict:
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


@app.get("/api/pet/status")
async def pet_status(_: None = Depends(require_mobile_access)) -> dict:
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
    openapi_extra={"requestBody": {
        "required": True,
        "content": {"application/json": {"schema": {
            "type": "object",
            "required": ["query"],
            "properties": {
                "query": {"type": "string", "maxLength": _MAX_PROMPT_CHARS},
                "client": {"type": "string", "examples": ["android", "godot"]},
                "context": {"type": "object"},
            },
        }}},
    }},
)
async def process_query(request: Request, authenticated: bool = Depends(require_pet_access)):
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
    task = {"unique_id": unique_id, "message": text, "source": "android" if mobile else "godot"}
    if authenticated:
        task["allow_diagnostics"] = True
    context = query.get("context")
    if context is not None:
        if not mobile or not isinstance(context, dict) or not all(
            isinstance(context.get(k), str) and len(context[k]) <= limit
            for k, limit in (("question", 1000), ("answer", 4000))
        ):
            raise HTTPException(status_code=422, detail="Invalid follow-up context")
        task["context"] = {k: context[k] for k in ("question", "answer")}
    queued = time.time()
    task.update(queued_at=queued, deadline=queued + 120)
    queue = PET_CHECK_QUEUE if mobile and not context and text.strip().casefold() in PET_CHECKS else RESPONSE_QUEUE
    payload = json.dumps(task)
    identity = [text, task["context"]] if context is not None else text
    digest = legacy_digest = ""
    if retry_key is not None:
        digest = sha256(json.dumps([task["source"], identity]).encode("ascii")).hexdigest()
        legacy_digest = sha256(json.dumps(identity).encode("ascii")).hexdigest()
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


@app.post("/api/fetch_response")
async def get_result(unique_id: dict, request: Request, _: bool = Depends(require_pet_access)) -> dict:
    key_id = unique_id.get("unique_id")
    if not key_id or not isinstance(key_id, str):
        raise HTTPException(status_code=422, detail="Missing 'unique_id' string field")
    return await poll_redis_for_key(key_id, request=request)


@app.get("/api/pet/requests/{request_id}")
async def request_status(request_id: str, _: None = Depends(require_mobile_access)):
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


@app.post("/api/pet/requests/{request_id}/speech", status_code=202)
async def request_speech(request_id: str, _: None = Depends(require_mobile_access)):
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


@app.get("/api/tts/{unique_id}")
async def get_tts(unique_id: str, _: bool = Depends(require_pet_access)):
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
