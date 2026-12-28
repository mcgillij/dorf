"""Persistent Redis-backed image job metadata, quota, ETA and history.

The Discord cog keeps its single in-memory consumer queue for attachment
objects and Discord contexts, while this module stores durable job metadata,
bounded queue positions/ETA, per-user fixed-window quotas, cancellations and
recent-output history in Redis. Only small metadata is stored; binary
attachments and generated images never enter Redis or logs.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import shlex
import time
from dataclasses import dataclass

from bot import constants, server_config
from bot.contract import CONTRACT
from bot.redis_client import redis_client

logger = logging.getLogger(__name__)

_LIMITS = CONTRACT.get("limits") or {}
PROMPT_MAX_CHARS = 1000
NEGATIVE_MAX_CHARS = 500
MIN_IMAGE_DIMENSION = 64
MAX_IMAGE_DIMENSION = 1536
SIZE_MULTIPLE = 8
MAX_SEED = 2**63 - 1
DEFAULT_IMAGE_SIZE = (512, 512)

_SIZE_RE = re.compile(r"^(\d{2,4})\s*[xX*]\s*(\d{2,4})$")
_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


def _env_int(name: str, default: int, *, minimum: int = 0) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        return default
    return max(minimum, value)


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    value = raw.strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    return default


def quota_per_hour(guild_id=None) -> int:
    return server_config.get_image_quota_per_hour(guild_id)


def quota_per_day(guild_id=None) -> int:
    return server_config.get_image_quota_per_day(guild_id)


def queue_max() -> int:
    return max(
        1,
        _env_int(
            "IMAGE_QUEUE_MAX",
            int(_LIMITS.get("image_queue_max", 20)),
            minimum=1,
        ),
    )


def job_ttl_s() -> int:
    return max(
        1,
        _env_int(
            "IMAGE_JOB_TTL_S",
            int(_LIMITS.get("image_job_ttl_s", 3600)),
            minimum=1,
        ),
    )


def history_ttl_s() -> int:
    return max(
        1,
        _env_int(
            "IMAGE_HISTORY_TTL_S",
            int(_LIMITS.get("image_history_ttl_s", 86400)),
            minimum=1,
        ),
    )


def history_max() -> int:
    return max(
        1,
        _env_int(
            "IMAGE_HISTORY_MAX",
            int(_LIMITS.get("image_history_max", 20)),
            minimum=1,
        ),
    )


def eta_default_s() -> float:
    return max(
        1.0,
        _env_int(
            "IMAGE_ETA_DEFAULT_S",
            int(_LIMITS.get("image_eta_default_s", 45)),
            minimum=1,
        ),
    )


def eta_min_s() -> float:
    return max(
        1.0,
        _env_int(
            "IMAGE_ETA_MIN_S",
            int(_LIMITS.get("image_eta_min_s", 5)),
            minimum=1,
        ),
    )


def eta_max_s() -> float:
    return max(
        eta_min_s(),
        _env_int(
            "IMAGE_ETA_MAX_S",
            int(_LIMITS.get("image_eta_max_s", 1800)),
            minimum=1,
        ),
    )


def eta_window() -> int:
    return max(
        1,
        _env_int(
            "IMAGE_ETA_WINDOW",
            int(_LIMITS.get("image_eta_window", 20)),
            minimum=1,
        ),
    )


def allow_guild_images(guild_id=None) -> bool:
    """Guild image commands are opt-in; the safe default preserves DM-only."""
    return server_config.get_image_allow_guild(guild_id)


def allow_dm_images(guild_id=None) -> bool:
    return server_config.get_image_allow_dm(guild_id)


def image_location_error(*, in_guild: bool, guild_id=None) -> str | None:
    if in_guild and not allow_guild_images(guild_id):
        return "This command can only be used in DMs."
    if not in_guild and not allow_dm_images(guild_id):
        return "Image generation is disabled in direct messages."
    return None


def _parse_bool(raw: str) -> bool:
    return str(raw).strip().lower() in _TRUE


@dataclass(frozen=True)
class ImageOptions:
    seed: int | None = None
    width: int | None = None
    height: int | None = None
    negative: str | None = None

    @property
    def size(self) -> tuple[int, int] | None:
        if self.width is None or self.height is None:
            return None
        return (self.width, self.height)

    def as_dict(self) -> dict:
        return {
            "seed": self.seed,
            "width": self.width,
            "height": self.height,
            "negative": self.negative,
        }

    @classmethod
    def from_dict(cls, data) -> "ImageOptions":
        if not isinstance(data, dict):
            return cls()
        return cls(
            seed=data.get("seed") if isinstance(data.get("seed"), int) else None,
            width=data.get("width") if isinstance(data.get("width"), int) else None,
            height=data.get("height") if isinstance(data.get("height"), int) else None,
            negative=(
                data.get("negative")
                if isinstance(data.get("negative"), str) and data.get("negative")
                else None
            ),
        )


def _parse_seed(value: str) -> int:
    try:
        seed = int(str(value).strip(), 10)
    except (TypeError, ValueError):
        raise ValueError("--seed must be a whole number.") from None
    if seed < 0 or seed > MAX_SEED:
        raise ValueError(f"--seed must be between 0 and {MAX_SEED}.")
    return seed


def _parse_size(value: str) -> tuple[int, int]:
    match = _SIZE_RE.fullmatch(str(value).strip())
    if not match:
        raise ValueError("--size must look like 512x512.")
    width, height = int(match.group(1)), int(match.group(2))
    for dimension in (width, height):
        if dimension < MIN_IMAGE_DIMENSION or dimension > MAX_IMAGE_DIMENSION:
            raise ValueError(
                f"--size must be between {MIN_IMAGE_DIMENSION} and "
                f"{MAX_IMAGE_DIMENSION} pixels."
            )
        if dimension % SIZE_MULTIPLE:
            raise ValueError(
                f"--size dimensions must be multiples of {SIZE_MULTIPLE}."
            )
    return width, height


def _parse_negative(value: str) -> str:
    text = str(value).strip()
    if not text:
        raise ValueError("--negative needs a prompt.")
    if len(text) > NEGATIVE_MAX_CHARS:
        raise ValueError(
            f"--negative must be at most {NEGATIVE_MAX_CHARS} characters."
        )
    return text


def parse_image_command(raw: str) -> tuple[str, ImageOptions]:
    """Parse ``!img`` prompt and ``--seed``/``--size``/``--negative`` options."""
    try:
        tokens = shlex.split(raw or "")
    except ValueError:
        raise ValueError("Invalid quoting in image command.") from None
    prompt_parts: list[str] = []
    seed = None
    size = None
    negative = None
    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        key = None
        value = None
        if token.startswith("--"):
            if "=" in token:
                key, value = token[2:].split("=", 1)
            elif token in ("--seed", "--size", "--negative"):
                key = token[2:]
                if index >= len(tokens):
                    raise ValueError(f"--{key} needs a value.")
                value = tokens[index]
                index += 1
            else:
                raise ValueError(f"Unknown option: {token}")
        else:
            prompt_parts.append(token)
            continue
        normalized = key.strip().lower()
        if normalized == "seed":
            seed = _parse_seed(value)
        elif normalized == "size":
            size = _parse_size(value)
        elif normalized == "negative":
            negative = _parse_negative(value)
        else:
            raise ValueError(f"Unknown option: --{key}")
    prompt = " ".join(prompt_parts).strip()
    if not prompt:
        raise ValueError(
            "Give a prompt: !img <prompt> [--seed N] [--size WxH] [--negative \"text\"]"
        )
    if len(prompt) > PROMPT_MAX_CHARS:
        raise ValueError(f"Image prompt must be at most {PROMPT_MAX_CHARS} characters.")
    width, height = size if size else (None, None)
    return prompt, ImageOptions(
        seed=seed, width=width, height=height, negative=negative
    )


def apply_image_options(workflow: dict, options: ImageOptions | None) -> dict:
    """Apply validated options to the known text-to-image workflow nodes."""
    if not options:
        return workflow
    if options.seed is not None and "3" in workflow:
        workflow["3"].setdefault("inputs", {})["seed"] = options.seed
    if options.size and "5" in workflow:
        workflow["5"].setdefault("inputs", {}).update(
            {"width": options.width, "height": options.height}
        )
    if options.negative is not None and "7" in workflow:
        workflow["7"].setdefault("inputs", {})["text"] = negative_text(options.negative)
    return workflow


def negative_text(value: str) -> str:
    return str(value)


def _now(now: float | None) -> float:
    return float(time.time() if now is None else now)


def _json(value) -> dict:
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    if not isinstance(value, str) or not value:
        return {}
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _coerce_user(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if parsed > 0 else None


class ImageJobStore:
    """Metadata operations over a Redis subset that is easy to fake in tests."""

    def __init__(self, redis=None):
        self.redis = redis if redis is not None else redis_client

    @staticmethod
    def _job_key(job_id: str) -> str:
        return f"{constants.IMAGE_JOB_KEY_PREFIX}:{job_id}"

    @property
    def _queue_key(self) -> str:
        return constants.IMAGE_JOB_QUEUE_KEY

    @property
    def _seq_key(self) -> str:
        return constants.IMAGE_JOB_SEQ_KEY

    @staticmethod
    def _quota_key(user_id: int, window: str, bucket: int) -> str:
        return f"{constants.IMAGE_JOB_QUOTA_PREFIX}:{user_id}:{window}:{bucket}"

    @staticmethod
    def _history_key(user_id: int) -> str:
        return f"{constants.IMAGE_JOB_HISTORY_PREFIX}:{user_id}"

    @property
    def _duration_key(self) -> str:
        return constants.IMAGE_JOB_DURATION_KEY

    # -- Queue / metadata -------------------------------------------------

    def _prune_queue(self) -> int:
        try:
            items = self.redis.lrange(self._queue_key, 0, -1) or []
        except Exception:
            return 0
        keep = []
        for raw in items:
            job_id = raw.decode() if isinstance(raw, bytes) else str(raw)
            job = self.get_job(job_id)
            if job and job.get("status") == "queued":
                keep.append(job_id)
            else:
                try:
                    self.redis.lrem(self._queue_key, 0, raw)
                except Exception:
                    pass
        return len(keep)

    def get_job(self, job_id: str) -> dict | None:
        if not isinstance(job_id, str) or not job_id:
            return None
        try:
            job = _json(self.redis.get(self._job_key(job_id)))
        except Exception:
            return None
        return job or None

    def _save_job(self, job: dict, *, ttl: int | None = None) -> None:
        job["updated_at"] = _now(job.get("updated_at"))
        self.redis.set(
            self._job_key(job["job_id"]),
            json.dumps(job),
            ex=max(1, int(ttl if ttl is not None else job_ttl_s())),
        )

    def quota_usage(
        self, user_id, *, now: float | None = None, guild_id=None
    ) -> dict:
        uid = _coerce_user(user_id)
        hour_limit = quota_per_hour(guild_id)
        day_limit = quota_per_day(guild_id)
        if uid is None:
            return {
                "limited": False,
                "hour_limit": hour_limit,
                "day_limit": day_limit,
                "hour_used": 0,
                "day_used": 0,
                "hour_remaining": hour_limit,
                "day_remaining": day_limit,
                "reset_in_seconds": 0,
            }
        timestamp = _now(now)
        hour_bucket = int(timestamp // 3600)
        day_bucket = int(timestamp // 86400)
        hour_used = int(self.redis.get(self._quota_key(uid, "hour", hour_bucket)) or 0)
        day_used = int(self.redis.get(self._quota_key(uid, "day", day_bucket)) or 0)
        hour_remaining = (
            max(0, hour_limit - hour_used) if hour_limit > 0 else math.inf
        )
        day_remaining = max(0, day_limit - day_used) if day_limit > 0 else math.inf
        reset_hour = max(1, 3600 - int(timestamp % 3600))
        reset_day = max(1, 86400 - int(timestamp % 86400))
        reset_in = reset_hour if hour_limit > 0 and hour_remaining <= 0 else reset_day
        if hour_limit > 0 and day_limit > 0:
            if hour_remaining <= 0:
                reset_in = reset_hour
            elif day_remaining <= 0:
                reset_in = reset_day
        limited = (hour_limit > 0 and hour_remaining <= 0) or (
            day_limit > 0 and day_remaining <= 0
        )
        return {
            "limited": limited,
            "hour_limit": hour_limit,
            "day_limit": day_limit,
            "hour_used": hour_used,
            "day_used": day_used,
            "hour_remaining": hour_remaining if hour_remaining != math.inf else None,
            "day_remaining": day_remaining if day_remaining != math.inf else None,
            "reset_in_seconds": reset_in,
        }

    def reserve_quota(
        self, user_id, *, now: float | None = None, guild_id=None
    ) -> tuple[bool, dict]:
        """Atomically-ish reserve one hourly and daily quota slot in Redis."""
        uid = _coerce_user(user_id)
        if uid is None:
            usage = self.quota_usage(None, now=now, guild_id=guild_id)
            return True, usage
        timestamp = _now(now)
        hour_bucket = int(timestamp // 3600)
        day_bucket = int(timestamp // 86400)
        hour_key = self._quota_key(uid, "hour", hour_bucket)
        day_key = self._quota_key(uid, "day", day_bucket)
        hour_limit = quota_per_hour(guild_id)
        day_limit = quota_per_day(guild_id)
        if hour_limit > 0 and int(self.redis.get(hour_key) or 0) >= hour_limit:
            usage = self.quota_usage(uid, now=timestamp, guild_id=guild_id)
            usage["rejected_window"] = "hour"
            return False, usage
        if day_limit > 0 and int(self.redis.get(day_key) or 0) >= day_limit:
            usage = self.quota_usage(uid, now=timestamp, guild_id=guild_id)
            usage["rejected_window"] = "day"
            return False, usage
        if hour_limit > 0:
            self.redis.incr(hour_key)
            self.redis.expire(hour_key, 3600 + 60)
        if day_limit > 0:
            self.redis.incr(day_key)
            self.redis.expire(day_key, 86400 + 60)
        return True, self.quota_usage(uid, now=timestamp, guild_id=guild_id)

    def admit_job(
        self,
        *,
        user_id=None,
        guild_id=None,
        channel_id=None,
        message_id=None,
        task_type: str = "img",
        prompt: str | None = None,
        options: ImageOptions | None = None,
        charge_quota: bool = True,
        now: float | None = None,
    ) -> dict:
        """Persist a new queued job or return a bounded rejection reason."""
        timestamp = _now(now)
        depth = self._prune_queue()
        limit = queue_max()
        if depth >= limit:
            return {
                "admitted": False,
                "reason": "queue_full",
                "message": "The image queue is full, try again in a bit.",
                "queue_depth": depth,
            }
        uid = _coerce_user(user_id)
        if charge_quota and uid is not None:
            allowed, usage = self.reserve_quota(
                uid, now=timestamp, guild_id=guild_id
            )
            if not allowed:
                return {
                    "admitted": False,
                    "reason": "quota",
                    "message": (
                        "Image generation quota reached: "
                        f"{usage['hour_used']}/{usage['hour_limit']} per hour, "
                        f"{usage['day_used']}/{usage['day_limit']} per day. "
                        f"Try again in about {usage['reset_in_seconds']}s."
                    ),
                    "quota": usage,
                }
        try:
            seq = int(self.redis.incr(self._seq_key))
        except Exception as exc:
            logger.warning("image_job.sequence_failed error=%s", type(exc).__name__)
            return {
                "admitted": False,
                "reason": "unavailable",
                "message": "Could not queue the image request right now.",
            }
        job_id = f"img-{seq}"
        job = {
            "job_id": job_id,
            "user_id": uid,
            "guild_id": _coerce_user(guild_id),
            "channel_id": _coerce_user(channel_id),
            "message_id": _coerce_user(message_id),
            "task_type": str(task_type or "img")[:32],
            "prompt": (str(prompt)[:PROMPT_MAX_CHARS] if prompt is not None else None),
            "options": (options or ImageOptions()).as_dict(),
            "status": "queued",
            "cancel_requested": False,
            "created_at": timestamp,
            "updated_at": timestamp,
            "started_at": None,
            "finished_at": None,
            "duration_ms": None,
            "error": None,
            "output_count": 0,
        }
        try:
            self.redis.set(
                self._job_key(job_id), json.dumps(job), ex=job_ttl_s()
            )
            self.redis.rpush(self._queue_key, job_id)
            self.redis.expire(self._queue_key, job_ttl_s())
        except Exception as exc:
            logger.warning("image_job.persist_failed error=%s", type(exc).__name__)
            return {
                "admitted": False,
                "reason": "unavailable",
                "message": "Could not queue the image request right now.",
            }
        status = self.job_status(job_id, now=timestamp)
        return {
            "admitted": True,
            "reason": None,
            "job_id": job_id,
            "job": job,
            "position": status.get("position"),
            "eta_seconds": status.get("eta_seconds"),
            "queue_depth": status.get("queue_depth"),
        }

    def _average_duration_s(self) -> float:
        try:
            values = self.redis.lrange(self._duration_key, 0, -1) or []
        except Exception:
            values = []
        parsed = []
        for raw in values:
            try:
                text = raw.decode() if isinstance(raw, bytes) else str(raw)
                value = float(text)
            except (TypeError, ValueError):
                continue
            if math.isfinite(value) and value > 0:
                parsed.append(min(value, eta_max_s()))
        if not parsed:
            return eta_default_s()
        return sum(parsed) / len(parsed)

    def _eta_for_position(self, position: int) -> int:
        average = self._average_duration_s()
        estimate = max(1, int(position)) * average
        bounded = max(eta_min_s(), min(eta_max_s(), estimate))
        return int(round(bounded))

    def job_status(self, job_id: str, *, now: float | None = None) -> dict | None:
        job = self.get_job(job_id)
        if not job:
            return None
        depth = self._prune_queue()
        status = job.get("status")
        position = None
        eta = None
        if status == "queued":
            try:
                queue = self.redis.lrange(self._queue_key, 0, -1) or []
            except Exception:
                queue = []
            positions = [
                raw.decode() if isinstance(raw, bytes) else str(raw)
                for raw in queue
            ]
            if job_id in positions:
                position = positions.index(job_id) + 1
            else:
                position = max(1, len(positions) + 1)
            eta = self._eta_for_position(position)
        elif status == "processing":
            position = 0
            eta = self._eta_for_position(1)
        result = dict(job)
        result.update({
            "position": position,
            "eta_seconds": eta,
            "queue_depth": depth,
            "hour_limit": quota_per_hour(job.get("guild_id")),
            "day_limit": quota_per_day(job.get("guild_id")),
        })
        return result

    def start_job(self, job_id: str, *, now: float | None = None) -> dict | None:
        job = self.get_job(job_id)
        if not job:
            return None
        if job.get("status") != "queued":
            return job
        timestamp = _now(now)
        job["status"] = "processing"
        job["started_at"] = timestamp
        job["updated_at"] = timestamp
        try:
            self.redis.lrem(self._queue_key, 0, job_id)
        except Exception:
            pass
        self._save_job(job)
        return job

    def _append_history(self, job: dict) -> None:
        uid = _coerce_user(job.get("user_id"))
        if uid is None:
            return
        entry = {
            "job_id": job.get("job_id"),
            "task_type": job.get("task_type"),
            "status": job.get("status"),
            "prompt": job.get("prompt"),
            "options": job.get("options") or {},
            "created_at": job.get("created_at"),
            "finished_at": job.get("finished_at"),
            "duration_ms": job.get("duration_ms"),
            "error": job.get("error"),
            "output_count": job.get("output_count", 0),
        }
        key = self._history_key(uid)
        try:
            self.redis.lpush(key, json.dumps(entry))
            self.redis.ltrim(key, 0, history_max() - 1)
            self.redis.expire(key, history_ttl_s())
        except Exception as exc:
            logger.warning("image_job.history_failed error=%s", type(exc).__name__)

    def _record_duration(self, duration_s) -> None:
        if duration_s is None or not math.isfinite(duration_s) or duration_s <= 0:
            return
        try:
            self.redis.lpush(self._duration_key, f"{float(duration_s):.3f}")
            self.redis.ltrim(self._duration_key, 0, eta_window() - 1)
            self.redis.expire(self._duration_key, 7 * 86400)
        except Exception:
            pass

    def complete_job(
        self,
        job_id: str,
        *,
        output_count: int = 1,
        message_id=None,
        now: float | None = None,
    ) -> dict | None:
        job = self.get_job(job_id)
        if not job:
            return None
        if job.get("cancel_requested") or job.get("status") == "cancelled":
            return self.finalize_cancelled(job_id, now=now)
        timestamp = _now(now)
        started = job.get("started_at") or job.get("created_at") or timestamp
        duration_s = max(0.0, timestamp - float(started))
        job.update({
            "status": "completed",
            "finished_at": timestamp,
            "updated_at": timestamp,
            "duration_ms": round(duration_s * 1000, 3),
            "output_count": max(0, int(output_count)),
            "error": None,
            "cancel_requested": False,
        })
        if message_id is not None:
            job["result_message_id"] = _coerce_user(message_id)
        self._save_job(job)
        self._append_history(job)
        self._record_duration(duration_s)
        return job

    def fail_job(
        self,
        job_id: str,
        error: str = "generation_failed",
        *,
        now: float | None = None,
    ) -> dict | None:
        job = self.get_job(job_id)
        if not job:
            return None
        if job.get("cancel_requested") or job.get("status") == "cancelled":
            return self.finalize_cancelled(job_id, now=now)
        timestamp = _now(now)
        started = job.get("started_at") or job.get("created_at") or timestamp
        duration_s = max(0.0, timestamp - float(started))
        job.update({
            "status": "failed",
            "finished_at": timestamp,
            "updated_at": timestamp,
            "duration_ms": round(duration_s * 1000, 3),
            "error": str(error or "generation_failed")[:64],
            "cancel_requested": False,
        })
        self._save_job(job)
        self._append_history(job)
        return job

    def cancel_job(
        self,
        job_id: str,
        *,
        user_id=None,
        is_admin: bool = False,
        now: float | None = None,
    ) -> dict:
        job = self.get_job(job_id)
        if not job:
            return {"status": "not_found", "job_id": job_id}
        owner = job.get("user_id")
        actor = _coerce_user(user_id)
        if actor is not None and owner is not None and actor != owner and not is_admin:
            return {"status": "forbidden", "job_id": job_id}
        current = job.get("status")
        if current == "cancelled" or (
            current == "processing" and job.get("cancel_requested")
        ):
            return {
                "status": "already_cancelled",
                "job_id": job_id,
                "job": job,
            }
        if current in ("completed", "failed"):
            return {
                "status": "finished",
                "job_id": job_id,
                "job": job,
            }
        timestamp = _now(now)
        if current == "queued":
            job.update({
                "status": "cancelled",
                "cancel_requested": True,
                "finished_at": timestamp,
                "updated_at": timestamp,
                "duration_ms": 0.0,
                "error": "cancelled",
            })
            try:
                self.redis.lrem(self._queue_key, 0, job_id)
            except Exception:
                pass
            self._save_job(job)
            self._append_history(job)
            return {
                "status": "cancelled",
                "job_id": job_id,
                "job": job,
            }
        job.update({
            "cancel_requested": True,
            "updated_at": timestamp,
        })
        self._save_job(job)
        return {
            "status": "cancelling",
            "job_id": job_id,
            "job": job,
        }

    def is_cancel_requested(self, job_id: str | None) -> bool:
        if not job_id:
            return False
        job = self.get_job(job_id)
        if not job:
            return False
        return bool(job.get("cancel_requested")) or job.get("status") == "cancelled"

    def finalize_cancelled(self, job_id: str, *, now: float | None = None) -> dict | None:
        job = self.get_job(job_id)
        if not job:
            return None
        if job.get("status") in ("cancelled", "completed", "failed"):
            return job
        timestamp = _now(now)
        started = job.get("started_at") or job.get("created_at") or timestamp
        duration_s = max(0.0, timestamp - float(started))
        job.update({
            "status": "cancelled",
            "cancel_requested": True,
            "finished_at": timestamp,
            "updated_at": timestamp,
            "duration_ms": round(duration_s * 1000, 3),
            "error": "cancelled",
        })
        try:
            self.redis.lrem(self._queue_key, 0, job_id)
        except Exception:
            pass
        self._save_job(job)
        self._append_history(job)
        return job

    def get_history(self, user_id, *, limit: int = 10) -> list[dict]:
        uid = _coerce_user(user_id)
        if uid is None:
            return []
        bounded = max(1, min(int(limit), history_max()))
        try:
            raws = self.redis.lrange(self._history_key(uid), 0, bounded - 1) or []
        except Exception:
            return []
        entries = []
        for raw in raws:
            entry = _json(raw)
            if not entry:
                try:
                    entry = json.loads(raw)
                except (TypeError, ValueError):
                    continue
            if isinstance(entry, dict):
                entries.append(entry)
        return entries

    def cancel_owner_jobs(self, user_id, *, now: float | None = None) -> int:
        """Cancel queued jobs owned by one user (admin/cleanup helper)."""
        uid = _coerce_user(user_id)
        if uid is None:
            return 0
        cancelled = 0
        try:
            items = self.redis.lrange(self._queue_key, 0, -1) or []
        except Exception:
            return 0
        for raw in items:
            job_id = raw.decode() if isinstance(raw, bytes) else str(raw)
            job = self.get_job(job_id)
            if job and job.get("user_id") == uid and job.get("status") == "queued":
                result = self.cancel_job(job_id, is_admin=True, now=now)
                if result["status"] == "cancelled":
                    cancelled += 1
        return cancelled


def format_admission(result: dict, *, prefix: str = "!") -> str:
    if not result.get("admitted"):
        return str(result.get("message") or "Could not queue image request.")
    job_id = result["job_id"]
    position = result.get("position") or 1
    eta = result.get("eta_seconds") or 0
    return (
        f"Queued image job `{job_id}` — position {position}, ETA ~{eta}s. "
        f"Use `{prefix}img cancel {job_id}` to cancel."
    )


def format_status(status: dict, *, prefix: str = "!") -> str:
    job_id = status.get("job_id")
    state = status.get("status")
    lines = [f"Image job `{job_id}`: {state}"]
    if state == "queued":
        lines.append(
            f"Position {status.get('position')} of {status.get('queue_depth')} "
            f"(ETA ~{status.get('eta_seconds')}s)"
        )
    elif state == "processing":
        lines.append(
            f"In progress (ETA ~{status.get('eta_seconds')}s)"
            + (" — cancellation requested" if status.get("cancel_requested") else "")
        )
    options = status.get("options") or {}
    option_bits = []
    if options.get("seed") is not None:
        option_bits.append(f"seed={options['seed']}")
    if options.get("width") and options.get("height"):
        option_bits.append(f"size={options['width']}x{options['height']}")
    if options.get("negative"):
        option_bits.append("negative=set")
    if option_bits:
        lines.append("Options: " + ", ".join(option_bits))
    prompt = status.get("prompt")
    if prompt:
        snippet = " ".join(str(prompt).split())
        if len(snippet) > 120:
            snippet = snippet[:117] + "…"
        lines.append(f"Prompt: {snippet}")
    lines.append(f"Cancel with `{prefix}img cancel {job_id}` while queued or processing.")
    return "\n".join(lines)


def format_history(entries: list[dict]) -> str:
    if not entries:
        return "No recent image jobs yet."
    lines = ["**Recent image jobs**"]
    for entry in entries[:10]:
        job_id = entry.get("job_id")
        status = entry.get("status")
        options = entry.get("options") or {}
        bits = [f"`{job_id}` {status}"]
        if options.get("seed") is not None:
            bits.append(f"seed {options['seed']}")
        if options.get("width") and options.get("height"):
            bits.append(f"{options['width']}x{options['height']}")
        duration = entry.get("duration_ms")
        if isinstance(duration, (int, float)):
            bits.append(f"{duration / 1000:.1f}s")
        lines.append(" — ".join(bits))
    return "\n".join(lines)
