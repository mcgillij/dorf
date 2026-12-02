import asyncio
import json
import os
import re
import uuid
import time
from hashlib import sha256
from pathlib import Path

import redis
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse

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
RESPONSE_KEY_PREFIX = "response"
PET_RESPONSE_KEY_PREFIX = "pet_response"
_SUBMISSION_TTL_S = 3600
_IDEMPOTENCY_KEY = re.compile(r"[A-Za-z0-9_-]{1,128}")
_QUEUE_IDEMPOTENT_QUERY = """
local previous = redis.call('GET', KEYS[1])
if previous then
    if string.sub(previous, 1, 64) ~= ARGV[1] then return '' end
    return string.sub(previous, 65)
end
if KEYS[3] then redis.call('SET', KEYS[3], 'queued', 'EX', ARGV[4]) end
redis.call('LPUSH', KEYS[2], ARGV[2])
redis.call('SET', KEYS[1], ARGV[1] .. ARGV[3], 'EX', ARGV[4])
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
)

app = FastAPI()


async def require_pet_access(request: Request) -> None:
    if DORF_API_TOKEN and request.headers.get("x-dorf-token") == DORF_API_TOKEN:
        return
    if DORF_TAILSCALE_LOGIN:
        # The local Serve proxy supplies this identity. ASGI's server address
        # comes from the accepted socket, independent of forwarded headers.
        listener = request.scope.get("server")
        logins = request.headers.getlist("tailscale-user-login")
        if listener and listener[0] in ("127.0.0.1", "::1") and logins:
            if logins == [DORF_TAILSCALE_LOGIN]:
                return
            raise HTTPException(status_code=403, detail="Tailscale account not allowed")
        raise HTTPException(status_code=401, detail="Tailscale login or pet API token required")
    if DORF_API_TOKEN:
        raise HTTPException(status_code=401, detail="Invalid or missing token")


@app.get("/api/avatar_state")
async def avatar_state() -> dict:
    """Current avatar state for the Godot pet (written by the bot to Redis).

    Falls back to "idle" when the key is missing (bot down / TTL expired) or
    Redis is unreachable — the pet must never error on a failed read.
    """
    try:
        state = await asyncio.to_thread(redis_client.get, AVATAR_STATE_KEY)
    except Exception:
        state = None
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


async def require_mobile_access(_: None = Depends(require_pet_access)) -> None:
    require_mobile_configuration()


@app.get("/api/pet/status")
async def pet_status(_: None = Depends(require_mobile_access)) -> dict:
    """Check mobile credentials and queue readiness without submitting work."""
    if not (await health())["redis"]:
        raise HTTPException(status_code=503, detail="The request queue is unavailable")
    return {"status": "ok"}


def generate_unique_id() -> str:
    """uuid4, matching the bot side (md5-of-query collided on repeats)."""
    return uuid.uuid4().hex


@app.post("/api/process_query")
async def process_query(query: dict, request: Request, _: None = Depends(require_pet_access)):
    text = query.get("query")
    if not isinstance(text, str) or not text.strip():
        raise HTTPException(status_code=422, detail="Missing 'query' string field")
    retry_key = request.headers.get("idempotency-key")
    if retry_key is not None and not _IDEMPOTENCY_KEY.fullmatch(retry_key):
        raise HTTPException(status_code=422, detail="Invalid Idempotency-Key")

    unique_id = generate_unique_id()
    mobile = query.get("client") == "android"
    if mobile:
        require_mobile_configuration()
    task = {"unique_id": unique_id, "message": text, "source": "android" if mobile else "godot"}
    context = query.get("context")
    if context is not None:
        if not mobile or not isinstance(context, dict) or not all(
            isinstance(context.get(k), str) and len(context[k]) <= limit
            for k, limit in (("question", 1000), ("answer", 4000))
        ):
            raise HTTPException(status_code=422, detail="Invalid follow-up context")
        task["context"] = {k: context[k] for k in ("question", "answer")}
    payload = json.dumps(task)
    stage_key = f"pet_stage:{unique_id}"
    try:
        if retry_key is None:
            if mobile:
                pipe = redis_client.pipeline()
                pipe.set(stage_key, "queued", ex=_SUBMISSION_TTL_S)
                pipe.lpush(RESPONSE_QUEUE, payload)
                await asyncio.to_thread(pipe.execute)
            else:
                await asyncio.to_thread(redis_client.lpush, RESPONSE_QUEUE, payload)
        else:
            keys = [f"pet_submission:{retry_key}", RESPONSE_QUEUE]
            if mobile:
                keys.append(stage_key)
            identity = [text, task["context"]] if context is not None else text
            unique_id = await asyncio.to_thread(
                redis_client.eval, _QUEUE_IDEMPOTENT_QUERY, len(keys), *keys,
                sha256(json.dumps(identity).encode("ascii")).hexdigest(),
                payload, unique_id, _SUBMISSION_TTL_S,
            )
    except (redis.exceptions.ConnectionError, redis.exceptions.TimeoutError) as error:
        raise HTTPException(status_code=503, detail="Request queue is unavailable") from error
    if not unique_id:
        raise HTTPException(
            status_code=409, detail="Idempotency-Key already used for a different query"
        )
    return {"unique_id": unique_id}


@app.post("/api/fetch_response")
async def get_result(unique_id: dict, _: None = Depends(require_pet_access)) -> dict:
    key_id = unique_id.get("unique_id")
    if not key_id or not isinstance(key_id, str):
        raise HTTPException(status_code=422, detail="Missing 'unique_id' string field")
    return await poll_redis_for_key(key_id)


@app.get("/api/pet/requests/{request_id}")
async def request_status(request_id: str, _: None = Depends(require_mobile_access)):
    if not _IDEMPOTENCY_KEY.fullmatch(request_id):
        raise HTTPException(status_code=422, detail="Invalid request ID")
    result, stage = await asyncio.to_thread(redis_client.mget, [f"pet_result:{request_id}", f"pet_stage:{request_id}"])
    if result is not None:
        return {"stage": "ready" if json.loads(result)["response"] else "failed"}
    if stage is None:
        raise HTTPException(status_code=404, detail="Request expired or unknown")
    return {"stage": stage}


_REQUEST_SPEECH = """
local value = redis.call('GET', KEYS[1])
if not value then return 0 end
local text = cjson.decode(value).response
if text == '' then return 0 end
if redis.call('EXISTS', KEYS[2]) == 0 and redis.call('SET', KEYS[3], '1', 'EX', 600, 'NX') then
    redis.call('LPUSH', KEYS[4], cjson.encode({unique_id=ARGV[1], response=text, expires_at=tonumber(ARGV[2])}))
