import os
import re
import json
import time
from time import monotonic
import wave
import uuid
import logging
import signal
import asyncio
import fnmatch
import aiohttp
from bot import voice_ops
from bot.db import SQLiteDB, ensure_sqlite_pragmas, sweep_voice_responses
from bot.log_context import request_id_context
from bot.redis_client import blocking_redis_client, redis_client
from bot.config import GUILD_ID, VOICE_CHANNEL_ID
from bot.voice_jobs import VoiceRoom
from bot.constants import (
    WHISPER_QUEUE,
    WHISPER_INFLIGHT_QUEUE,
    WHISPER_DEAD_QUEUE,
    VOICE_RESPONSE_QUEUE,
    VOICE_NIC_RESPONSE_QUEUE,
    VOICE_CONTROL_DERF_QUEUE,
    VOICE_CONTROL_NIC_QUEUE,
)

logger = logging.getLogger(__name__)
VOICE_ROOM = VoiceRoom.from_payload({"guild_id": GUILD_ID, "channel_id": VOICE_CHANNEL_ID})

# Queue writes are fenced by the worker lease. Push before removing the source
# so an invalid destination key cannot lose the job even if the script errors.
_MOVE_JOB_LUA = """
if redis.call('GET', KEYS[3]) ~= ARGV[3] then return -1 end
if not redis.call('LPOS', KEYS[1], ARGV[1]) then return 0 end
redis.call('LPUSH', KEYS[2], ARGV[2])
local limit = tonumber(ARGV[4])
if limit > 0 then redis.call('LTRIM', KEYS[2], 0, limit - 1) end
redis.call('LREM', KEYS[1], 1, ARGV[1])
return 1
"""

_ACK_JOB_LUA = """
if redis.call('GET', KEYS[2]) ~= ARGV[2] then return -1 end
return redis.call('LREM', KEYS[1], 1, ARGV[1])
"""

_REAP_JOB_LUA = """
if redis.call('GET', KEYS[3]) ~= ARGV[1] then return -1 end
return redis.call('RPOPLPUSH', KEYS[1], KEYS[2])
"""

_PREPARE_DISPATCH_LUA = """
if redis.call('GET', KEYS[2]) ~= ARGV[3] then return false end
local pending = redis.call('GET', KEYS[1])
if pending then return pending end
redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[2])
return ARGV[1]
"""

_DISPATCH_LUA = """
if redis.call('GET', KEYS[7]) ~= ARGV[6] then return -1 end
local dispatched = redis.call('EXISTS', KEYS[3])
if not redis.call('LPOS', KEYS[1], ARGV[1]) then return 2 * dispatched end
if dispatched == 0 then
    local captured = tonumber(ARGV[7])
    local previous = tonumber(redis.call('GET', KEYS[6]) or '0')
    local now = redis.call('TIME')
    local expires = math.floor(captured / 1000) + tonumber(ARGV[4]) * 1000
    local current = tonumber(now[1]) * 1000 + math.floor(tonumber(now[2]) / 1000)
    redis.call('LPUSH', KEYS[2], ARGV[2])
    redis.call('SET', KEYS[3], '1', 'EX', ARGV[5])
    if captured > previous and expires > current then
        redis.call('SET', KEYS[5], ARGV[3], 'PXAT', expires)
        redis.call('SET', KEYS[6], ARGV[7], 'PXAT', expires)
    end
end
redis.call('LREM', KEYS[1], 1, ARGV[1])
redis.call('DEL', KEYS[4])
return 1 + dispatched
"""

# Outlive normal retries and cover a full day of captured audio by default.
_DISPATCH_TTL_S = 24 * 60 * 60
_DEAD_LETTER_LIMIT = 200

# Singleton lock: only one worker may consume whisper_queue. A second
# worker's reaper would steal in-flight jobs from the live one and produce
# duplicate transcripts/responses (double speech).
_WORKER_LOCK_KEY = "whisper_worker_lock"
# Generous TTL: the idle loop refreshes every ~10s (brpoplpush timeout),
# so 90s survives several missed cycles. The original 30s TTL raced the
# 30s brpoplpush block — on an empty queue the first refresh ran at the
# exact moment of expiry and always lost (lock lost -> worker exit).
_WORKER_LOCK_TTL_S = 90

