import asyncio
import json
import os
import re
import uuid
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
# header (DORF_API_TOKEN env there). Unset in api/.env disables the check.
DORF_API_TOKEN = os.getenv("DORF_API_TOKEN") or None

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


async def require_token(request: Request) -> None:
    """Require the shared pet API token when configured."""
    if DORF_API_TOKEN and request.headers.get("x-dorf-token") != DORF_API_TOKEN:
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


@app.get("/api/pet/status")
async def pet_status(_: None = Depends(require_token)) -> dict:
    """Check mobile credentials and queue readiness without submitting work."""
    if not DORF_API_TOKEN:
        raise HTTPException(status_code=503, detail="The server has no pet API token configured")
    if not (await health())["redis"]:
        raise HTTPException(status_code=503, detail="The request queue is unavailable")
    return {"status": "ok"}


def generate_unique_id() -> str:
    """uuid4, matching the bot side (md5-of-query collided on repeats)."""
    return uuid.uuid4().hex


@app.post("/api/process_query")
async def process_query(query: dict, request: Request, _: None = Depends(require_token)):
    text = query.get("query")
    if not isinstance(text, str) or not text.strip():
        raise HTTPException(status_code=422, detail="Missing 'query' string field")
    retry_key = request.headers.get("idempotency-key")
    if retry_key is not None and not _IDEMPOTENCY_KEY.fullmatch(retry_key):
        raise HTTPException(status_code=422, detail="Invalid Idempotency-Key")

    unique_id = generate_unique_id()
    # source: "godot" is the pet's only entry point; the response worker uses
    # it to synthesize local speech (pet_tts:{uid}) instead of relying on the
    # command-side Discord voice path. Absence of the tag = Discord text
    # command, behavior unchanged.
    payload = json.dumps({"unique_id": unique_id, "message": text, "source": "godot"})
    try:
        if retry_key is None:
            await asyncio.to_thread(redis_client.lpush, RESPONSE_QUEUE, payload)
        else:
            unique_id = await asyncio.to_thread(
                redis_client.eval,
                _QUEUE_IDEMPOTENT_QUERY,
                2,
                f"pet_submission:{retry_key}",
                RESPONSE_QUEUE,
                sha256(json.dumps(text).encode("ascii")).hexdigest(),
                payload,
                unique_id,
                _SUBMISSION_TTL_S,
            )
    except (redis.exceptions.ConnectionError, redis.exceptions.TimeoutError) as error:
        raise HTTPException(status_code=503, detail="Request queue is unavailable") from error
    if not unique_id:
        raise HTTPException(
            status_code=409, detail="Idempotency-Key already used for a different query"
        )
    return {"unique_id": unique_id}


@app.post("/api/fetch_response")
async def get_result(unique_id: dict, _: None = Depends(require_token)) -> dict:
    key_id = unique_id.get("unique_id")
    if not key_id or not isinstance(key_id, str):
        raise HTTPException(status_code=422, detail="Missing 'unique_id' string field")
    return await poll_redis_for_key(key_id)


@app.get("/api/tts/{unique_id}")
async def get_tts(unique_id: str, _: None = Depends(require_token)):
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
        response = await asyncio.to_thread(redis_client.get, pet_key)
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