end
return 1
"""


@app.post("/api/pet/requests/{request_id}/speech", status_code=202)
async def request_speech(request_id: str, _: None = Depends(require_mobile_access)):
    if not _IDEMPOTENCY_KEY.fullmatch(request_id):
        raise HTTPException(status_code=422, detail="Invalid request ID")
    available = await asyncio.to_thread(
        redis_client.eval, _REQUEST_SPEECH, 4, f"pet_result:{request_id}", f"pet_tts:{request_id}",
        f"pet_tts_requested:{request_id}", "pet_tts_queue", request_id, int(time.time()) + 600,
    )
    if not available:
        raise HTTPException(status_code=404, detail="No saved mobile reply")
    return {"status": "accepted"}


@app.get("/api/tts/{unique_id}")
async def get_tts(unique_id: str, _: None = Depends(require_pet_access)):
    """Serve the WAV or describe its state in the X-Dorf-TTS-State header."""
    try:
        wav_path = await asyncio.to_thread(
            redis_client.get, f"pet_tts:{unique_id}"
        )
    except Exception:
        wav_path = None
    if not wav_path or wav_path == "failed":
        state = "failed" if wav_path == "failed" else "pending"
        raise HTTPException(
            status_code=404, detail="No TTS for this query", headers={"X-Dorf-TTS-State": state}
        )
    path = Path(wav_path)
    if not path.is_file():
        raise HTTPException(
            status_code=404,
            detail="No TTS for this query",
            headers={"X-Dorf-TTS-State": "unavailable"},
        )
    return FileResponse(path, media_type="audio/wav")


async def poll_redis_for_key(
    key: str,
    *,
    poll_interval_s: float = 0.5,
    max_wait_s: float | None = None,
) -> dict:
    """Read a pet result until its TTL, with a bounded wait for publication."""
    if max_wait_s is None:
        max_wait_s = RESPONSE_MAX_WAIT_S
    pet_key = f"{PET_RESPONSE_KEY_PREFIX}:{key}"
    legacy_key = f"{RESPONSE_KEY_PREFIX}:{key}"
    deadline = asyncio.get_running_loop().time() + max_wait_s
    while True:
        mobile, response = await asyncio.to_thread(redis_client.mget, [f"pet_result:{key}", pet_key])
        if mobile is not None:
            return json.loads(mobile)
        if response is None:
            # Requests published by older workers used the consumable key.
            response = await asyncio.to_thread(redis_client.getdel, legacy_key)
        if response is not None:
            return {"response": response}
        if asyncio.get_running_loop().time() >= deadline:
            raise HTTPException(
                status_code=504, detail="Timed out waiting for a response"
            )
        await asyncio.sleep(poll_interval_s)