# Refresh the lock TTL only if we still own it (never steal someone else's).
_LOCK_REFRESH_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('PEXPIRE', KEYS[1], ARGV[2])
end
return 0
"""

_LOCK_RELEASE_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""


class WorkerLeaseLost(Exception):
    pass


class WhisperRequestError(Exception):
    pass


async def _finish_redis_call_on_cancel(function, *args, **kwargs):
    """Wait for a thread that can acquire the lease or take a job before releasing it."""
    command = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(command)
    except asyncio.CancelledError:
        await asyncio.gather(command, return_exceptions=True)
        raise


def _remove_audio(audio_path: str | None) -> None:
    """Best-effort deletion of a transcribed wav (never raises)."""
    if not audio_path:
        return
    try:
        if os.path.exists(audio_path):
            os.remove(audio_path)
    except OSError:
        logger.warning(
            "whisper.audio_cleanup_failed path=%s", audio_path, exc_info=True
        )


def _ensure_logging_configured() -> None:
    """Ensure INFO logs are visible when whisper_worker is run standalone.

    If the parent process already configured logging, do not override it.
    """

    root = logging.getLogger()
    if root.handlers:
        return
    level_name = os.getenv("LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )


_DERF_NAMES = r"derf|derfbot|dorf|dwarf"
_NIC_NAMES = r"nic|nick|nicole|nikky|nik"
_BOT_NAMES = rf"\b(?:(?P<derf>{_DERF_NAMES})|(?P<nic>{_NIC_NAMES}))\b"
_NAME_PATTERN = re.compile(_BOT_NAMES, re.IGNORECASE)
_ADDRESS_PATTERN = re.compile(rf"(?:^|[.!?]\s+|\bhey\s+){_BOT_NAMES}", re.IGNORECASE)
_GENERIC_BOT_PATTERN = re.compile(r"\bbot\b", re.IGNORECASE)
_STOP_ADDRESSEE = rf"(?:{_DERF_NAMES}|{_NIC_NAMES}|bot)"
_STOP_COMMAND = re.compile(
    rf"(?:hey )?(?:(?P<leading>{_STOP_ADDRESSEE}) )?"
    r"(?:(?:can|could|would) you )?(?:please )?"
    r"(?:stop(?: (?:talking|speaking|it))?|shut ?up)"
    rf"(?: (?P<trailing>{_STOP_ADDRESSEE}))?(?: please)?",
    re.IGNORECASE,
)


def _wake_patterns():
    """Compile base wake names plus any runtime-configured aliases."""
    derf_aliases = voice_ops.get_wake_aliases("derf")
    nic_aliases = voice_ops.get_wake_aliases("nic")
    if not derf_aliases and not nic_aliases:
        return _NAME_PATTERN, _ADDRESS_PATTERN
    derf_names = _DERF_NAMES
    nic_names = _NIC_NAMES
    if derf_aliases:
        derf_names = "|".join(
            (derf_names, *(re.escape(alias) for alias in derf_aliases))
        )
    if nic_aliases:
        nic_names = "|".join(
            (nic_names, *(re.escape(alias) for alias in nic_aliases))
        )
    bot_names = rf"\b(?:(?P<derf>{derf_names})|(?P<nic>{nic_names}))\b"
    return (
        re.compile(bot_names, re.IGNORECASE),
        re.compile(rf"(?:^|[.!?]\s+|\bhey\s+){bot_names}", re.IGNORECASE),
    )


def _addressed_persona(text: str) -> str | None:
    # A single recording can contain several wake phrases. Use the last
    # direct address and ignore other names mentioned inside the request.
    try:
        name_pattern, address_pattern = _wake_patterns()
    except Exception:
        name_pattern, address_pattern = _NAME_PATTERN, _ADDRESS_PATTERN
    persona = None
    for address in address_pattern.finditer(text):
        persona = address.lastgroup
    if persona is not None:
        return persona
    if name := name_pattern.search(text):
        return name.lastgroup
    if _GENERIC_BOT_PATTERN.search(text):
        return "derf"
    return None


def _is_stop_command(text: str) -> bool:
    match = _STOP_COMMAND.fullmatch(" ".join(re.findall(r"\w+", text)))
    return match is not None and not (match["leading"] and match["trailing"])


def _prepare_dispatch(
    room,
    trace_id,
    user_id,
    persona,
    text,
    captured_at_us,
    *,
    is_stop,
    response_started_at_us=None,
    barge_in_capture_us=None,
):
    payload = {
        "message": text,
        "trace_id": trace_id,
        "user_id": user_id,
        "guild_id": room.guild_id,
        "channel_id": room.channel_id,
    }
    if is_stop:
        payload.update(action="stop", target=persona, stopped_at_us=captured_at_us)
        queue = VOICE_CONTROL_DERF_QUEUE if persona == "derf" else VOICE_CONTROL_NIC_QUEUE
    else:
        unique_id = uuid.uuid5(uuid.NAMESPACE_URL, f"dorf:voice-response:{trace_id}").hex
        started_at_us = (
            response_started_at_us if response_started_at_us is not None else captured_at_us
        )
        payload.update(unique_id=unique_id, started_at_us=started_at_us)
        if barge_in_capture_us is not None:
            # Keep the barge-in turn's original capture ordering for follow-up
            # session updates while starting its speech after the stop cutoff.
            payload["captured_at_us"] = barge_in_capture_us
        queue = VOICE_RESPONSE_QUEUE if persona == "derf" else VOICE_NIC_RESPONSE_QUEUE
    return queue, payload, persona


def _increment_metric(metric: str) -> None:
    try:
        voice_ops.increment_metric(metric)
    except Exception as exc:
        logger.warning(
            "voice.metric_failed metric=%s error=%s", metric, type(exc).__name__
        )


# Initialize the database
db = SQLiteDB()
db.create_table()


class WhisperClient:
    def __init__(self, session: aiohttp.ClientSession, *, url: str):
        self._session = session
        self._url = url

    async def get_text(
        self, audio_file_path: str, *, trace_id: str | None = None
    ) -> str:
        url = self._url
        headers = {
            "accept": "application/json",
        }
        started = time.perf_counter()
        try:
            form = aiohttp.FormData()
            with open(audio_file_path, "rb") as f:
                form.add_field(
                    "file",
                    f,
                    filename=os.path.basename(audio_file_path),
                    content_type="audio/wav",
                )
                async with self._session.post(
                    url, headers=headers, data=form
                ) as response:
                    elapsed_ms = int((time.perf_counter() - started) * 1000)
                    if response.status == 200:
                        json_response = await response.json()
                        text = (
                            json_response.get("text") if isinstance(json_response, dict) else None
                        )
                        if not isinstance(text, str):
                            raise WhisperRequestError("invalid_response")
                        logger.info(
                            "whisper.http_ok trace_id=%s status=%s elapsed_ms=%s text_len=%s",
                            trace_id,
                            response.status,
                            elapsed_ms,
                            len(text),
                        )
                        return text

                    body = await response.text()
                    logger.warning(
                        "whisper.http_error trace_id=%s status=%s elapsed_ms=%s body=%s",
                        trace_id,
                        response.status,
                        elapsed_ms,
                        (body[:500] + "…") if len(body) > 500 else body,
                    )
                    raise WhisperRequestError(f"http_{response.status}")
        except asyncio.TimeoutError as error:
            logger.warning("whisper.timeout trace_id=%s", trace_id)
            raise WhisperRequestError("timeout") from error
        except (aiohttp.ContentTypeError, ValueError) as error:
            raise WhisperRequestError("invalid_response") from error
        except aiohttp.ClientError as error:
            logger.warning("whisper.connection_error trace_id=%s error=%s", trace_id, error)
            raise WhisperRequestError("connection_error") from error


def _wav_info(path: str) -> dict:
    """Best-effort WAV metadata helper (runs in a thread)."""
    info: dict = {}
    try:
        with wave.open(path, "rb") as wf:
            frames = wf.getnframes()
            rate = wf.getframerate()
            info["channels"] = wf.getnchannels()
            info["sample_width"] = wf.getsampwidth()
            info["frame_rate"] = rate
            info["frames"] = frames
            if rate:
                info["duration_ms"] = int((frames / rate) * 1000)
    except Exception:
        return info
    return info


class WhisperWorker:
    def __init__(self):
        # Tunables (env override friendly)
        self._whisper_url = os.getenv("WHISPER_URL", "http://127.0.0.1:9191/inference")
        self._max_attempts = int(os.getenv("WHISPER_MAX_ATTEMPTS", "5"))
        self._retry_backoff_s = float(os.getenv("WHISPER_RETRY_BACKOFF_S", "1.0"))
        # How long a follow-up stays with the bot that answered the last
        # wake-word turn, without needing the wake word again.
        self._session_ttl_s = max(1, int(os.getenv("VOICE_SESSION_TTL_S", "60")))
        # A job stuck in inflight longer than this is considered stranded
        # (requeued by the periodic reaper). Must exceed the whisper HTTP timeout.
        self._lease_s = int(os.getenv("WHISPER_LEASE_S", "120"))
        # The hourly sweep removes old WAVs left by failed or abandoned jobs.
        self._audio_root = os.getenv("USER_AUDIO_DIR", "user_audio")
        self._retention_hours = float(
            os.getenv("USER_AUDIO_RETENTION_HOURS", "24")
        )
        self._lock_token = uuid.uuid4().hex

    async def _acquire_singleton_lock(self) -> None:
        acquired = await _finish_redis_call_on_cancel(
            redis_client.set,
            _WORKER_LOCK_KEY,
            self._lock_token,
            nx=True,
            ex=_WORKER_LOCK_TTL_S,
        )
        if not acquired:
            raise SystemExit(
                "Another whisper worker holds whisper_worker_lock; exiting to "
                "avoid duplicate transcription (see docs/improvement.md P1-10)."
            )
        logger.info("whisper.singleton_lock_acquired token=%s", self._lock_token)

    async def _refresh_singleton_lock(self) -> bool:
        """Refresh the lock TTL if we still own it. False = we lost it."""
        renewed = await asyncio.to_thread(
            redis_client.eval,
            _LOCK_REFRESH_LUA,
            1,
            _WORKER_LOCK_KEY,
            self._lock_token,
            _WORKER_LOCK_TTL_S * 1000,
        )
        return bool(renewed)

    async def _release_singleton_lock(self) -> None:
        await asyncio.to_thread(
            redis_client.eval, _LOCK_RELEASE_LUA, 1, _WORKER_LOCK_KEY, self._lock_token
        )

    async def _requeue_stranded_inflight(self) -> int:
        """Move jobs stranded in the inflight list back to the main queue.

        Jobs land in inflight via BRPOPLPUSH; if a previous worker crashed
        mid-job they used to stay there forever with no reaper.
        """
        moved = 0
        while True:
            raw = await asyncio.to_thread(
                redis_client.eval,
                _REAP_JOB_LUA,
                3,
                WHISPER_INFLIGHT_QUEUE,
                WHISPER_QUEUE,
                _WORKER_LOCK_KEY,
                self._lock_token,
            )
            if raw == -1:
                raise WorkerLeaseLost
            if not raw:
                break
            moved += 1
        if moved:
            logger.warning("whisper.inflight_requeued moved=%s", moved)
        return moved

    async def sweep_old_audio(self) -> None:
        """Delete captured utterance wavs older than the retention window.

        Unrouted utterances, whisper failures and dead-lettered jobs keep
        their wavs on disk forever (only the success paths unlink them);
        this hourly sweep bounds that growth.
        """
        deleted_files, deleted_bytes, deleted_dirs = await asyncio.to_thread(
            self._sweep_old_audio_sync
        )
        logger.info(
            "whisper.audio_sweep_done files=%s bytes=%s dirs=%s root=%s retention_h=%s",
            deleted_files,
            deleted_bytes,
            deleted_dirs,
            self._audio_root,
            self._retention_hours,
        )

    def _sweep_old_audio_sync(self) -> tuple[int, int, int]:
        """Walk the audio root, unlink stale chunk wavs, prune empty dirs.

        Returns (deleted_files, deleted_bytes, deleted_dirs). Runs in a
        thread; per-file failures are logged and skipped.
        """
        cutoff = time.time() - self._retention_hours * 3600.0
        # This worker is between claims. Concurrent capture only prepends
        # new files, so walking from the tail keeps offsets stable.
        protected = set()
        for queue in (WHISPER_QUEUE, WHISPER_INFLIGHT_QUEUE):
            for offset in range(0, redis_client.llen(queue), 500):
                for raw in redis_client.lrange(queue, -offset - 500, -offset - 1):
                    try:
                        item = json.loads(raw)
                    except ValueError:
                        continue
                    if isinstance(item, dict) and isinstance(item.get("audio_path"), str):
                        protected.add(os.path.abspath(item["audio_path"]))
        if redis_client.get(_WORKER_LOCK_KEY) != self._lock_token:
            raise WorkerLeaseLost

        root_abs = os.path.abspath(self._audio_root)
        deleted_files = 0
        deleted_bytes = 0
        deleted_dirs = 0
        for dirpath, _dirnames, filenames in os.walk(self._audio_root):
            for name in filenames:
                if not (
                    fnmatch.fnmatch(name, "chunk-*.wav")
                    or fnmatch.fnmatch(name, "*-original.wav")
                ):
                    continue
                path = os.path.join(dirpath, name)
                try:
                    st = os.stat(path)
                except OSError:
                    logger.warning(
                        "whisper.audio_sweep_stat_failed path=%s",
                        path,
                        exc_info=True,
                    )
                    continue
                if st.st_mtime >= cutoff or os.path.abspath(path) in protected:
                    continue
                try:
                    os.remove(path)
                except OSError:
                    logger.warning(
                        "whisper.audio_sweep_remove_failed path=%s",
                        path,
                        exc_info=True,
                    )
                    continue
                deleted_files += 1
                deleted_bytes += st.st_size
        # Prune user dirs the sweep emptied (deepest first). rmdir only
        # succeeds on empty dirs, so the root and non-empty dirs survive.
        for dirpath, _dirnames, _filenames in os.walk(
            self._audio_root, topdown=False
        ):
            if os.path.abspath(dirpath) == root_abs:
                continue
            try:
                os.rmdir(dirpath)
            except OSError:
                continue
            deleted_dirs += 1
        return deleted_files, deleted_bytes, deleted_dirs

    async def _sweep_history(self):
        try:
            await self.sweep_old_audio()
        except WorkerLeaseLost:
            raise
        except Exception:
            logger.exception("whisper.audio_sweep_failed")
        try:
            pruned = await asyncio.to_thread(
                sweep_voice_responses, "voice_responses.db", 30
            )
            if pruned:
                logger.info(
                    "whisper.voice_responses_sweep pruned=%s", pruned
                )
        except Exception:
            logger.exception("whisper.voice_responses_sweep_failed")
        try:
            # Lazy import: chromadb is heavy and the STT
            # worker otherwise never needs it.
            from bot.chroma import sweep_old_documents

            await sweep_old_documents(max_age_days=90)
        except Exception:
            logger.exception("whisper.chroma_sweep_failed")
        try:
            from bot.history import sweep_chat_history

            await asyncio.to_thread(sweep_chat_history)
        except Exception:
            logger.exception("whisper.chat_history_sweep_failed")

    async def process_audio(self):
        """Process audio paths from the Redis queue."""
        _ensure_logging_configured()
        # WAL + busy_timeout before anything touches the DBs (idempotent).
        ensure_sqlite_pragmas(("voice_responses.db",))
        # Connect to Redis
        logger.info("Connecting to Redis")
        if not await asyncio.to_thread(redis_client.ping):
            raise ConnectionError("Failed to connect to Redis.")
        await self._acquire_singleton_lock()
        # Refresh immediately: the acquire TTL clock is already running and
        # the first loop iteration may block for the full brpoplpush timeout.
        if not await self._refresh_singleton_lock():
            raise WorkerLeaseLost
        await self._requeue_stranded_inflight()
        try:
            qlen = await asyncio.to_thread(redis_client.llen, WHISPER_QUEUE)
        except Exception:
            qlen = "?"
        logger.info(
            "Connected to Redis successfully. whisper_url=%s queue=%s inflight=%s dead=%s initial_len=%s",
            self._whisper_url,
            WHISPER_QUEUE,
            WHISPER_INFLIGHT_QUEUE,
            WHISPER_DEAD_QUEUE,
            qlen,
        )

        timeout = aiohttp.ClientTimeout(total=60)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            whisper_client = WhisperClient(session, url=self._whisper_url)
            last_job_time = monotonic()
            last_idle_log = 0.0
            next_sweep = last_job_time + 10.0
            next_reap = last_job_time + self._lease_s
            while True:
                raw_value = path_info = None
                try:
                    # Between claims a singleton worker owns no active job.
                    # Run maintenance here even when the queue never empties.
                    now = monotonic()
                    if now >= next_reap:
                        next_reap = now + self._lease_s
                        await self._requeue_stranded_inflight()
                    if now >= next_sweep:
                        next_sweep = now + 3600.0
                        if not await self._refresh_singleton_lock():
                            raise WorkerLeaseLost
                        await self._sweep_history()
                        if not await self._refresh_singleton_lock():
                            raise WorkerLeaseLost

                    raw_value = await _finish_redis_call_on_cancel(
                        blocking_redis_client.brpoplpush,
                        WHISPER_QUEUE,
                        WHISPER_INFLIGHT_QUEUE,
                        10,
                    )

                    if not raw_value:
                        now = monotonic()
                        if not await self._refresh_singleton_lock():
                            raise WorkerLeaseLost
                        # Heartbeat: show queue length periodically when idle.
                        if now - last_idle_log >= 30.0:
                            try:
                                qlen = await asyncio.to_thread(
                                    redis_client.llen, WHISPER_QUEUE
                                )
                                inflight_len = await asyncio.to_thread(
                                    redis_client.llen, WHISPER_INFLIGHT_QUEUE
                                )
                            except Exception:
                                qlen = "?"
                                inflight_len = "?"
                            idle_for = (
                                int(now - last_job_time) if last_job_time else None
                            )
                            logger.info(
                                "whisper.idle queue=%s len=%s inflight_len=%s idle_for_s=%s",
                                WHISPER_QUEUE,
                                qlen,
                                inflight_len,
                                idle_for,
                            )
                            last_idle_log = now
                        continue

                    # Value contains JSON metadata.
                    logger.info(
                        "whisper.dequeue queue=%s inflight=%s bytes=%s",
                        WHISPER_QUEUE,
                        WHISPER_INFLIGHT_QUEUE,
                        len(raw_value) if raw_value else 0,
                    )

                    last_job_time = monotonic()
                    # Refresh the lease before starting the transcription request.
                    if not await self._refresh_singleton_lock():
                        logger.error(
                            "whisper.singleton_lock_lost — another worker took over; exiting."
                        )
                        return

                    try:
                        path_info = json.loads(raw_value)
                    except json.JSONDecodeError as e:
                        logger.warning(
                            "whisper.bad_json error=%s raw=%s",
                            e,
                            ((raw_value[:500] + "…") if len(raw_value) > 500 else raw_value),
                        )
                        # Drop poison pill from inflight.
                        await self._ack_job(raw_value)
                        continue

                    if not isinstance(path_info, dict):
                        logger.warning("whisper.invalid_job_payload")
                        await self._ack_job(raw_value)
                        continue
                    correlation_id = path_info.get("trace_id") or path_info.get("unique_id")
                    with request_id_context(str(correlation_id) if correlation_id else None):
                        await self._process_job(whisper_client, raw_value, path_info)
                except WorkerLeaseLost:
                    logger.warning(
                        "whisper.singleton_lock_lost; leaving in-flight job for recovery"
                    )
                    return
                except Exception:
                    logger.exception("whisper.job_failed")
                    if raw_value is not None and isinstance(path_info, dict):
                        try:
                            await self._retry_job(raw_value, path_info, "processing_failed")
                        except WorkerLeaseLost:
                            logger.warning(
                                "whisper.singleton_lock_lost; leaving in-flight job for recovery"
                            )
                            return
                        except Exception:
                            logger.exception(
                                "whisper.retry_failed; in-flight job remains recoverable"
                            )
                    await asyncio.sleep(0.25)

    async def _ack_job(self, raw_value) -> bool:
        result = await asyncio.to_thread(
            redis_client.eval,
            _ACK_JOB_LUA,
            2,
            WHISPER_INFLIGHT_QUEUE,
            _WORKER_LOCK_KEY,
            raw_value,
            self._lock_token,
        )
        if result == -1:
            raise WorkerLeaseLost
        return bool(result)

    async def _discard_audio(self, raw_value, audio_path: str) -> None:
        if await self._ack_job(raw_value):
            _remove_audio(audio_path)

    async def _retry_job(self, raw_value, path_info, reason):
        attempt = int(path_info.get("attempt", 1) or 1)
        if attempt < self._max_attempts:
            destination = WHISPER_QUEUE
            updated = {**path_info, "attempt": attempt + 1, "last_error": reason}
        else:
            destination = WHISPER_DEAD_QUEUE
            updated = {**path_info, "attempt": attempt, "dead_reason": reason}

        moved = await asyncio.to_thread(
            redis_client.eval,
            _MOVE_JOB_LUA,
            3,
            WHISPER_INFLIGHT_QUEUE,
            destination,
            _WORKER_LOCK_KEY,
            raw_value,
            json.dumps(updated),
            self._lock_token,
            _DEAD_LETTER_LIMIT if destination == WHISPER_DEAD_QUEUE else 0,
        )
        if moved == -1:
            raise WorkerLeaseLost
        if moved:
            logger.warning(
                "whisper.job_moved trace_id=%s attempt=%s destination=%s reason=%s",
                path_info.get("trace_id"),
                attempt,
                destination,
                reason,
            )

    async def _barge_in_mode(self) -> str:
        try:
            return await asyncio.to_thread(voice_ops.get_barge_in_mode)
        except Exception as exc:
            logger.warning(
                "voice.barge_in_error reason=config error=%s", type(exc).__name__
            )
            return voice_ops.BARGE_IN_MODE_DEFAULT

    async def _publish_barge_in_stop(
        self,
        room,
        *,
        trace_id,
        user_id,
        playing_persona,
        stopped_at_us,
    ) -> bool:
        queue = (
            VOICE_CONTROL_DERF_QUEUE
            if playing_persona == "derf"
            else VOICE_CONTROL_NIC_QUEUE
        )
        payload = {
            "trace_id": trace_id,
            "user_id": user_id,
            "guild_id": room.guild_id,
            "channel_id": room.channel_id,
            "action": "stop",
            "target": playing_persona,
            "stopped_at_us": stopped_at_us,
            "barge_in": True,
        }
        marker_key = f"voice_barge_in_stop:{trace_id}"
        try:
            if await asyncio.to_thread(redis_client.get, _WORKER_LOCK_KEY) != self._lock_token:
                raise WorkerLeaseLost
            if await asyncio.to_thread(redis_client.get, marker_key) is not None:
                return False
            await asyncio.to_thread(redis_client.lpush, queue, json.dumps(payload))
            setter = getattr(redis_client, "set", None)
            if callable(setter):
                try:
                    await asyncio.to_thread(
                        setter, marker_key, "1", ex=_DISPATCH_TTL_S
                    )
                except TypeError:
                    await asyncio.to_thread(setter, marker_key, "1")
        except WorkerLeaseLost:
            raise
        except Exception as exc:
            logger.warning(
                "voice.barge_in_error trace_id=%s user_id=%s persona=%s error=%s",
                trace_id,
                user_id,
                playing_persona,
                type(exc).__name__,
            )
            _increment_metric("barge_in_errors")
            return False
        return True

    async def _process_job(self, whisper_client, raw_value, path_info):
        audio_path = path_info.get("audio_path")
        user_id = path_info.get("user_id")
        room = VoiceRoom.from_payload(path_info, fallback=VOICE_ROOM)
        if (
            not user_id
            or not isinstance(audio_path, str)
            or not audio_path
            or room is None
            or room != VOICE_ROOM
        ):
            logger.info("whisper.invalid_job trace_id=%s room=%s", path_info.get("trace_id"), room)
            if await self._ack_job(raw_value) and user_id and isinstance(audio_path, str):
                _remove_audio(audio_path)
            return

        trace_id = (
            path_info.get("trace_id")
            or uuid.uuid5(uuid.NAMESPACE_URL, f"dorf:voice-audio:{audio_path}").hex
        )
        pending_key = f"voice_dispatch_pending:{trace_id}"
        done_key = f"voice_dispatched:{trace_id}"
        session_key = f"voice_session:{room.guild_id}:{room.channel_id}:{user_id}"
        session_time_key = f"{session_key}:captured_at_us"
        pending, done = await asyncio.to_thread(redis_client.mget, [pending_key, done_key])
        if done is not None:
            # A replay of an already committed job can arrive without its WAV.
            await self._discard_audio(raw_value, audio_path)
            logger.info("whisper.duplicate_suppressed trace_id=%s", trace_id)
            return

        if await asyncio.to_thread(voice_ops.is_user_opted_out, user_id):
            logger.info(
                "whisper.optout_discarded trace_id=%s user_id=%s",
                trace_id,
                user_id,
            )
            _increment_metric("transcription_optout")
            await self._discard_audio(raw_value, audio_path)
            return

        if pending is None:
            try:
                audio_stat = os.stat(audio_path)
            except FileNotFoundError:
                logger.warning("whisper.missing_audio trace_id=%s path=%s", trace_id, audio_path)
                await self._ack_job(raw_value)
                return

            wav_meta = await asyncio.to_thread(_wav_info, audio_path)
            logger.info(
                "whisper.job trace_id=%s user_id=%s room=%s path=%s size_bytes=%s wav=%s",
                trace_id,
                user_id,
                room,
                audio_path,
                audio_stat.st_size,
                wav_meta,
            )
            try:
                text = (await whisper_client.get_text(audio_path, trace_id=trace_id)).strip()
            except WhisperRequestError as error:
                _increment_metric("transcriptions_failed")
                await self._retry_job(raw_value, path_info, str(error))
                await asyncio.sleep(self._retry_backoff_s)
                return
            if not text:
                logger.info("whisper.no_speech trace_id=%s", trace_id)
                _increment_metric("transcriptions_empty")
                await self._discard_audio(raw_value, audio_path)
                return
            _increment_metric("transcriptions_ok")

            # Old payloads use WAV mtime, preserving their cutoff across retries.
            captured_at_us = path_info.get("captured_at_us") or audio_stat.st_mtime_ns // 1_000
            is_stop = _is_stop_command(text)
            playing_persona = path_info.get("playing_persona")
            if playing_persona not in ("derf", "nic"):
                playing_persona = None
            barge_in = False
            if playing_persona and not is_stop:
                mode = await self._barge_in_mode()
                if mode != voice_ops.BARGE_IN_MODE_BARGE_IN:
                    logger.info("whisper.playback_audio_ignored trace_id=%s", trace_id)
                    await self._discard_audio(raw_value, audio_path)
                    return
                barge_in = True
                _increment_metric("barge_in_detected")
                logger.info(
                    "voice.barge_in_detected trace_id=%s user_id=%s persona=%s",
                    trace_id,
                    user_id,
                    playing_persona,
                )
                # Stop the old playback before routing/dispatching the new
                # turn. The cutoff is at captured_at_us; the new response
                # starts one microsecond later so the stop cannot cancel it.
                published = await self._publish_barge_in_stop(
                    room,
                    trace_id=trace_id,
                    user_id=user_id,
                    playing_persona=playing_persona,
                    stopped_at_us=captured_at_us,
                )
                if published:
                    _increment_metric("barge_in_stopped")
                    logger.info(
                        "voice.barge_in_stopped trace_id=%s user_id=%s persona=%s stopped_at_us=%s",
                        trace_id,
                        user_id,
                        playing_persona,
                        captured_at_us,
                    )

            persona = _addressed_persona(text)
            if persona is None and playing_persona:
                persona = playing_persona
            if persona is None:
                persona, last_capture = await asyncio.to_thread(
                    redis_client.mget, [session_key, session_time_key]
                )
                if last_capture is not None and captured_at_us < int(last_capture):
                    persona = None
            if persona not in ("derf", "nic"):
                if barge_in:
                    _increment_metric("barge_in_unrouted")
                    logger.info(
                        "voice.barge_in_unrouted trace_id=%s user_id=%s persona=%s reason=no_persona",
                        trace_id,
                        user_id,
                        playing_persona,
                    )
                logger.info("whisper.unrouted trace_id=%s reason=no_bot_name", trace_id)
                await self._discard_audio(raw_value, audio_path)
                return

            response_started_at_us = None
            barge_in_capture_us = None
            if barge_in:
                response_started_at_us = captured_at_us + 1
                barge_in_capture_us = captured_at_us

            dispatch = _prepare_dispatch(
                room,
                trace_id,
                user_id,
                persona,
                text,
                captured_at_us,
                is_stop=is_stop,
                response_started_at_us=response_started_at_us,
                barge_in_capture_us=barge_in_capture_us,
            )
            pending = await asyncio.to_thread(
                redis_client.eval,
                _PREPARE_DISPATCH_LUA,
                2,
                pending_key,
                _WORKER_LOCK_KEY,
                json.dumps(dispatch),
                _DISPATCH_TTL_S,
                self._lock_token,
            )
            if not pending:
                raise WorkerLeaseLost

        queue, payload, persona = json.loads(pending)
        if queue in (VOICE_RESPONSE_QUEUE, VOICE_NIC_RESPONSE_QUEUE):
            await asyncio.to_thread(db.insert_entry, user_id, payload["message"], trace_id=trace_id)

        session_ttl_s = await asyncio.to_thread(
            voice_ops.get_session_ttl_s, default=self._session_ttl_s
        )
        if queue in (VOICE_CONTROL_DERF_QUEUE, VOICE_CONTROL_NIC_QUEUE):
            dispatch_time_us = payload["stopped_at_us"]
        else:
            dispatch_time_us = payload.get("captured_at_us")
            if dispatch_time_us is None:
                dispatch_time_us = payload["started_at_us"]
        result = await asyncio.to_thread(
            redis_client.eval,
            _DISPATCH_LUA,
            7,
            WHISPER_INFLIGHT_QUEUE,
            queue,
            done_key,
            pending_key,
            session_key,
            session_time_key,
            _WORKER_LOCK_KEY,
            raw_value,
            json.dumps(payload),
            persona,
            session_ttl_s,
            _DISPATCH_TTL_S,
            self._lock_token,
            dispatch_time_us,
        )
        if result == -1:
            raise WorkerLeaseLost
        if result:
            _remove_audio(audio_path)
            logger.info(
                "whisper.dispatch trace_id=%s queue=%s duplicate=%s",
                trace_id,
                queue,
                result == 2,
            )


async def _amain(worker: "WhisperWorker"):
    loop = asyncio.get_running_loop()
    task = asyncio.create_task(worker.process_audio())
    # systemd sends SIGTERM; ./kill sends TERM/INT. Cancel the loop instead of
    # dying mid-job (the inflight entry is then requeued by the next worker).
    def request_stop():
        if not task.cancelling():
            task.cancel()

    signals = (signal.SIGINT, signal.SIGTERM)
    for sig in signals:
        loop.add_signal_handler(sig, request_stop)
    try:
        await task
    except asyncio.CancelledError:
        logger.info("whisper worker stopped by signal.")
    finally:
        try:
            await worker._release_singleton_lock()
        except Exception:
            logger.exception("whisper.singleton_lock_release_failed")
        finally:
            for sig in signals:
                loop.remove_signal_handler(sig)


def main():
    worker = WhisperWorker()
    asyncio.run(_amain(worker))


if __name__ == "__main__":
    main()
