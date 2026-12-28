"""Helpers for admin diagnostics, dead-letter actions and utility commands.

The helpers in this module keep the Discord command handlers in ``misc.py``
small and make the Redis/HTTP/formatting logic testable without a live bot.
"""

from __future__ import annotations

import json
import os
import time
from urllib.error import HTTPError
from urllib.parse import urljoin
from urllib.request import urlopen

import discord

from bot.constants import (
    ANDROID_RESPONSE_QUEUE,
    DERF_AUDIO_QUEUE,
    DERF_PLAYBACK_QUEUE,
    DERF_RESPONSE_KEY_PREFIX,
    DESKTOP_RESPONSE_QUEUE,
    NIC_AUDIO_QUEUE,
    NIC_PLAYBACK_QUEUE,
    NIC_RESPONSE_KEY_PREFIX,
    PET_CHECK_QUEUE,
    PET_TTS_QUEUE,
    VOICE_CONTROL_DERF_QUEUE,
    VOICE_CONTROL_NIC_QUEUE,
    VOICE_NIC_RESPONSE_QUEUE,
    VOICE_RESPONSE_DEAD_QUEUE,
    VOICE_RESPONSE_QUEUE,
    VOICE_SPEECH_DEAD_QUEUE,
    WHISPER_DEAD_QUEUE,
    WHISPER_INFLIGHT_QUEUE,
    WHISPER_QUEUE,
)
DEFAULT_TTS_PROVIDER = "kokoro"
WORKER_READY_TTL_S = 15
PROBE_TIMEOUT_S = 2.0

DEAD_QUEUE_SPECS = {
    "whisper": ("whisper (STT)", WHISPER_DEAD_QUEUE),
    "response": ("responses", VOICE_RESPONSE_DEAD_QUEUE),
    "speech": ("speech (TTS/playback)", VOICE_SPEECH_DEAD_QUEUE),
}
DEAD_QUEUE_ORDER = ("whisper", "response", "speech")
DEAD_QUEUE_ALIASES = {
    "whisper": "whisper",
    "stt": "whisper",
    "whisper_dead_queue": "whisper",
    "response": "response",
    "responses": "response",
    "voice": "response",
    "voice_response": "response",
    "voice_response_dead_queue": "response",
    "speech": "speech",
    "tts": "speech",
    "playback": "speech",
    "audio": "speech",
    "voice_speech_dead_queue": "speech",
    "all": "all",
}
DEFAULT_STAGES = {"whisper": "stt", "response": "response", "speech": "speech"}
DEADLETTER_PAGE_SIZE = 5
DEADLETTER_MAX_ACTION_ITEMS = 200

RESPONSE_QUEUES = {
    DERF_RESPONSE_KEY_PREFIX,
    ANDROID_RESPONSE_QUEUE,
    DESKTOP_RESPONSE_QUEUE,
    NIC_RESPONSE_KEY_PREFIX,
    PET_CHECK_QUEUE,
    VOICE_RESPONSE_QUEUE,
    VOICE_NIC_RESPONSE_QUEUE,
}
SPEECH_QUEUES = {
    DERF_AUDIO_QUEUE,
    NIC_AUDIO_QUEUE,
    DERF_PLAYBACK_QUEUE,
    NIC_PLAYBACK_QUEUE,
    VOICE_CONTROL_DERF_QUEUE,
    VOICE_CONTROL_NIC_QUEUE,
}
HEALTH_QUEUES = (
    DERF_RESPONSE_KEY_PREFIX,
    ANDROID_RESPONSE_QUEUE,
    DESKTOP_RESPONSE_QUEUE,
    NIC_RESPONSE_KEY_PREFIX,
    PET_CHECK_QUEUE,
    PET_TTS_QUEUE,
    DERF_AUDIO_QUEUE,
    NIC_AUDIO_QUEUE,
    DERF_PLAYBACK_QUEUE,
    NIC_PLAYBACK_QUEUE,
    VOICE_RESPONSE_QUEUE,
    VOICE_NIC_RESPONSE_QUEUE,
    WHISPER_QUEUE,
    WHISPER_INFLIGHT_QUEUE,
)
WORKER_READY_QUEUES = (
    DERF_RESPONSE_KEY_PREFIX,
    ANDROID_RESPONSE_QUEUE,
    DESKTOP_RESPONSE_QUEUE,
    NIC_RESPONSE_KEY_PREFIX,
    PET_CHECK_QUEUE,
)


# ---------------------------------------------------------------------------
# Formatting helpers


def clip_text(value, limit=1024):
    """Collapse whitespace and truncate arbitrary text for Discord display."""
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", errors="replace")
    text = " ".join(str(value).split())
    if len(text) <= limit:
        return text
    if limit <= 1:
        return text[:limit]
    return text[: limit - 1] + "…"


def format_uptime(seconds):
    total = max(0, int(seconds))
    days, remainder = divmod(total, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, secs = divmod(remainder, 60)
    if days:
        return f"{days}d {hours}h {minutes}m {secs}s"
    return f"{hours}h {minutes}m {secs}s"


def _int_id(value):
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def bot_persona(bot):
    persona = str(getattr(bot, "persona", "") or "").strip().lower()
    if persona in ("derf", "nic"):
        return persona
    name = str(getattr(bot, "name", "") or "").lower()
    return "nic" if "nic" in name else "derf"


# ---------------------------------------------------------------------------
# Health probes


def _response_status(response):
    status = getattr(response, "status", None)
    if status is None:
        getcode = getattr(response, "getcode", None)
        status = getcode() if callable(getcode) else None
    try:
        return int(status)
    except (TypeError, ValueError):
        return None


def probe_api_health(timeout=PROBE_TIMEOUT_S):
    """GET the pet API health endpoint and tolerate the original two-key body."""
    base = os.getenv("DORF_API_URL", "http://127.0.0.1:8100").strip()
    base = base or "http://127.0.0.1:8100"
    url = base.rstrip("/") + "/api/health"
    result = {
        "ok": False,
        "url": url,
        "status_code": None,
        "status": None,
        "redis": None,
        "latency_ms": None,
        "error": None,
    }
    started = time.monotonic()
    try:
        with urlopen(url, timeout=timeout) as response:
            code = _response_status(response)
            body = response.read(65536)
    except HTTPError as error:
        result["status_code"] = error.code
        result["error"] = f"HTTP {error.code}"
        return result
    except Exception as error:
        result["error"] = type(error).__name__
        return result
    result["latency_ms"] = int((time.monotonic() - started) * 1000)
    result["status_code"] = code
    if code is None or not 200 <= code < 300:
        result["error"] = f"HTTP {code if code is not None else '?'}"
        return result
    if isinstance(body, (bytes, bytearray)):
        body = body.decode("utf-8", errors="replace")
    if not isinstance(body, str) or not body.strip():
        result["error"] = "empty response"
        return result
    try:
        data = json.loads(body)
    except ValueError:
        result["error"] = "invalid JSON"
        return result
    if not isinstance(data, dict):
        result["error"] = "unexpected response"
        return result
    status = data.get("status")
    redis_value = data.get("redis")
    result["status"] = status if isinstance(status, str) else None
    result["redis"] = redis_value if isinstance(redis_value, bool) else redis_value
    # Older APIs returned only {"status": "ok", "redis": true}. Do not require
    # any newer fields just to call the API healthy.
    if status == "ok" and redis_value is True:
        result["ok"] = True
    elif status != "ok":
        result["error"] = f"status={clip_text(status, 24) if status is not None else 'missing'}"
    elif redis_value is False:
        result["error"] = "API reports Redis down"
    else:
        result["error"] = "missing redis status"
    return result


def probe_whisper(timeout=PROBE_TIMEOUT_S):
    inference_url = os.getenv(
        "WHISPER_URL", "http://127.0.0.1:9191/inference"
    ).strip() or "http://127.0.0.1:9191/inference"
    url = urljoin(inference_url, ".")
    result = {"ok": False, "url": url, "status_code": None, "error": None}
    try:
        with urlopen(url, timeout=timeout) as response:
            code = _response_status(response)
    except HTTPError as error:
        result["status_code"] = error.code
        result["error"] = f"HTTP {error.code}"
        return result
    except Exception as error:
        result["error"] = type(error).__name__
        return result
    result["status_code"] = code
    result["ok"] = code is not None and 200 <= code < 300
    if not result["ok"]:
        result["error"] = f"HTTP {code if code is not None else '?'}"
    return result


def _snapshot_redis_entry(redis_client, key):
    entry = {"key": key, "present": False, "value": None, "ttl": None, "error": None}
    try:
        value = redis_client.get(key)
    except Exception as error:
        entry["error"] = type(error).__name__
        return entry
    if value is None:
        return entry
    entry["present"] = True
    entry["value"] = clip_text(value, 600)
    ttl = getattr(redis_client, "ttl", None)
    if callable(ttl):
        try:
            entry["ttl"] = int(ttl(key))
        except Exception:
            entry["ttl"] = None
    return entry


def collect_infra_health(redis_client, *, timeout=PROBE_TIMEOUT_S, tts_provider=None):
    """Collect Redis, HTTP and queue health. All network/Redis work is sync."""
    redis_info = {"ok": False, "error": None, "latency_ms": None}
    started = time.monotonic()
    try:
        redis_info["ok"] = bool(redis_client.ping())
        if not redis_info["ok"]:
            redis_info["error"] = "ping returned false"
    except Exception as error:
        redis_info["error"] = type(error).__name__
    redis_info["latency_ms"] = int((time.monotonic() - started) * 1000)

    provider = (
        tts_provider
        or os.getenv("TTS_PROVIDER")
        or DEFAULT_TTS_PROVIDER
    )
    snapshot = {
        "redis": redis_info,
        "api": probe_api_health(timeout),
        "whisper": probe_whisper(timeout),
        "workers": {},
        "queues": {},
        "deadletters": {},
        "tts": {"provider": provider, "ready": None, "error": None},
    }

    if not redis_info["ok"]:
        for queue_name in WORKER_READY_QUEUES:
            key = f"worker_ready:{queue_name}"
            snapshot["workers"][queue_name] = {
                "key": key,
                "ready": False,
                "ttl": None,
                "error": "Redis down",
            }
        for queue_name in HEALTH_QUEUES:
            snapshot["queues"][queue_name] = {"depth": None, "error": "Redis down"}
        for queue_key in DEAD_QUEUE_ORDER:
            snapshot["deadletters"][queue_key] = {"depth": None, "error": "Redis down"}
        for kind in ("ready", "error"):
            snapshot["tts"][kind] = {
                "key": f"tts_{kind}:{provider}",
                "present": False,
                "value": None,
                "ttl": None,
                "error": "Redis down",
            }
        return snapshot

    for queue_name in WORKER_READY_QUEUES:
        key = f"worker_ready:{queue_name}"
        entry = {"key": key, "ready": False, "ttl": None, "error": None}
        try:
            value = redis_client.get(key)
            entry["ready"] = value is not None
            if entry["ready"]:
                ttl = getattr(redis_client, "ttl", None)
                if callable(ttl):
                    try:
                        entry["ttl"] = int(ttl(key))
                    except Exception:
                        entry["ttl"] = None
        except Exception as error:
            entry["error"] = type(error).__name__
        snapshot["workers"][queue_name] = entry

    for queue_name in HEALTH_QUEUES:
        try:
            snapshot["queues"][queue_name] = {
                "depth": int(redis_client.llen(queue_name)),
                "error": None,
            }
        except Exception as error:
            snapshot["queues"][queue_name] = {
                "depth": None,
                "error": type(error).__name__,
            }

    for queue_key in DEAD_QUEUE_ORDER:
        _label, queue_name = DEAD_QUEUE_SPECS[queue_key]
        try:
            snapshot["deadletters"][queue_key] = {
                "name": queue_name,
                "depth": int(redis_client.llen(queue_name)),
                "error": None,
            }
        except Exception as error:
            snapshot["deadletters"][queue_key] = {
                "name": queue_name,
                "depth": None,
                "error": type(error).__name__,
            }

    for kind in ("ready", "error"):
        key = f"tts_{kind}:{provider}"
        snapshot["tts"][kind] = _snapshot_redis_entry(redis_client, key)
    return snapshot


def _format_ttl(ttl):
    if ttl is None:
        return ""
    if ttl < 0:
        return " (no ttl)"
    return f" (ttl {ttl}s)"


def _format_tts_value(kind, value):
    text = clip_text(value, 600)
    try:
        parsed = json.loads(text)
    except ValueError:
        return f" = {clip_text(text, 80)}" if text else ""
    if not isinstance(parsed, dict):
        return f" = {clip_text(text, 80)}"
    if kind == "ready":
        status = parsed.get("status")
        if isinstance(status, str) and status:
            return f" = {clip_text(status, 24)}"
        return " = present"
    parts = []
    for field in ("error_type", "message", "provider", "voice"):
        item = parsed.get(field)
        if item not in (None, ""):
            parts.append(f"{field}={clip_text(item, 60)}")
    if parts:
        return " = " + ", ".join(parts[:3])
    return " = error"


def build_health_embed(name, snapshot, discord_info, uptime_text):
    redis_info = snapshot["redis"]
    api = snapshot["api"]
    whisper = snapshot["whisper"]
    core_lines = []
    if redis_info["ok"]:
        latency = redis_info.get("latency_ms")
        suffix = f" ({latency}ms)" if latency is not None else ""
        core_lines.append(f"Redis: OK{suffix}")
    else:
        core_lines.append(f"Redis: FAIL ({clip_text(redis_info.get('error'), 80)})")
    if api["ok"]:
        details = []
        if api.get("status") is not None:
            details.append(f"status={clip_text(api['status'], 24)}")
        if api.get("redis") is not None:
            details.append(f"redis={str(api['redis']).lower()}")
        if api.get("latency_ms") is not None:
            details.append(f"{api['latency_ms']}ms")
        detail_text = f" ({', '.join(details)})" if details else ""
        core_lines.append(f"API: OK{detail_text}")
    else:
        core_lines.append(f"API: FAIL ({clip_text(api.get('error'), 80)})")
    if whisper["ok"]:
        status_suffix = (
            f" (HTTP {whisper['status_code']})"
            if whisper.get("status_code") is not None
            else ""
        )
        core_lines.append(f"Whisper: OK{status_suffix}")
    else:
        core_lines.append(f"Whisper: FAIL ({clip_text(whisper.get('error'), 80)})")

    worker_lines = []
    workers = snapshot.get("workers", {})
    if not redis_info["ok"]:
        worker_lines.append("unavailable (Redis down)")
    else:
        for queue_name in WORKER_READY_QUEUES:
            entry = workers.get(queue_name, {})
            key = entry.get("key") or f"worker_ready:{queue_name}"
            if entry.get("error"):
                worker_lines.append(f"{key}: FAIL ({entry['error']})")
            elif entry.get("ready"):
                worker_lines.append(f"{key}: ready{_format_ttl(entry.get('ttl'))}")
            else:
                worker_lines.append(f"{key}: down")

    tts = snapshot.get("tts", {})
    provider = tts.get("provider") or DEFAULT_TTS_PROVIDER
    tts_lines = [f"Provider: {clip_text(provider, 40)}"]
    ready = tts.get("ready") or {}
    error_entry = tts.get("error") or {}
    for kind, entry in (("ready", ready), ("error", error_entry)):
        key = entry.get("key") or f"tts_{kind}:{provider}"
        if entry.get("error"):
            tts_lines.append(f"{key}: unavailable ({entry['error']})")
        elif entry.get("present"):
            line = f"{key}: present{_format_ttl(entry.get('ttl'))}"
            if entry.get("value") not in (None, ""):
                line += _format_tts_value(kind, entry["value"])
            tts_lines.append(line)
        else:
            tts_lines.append(f"{key}: absent")

    queue_lines = []
    if not redis_info["ok"]:
        queue_lines.append("unavailable (Redis down)")
    else:
        for queue_name in HEALTH_QUEUES:
            entry = snapshot.get("queues", {}).get(queue_name, {})
            if entry.get("error"):
                queue_lines.append(f"{queue_name}: n/a ({entry['error']})")
            else:
                queue_lines.append(f"{queue_name}: {entry.get('depth')}")

    dead_lines = []
    if not redis_info["ok"]:
        dead_lines.append("unavailable (Redis down)")
    else:
        for queue_key in DEAD_QUEUE_ORDER:
            _label, queue_name = DEAD_QUEUE_SPECS[queue_key]
            entry = snapshot.get("deadletters", {}).get(queue_key, {})
            if entry.get("error"):
                dead_lines.append(f"{queue_name}: n/a ({entry['error']})")
            else:
                dead_lines.append(f"{queue_name}: {entry.get('depth')}")

    latency = discord_info.get("latency_ms") if discord_info else None
    connected = discord_info.get("connected") if discord_info else None
    discord_lines = [
        f"Latency: {latency}ms" if latency is not None else "Latency: n/a",
        "Gateway: connected"
        if connected is True
        else "Gateway: disconnected"
        if connected is False
        else "Gateway: n/a",
    ]

    voice_lines = []
    voice = (discord_info or {}).get("voice") or {}
    if voice:
        configured = voice.get("room_label") or "not configured"
        voice_lines.append(f"Configured room: {configured}")
        state_parts = []
        if voice.get("connected"):
            state_parts.append("connected")
        else:
            state_parts.append("disconnected")
        if voice.get("channel_label"):
            state_parts.append(f"in {voice['channel_label']}")
        if voice.get("listening"):
            state_parts.append("listening")
        if voice.get("playing"):
            state_parts.append("playing")
        if voice.get("capture_active"):
            state_parts.append("capture active")
        elif voice.get("captures_audio"):
            state_parts.append("capture inactive")
        voice_lines.append("State: " + ", ".join(state_parts))
        if voice.get("listeners") is not None:
            voice_lines.append(f"Human listeners: {voice['listeners']}")
    else:
        voice_lines.append("not reported")

    core_ok = redis_info["ok"] and api["ok"] and whisper["ok"]
    worker_entries = snapshot.get("workers", {})
    workers_ok = bool(worker_entries) and all(
        entry.get("ready") for entry in worker_entries.values()
    )
    if not core_ok:
        color = discord.Color.red()
    elif not workers_ok:
        color = discord.Color.orange()
    else:
        color = discord.Color.green()

    embed = discord.Embed(
        title=f"{clip_text(name or 'bot', 80)} health",
        description=f"Process uptime: {clip_text(uptime_text, 80)}",
        color=color,
    )
    embed.add_field(name="Core", value=clip_text("\n".join(core_lines)), inline=False)
    embed.add_field(
        name="Workers", value=clip_text("\n".join(worker_lines)), inline=False
    )
    embed.add_field(name="TTS", value=clip_text("\n".join(tts_lines)), inline=False)
    embed.add_field(name="Queues", value=clip_text("\n".join(queue_lines)), inline=False)
    embed.add_field(
        name="Dead letters", value=clip_text("\n".join(dead_lines)), inline=False
    )
    embed.add_field(
        name="Discord", value=clip_text("\n".join(discord_lines)), inline=False
    )
    embed.add_field(name="Voice", value=clip_text("\n".join(voice_lines)), inline=False)
    return embed


# ---------------------------------------------------------------------------
# Dead-letter queue display and actions


class DeadLetterError(ValueError):
    pass


def resolve_dead_queues(name):
    key = DEAD_QUEUE_ALIASES.get(str(name or "").strip().lower())
    if key is None:
        return None
    if key == "all":
        return list(DEAD_QUEUE_ORDER)
    return [key]


def dead_queue_name(queue_key):
    return DEAD_QUEUE_SPECS[queue_key][1]


def dead_queue_label(queue_key):
    return DEAD_QUEUE_SPECS[queue_key][0]


def _load_dict(value):
    if isinstance(value, dict):
        return value
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", errors="replace")
    if not isinstance(value, str):
        return None
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _raw_string(value):
    if isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    return str(value)


def describe_dead_record(raw, queue_key="response"):
    record = _load_dict(raw)
    if record is None:
        return f"`{clip_text(_raw_string(raw), 80)}`"
    inner = _load_dict(record.get("raw")) if "raw" in record else None

    def pick(*names):
        for obj in (record, inner):
            if not isinstance(obj, dict):
                continue
            for name in names:
                value = obj.get(name)
                if value not in (None, ""):
                    return value
        return None

    ident = pick("trace_id", "unique_id", "id")
    stage = pick("stage") or DEFAULT_STAGES.get(queue_key, "?")
    reason = pick("dead_reason", "reason", "last_error") or "?"
    attempt = pick("attempt")
    parts = []
    if ident is not None:
        parts.append(f"`{clip_text(ident, 12)}`")
    else:
        preview_source = record.get("raw")
        if preview_source is None:
            preview_source = raw
        parts.append(f"`{clip_text(_raw_string(preview_source), 80)}`")
    parts.append(clip_text(stage, 24))
    parts.append(f"reason={clip_text(reason, 80)}")
    parts.append(f"attempts={clip_text(attempt if attempt is not None else '?', 8)}")
    return " ".join(parts)


def fetch_deadletter_page(
    redis_client, queue_keys, page=1, per_page=DEADLETTER_PAGE_SIZE
):
    depths = {}
    for queue_key in queue_keys:
        queue_name = dead_queue_name(queue_key)
        depths[queue_key] = int(redis_client.llen(queue_name))
    total = sum(depths.values())
    total_pages = max(1, (total + per_page - 1) // per_page)
    if page < 1:
        page = 1
    start = (page - 1) * per_page
    end = start + per_page
    entries = []
    offset = 0
    for queue_key in queue_keys:
        depth = depths[queue_key]
        if total and start < offset + depth and end > offset:
            queue_start = max(0, start - offset)
            queue_end = min(depth, end - offset)
            if queue_start < queue_end:
                raws = redis_client.lrange(
                    dead_queue_name(queue_key), queue_start, queue_end - 1
                )
                for position, raw in zip(range(queue_start, queue_end), raws):
                    entries.append(
                        {"queue": queue_key, "index": position + 1, "raw": raw}
                    )
        offset += depth
    return {
        "depths": depths,
        "total": total,
        "page": page,
        "total_pages": total_pages,
        "entries": entries,
    }


def format_deadletter_page(data, prefix="!"):
    queue_keys = list(data["depths"])
    total = data["total"]
    page = data["page"]
    total_pages = data["total_pages"]
    lines = []
    if len(queue_keys) == 1:
        queue_key = queue_keys[0]
        lines.append(
            f"**{dead_queue_label(queue_key)}**: {data['depths'][queue_key]} "
            f"dead job(s) - page {page}/{total_pages}"
        )
    else:
        summary = " | ".join(
            f"{dead_queue_label(key)}: {data['depths'][key]}" for key in queue_keys
        )
        lines.append(f"**Dead letters** - {total} total (page {page}/{total_pages})")
        lines.append(summary)
    if not data["entries"]:
        lines.append("No dead letters on that page.")
        return "\n".join(lines)
    for entry in data["entries"]:
        detail = describe_dead_record(entry["raw"], entry["queue"])
        if len(queue_keys) > 1:
            label = dead_queue_label(entry["queue"])
            lines.append(f"> **{label} #{entry['index']}** {detail}")
        else:
            lines.append(f"> **#{entry['index']}** {detail}")
    lines.append(
        f"Use `{prefix}deadletters requeue <queue> <index|all>` or "
        f"`{prefix}deadletters purge <queue> <index|all>`."
    )
    return "\n".join(lines)


def parse_deadletter_args(args):
    tokens = [str(arg).strip() for arg in args if str(arg).strip()]
    if not tokens:
        return {"mode": "view", "queues": list(DEAD_QUEUE_ORDER), "page": 1}
    first = tokens[0].lower()
    if first in ("requeue", "retry", "purge", "delete", "clear"):
        if len(tokens) < 2:
            raise DeadLetterError("Missing dead-letter queue name.")
        mode = "requeue" if first in ("requeue", "retry") else "purge"
        queues = resolve_dead_queues(tokens[1])
        if queues is None:
            raise DeadLetterError(f"Unknown dead-letter queue `{tokens[1]}`.")
        target = tokens[2].lower() if len(tokens) >= 3 else "all"
        if len(tokens) > 3:
            raise DeadLetterError("Too many arguments.")
        if target != "all":
            try:
                index = int(target)
            except ValueError:
                raise DeadLetterError(
                    "Target must be a dead-letter index or `all`."
                ) from None
            if index < 1:
                raise DeadLetterError("Index starts at 1.")
            if len(queues) != 1:
                raise DeadLetterError(
                    "Pick one queue when using a numeric index."
                )
            target = index
        return {"mode": mode, "queues": queues, "target": target}

    queues = resolve_dead_queues(tokens[0])
    page = 1
    if queues is None:
        if tokens[0].isdigit():
            queues = list(DEAD_QUEUE_ORDER)
            page = int(tokens[0])
            if len(tokens) > 1:
                raise DeadLetterError("Too many arguments.")
        else:
            raise DeadLetterError(f"Unknown dead-letter queue `{tokens[0]}`.")
    elif len(tokens) > 1:
        try:
            page = int(tokens[1])
        except ValueError:
            raise DeadLetterError("Page must be a number.") from None
        if len(tokens) > 2:
            raise DeadLetterError("Too many arguments.")
    if page < 1:
        raise DeadLetterError("Page starts at 1.")
    return {"mode": "view", "queues": queues, "page": page}


def fetch_deadletter_selection(
    redis_client, queue_keys, target, max_items=DEADLETTER_MAX_ACTION_ITEMS
):
    selected = []
    truncated = False
    if target != "all":
        queue_key = queue_keys[0]
        queue_name = dead_queue_name(queue_key)
        depth = int(redis_client.llen(queue_name))
        if target < 1 or target > depth:
            raise DeadLetterError(
                f"No dead letter #{target} in {dead_queue_label(queue_key)} "
                f"({depth} present)."
            )
        raws = redis_client.lrange(queue_name, target - 1, target - 1)
        if not raws:
            raise DeadLetterError(
                f"No dead letter #{target} in {dead_queue_label(queue_key)}."
            )
        selected.append({"queue": queue_key, "index": target, "raw": raws[0]})
        return selected, truncated

    remaining = max_items
    for queue_key in queue_keys:
        if remaining <= 0:
            truncated = True
            break
        queue_name = dead_queue_name(queue_key)
        depth = int(redis_client.llen(queue_name))
        count = min(depth, remaining)
        if depth > count:
            truncated = True
        if count <= 0:
            continue
        raws = redis_client.lrange(queue_name, 0, count - 1)
        for position, raw in enumerate(raws, start=1):
            selected.append({"queue": queue_key, "index": position, "raw": raw})
        remaining -= count
    return selected, truncated


def _persona_of_queue(queue_name):
    if queue_name in (
        NIC_AUDIO_QUEUE,
        NIC_PLAYBACK_QUEUE,
        NIC_RESPONSE_KEY_PREFIX,
        VOICE_NIC_RESPONSE_QUEUE,
        VOICE_CONTROL_NIC_QUEUE,
    ):
        return "nic"
    if queue_name in (
        DERF_AUDIO_QUEUE,
        DERF_PLAYBACK_QUEUE,
        DERF_RESPONSE_KEY_PREFIX,
        VOICE_RESPONSE_QUEUE,
        VOICE_CONTROL_DERF_QUEUE,
    ):
        return "derf"
    return None


def build_requeue_payload(raw, queue_key, persona):
    """Return (destination_queue, payload, error).

    Mapping:
    - whisper dead -> whisper_queue
    - response dead -> original text/source/voice response queue where known;
      wrapper records use their recorded queue (including
      response_android_queue, response_desktop_queue, and pet_check_queue),
      full voice jobs go back to the matching voice response queue, generic
      response payloads use the invoking bot's response queue (response_queue
      for Derf, response_nic_queue for Nic).
    - speech dead -> the recorded audio/playback/control queue if its persona
      matches, otherwise inferred from the job persona. Refuses when neither
      queue nor persona can be trusted.
    """
    record = _load_dict(raw)
    if queue_key == "whisper":
        if record is None:
            return WHISPER_QUEUE, _raw_string(raw), None
        cleaned = dict(record)
        for key in ("dead_reason", "last_error", "attempt"):
            cleaned.pop(key, None)
        return WHISPER_QUEUE, json.dumps(cleaned), None

    if queue_key == "response":
        if record is not None and "raw" in record:
            explicit = record.get("queue")
            if isinstance(explicit, str) and explicit:
                if explicit not in RESPONSE_QUEUES:
                    return None, None, f"recorded queue `{explicit}` is not a response queue"
                destination = explicit
            else:
                destination = (
                    NIC_RESPONSE_KEY_PREFIX
                    if persona == "nic"
                    else DERF_RESPONSE_KEY_PREFIX
                )
            payload = record.get("raw")
            if not isinstance(payload, str):
                payload = _raw_string(payload)
            return destination, payload, None
        if record is None:
            return None, None, "cannot parse dead response record"
        is_voice_job = "started_at_us" in record and (
            "guild_id" in record or "channel_id" in record
        )
        if is_voice_job:
            destination = (
                VOICE_NIC_RESPONSE_QUEUE
                if persona == "nic"
                else VOICE_RESPONSE_QUEUE
            )
        else:
            destination = (
                NIC_RESPONSE_KEY_PREFIX
                if persona == "nic"
                else DERF_RESPONSE_KEY_PREFIX
            )
        cleaned = dict(record)
        for key in ("dead_reason", "last_error"):
            cleaned.pop(key, None)
        if "attempt" in cleaned:
            cleaned["attempt"] = 1
        return destination, json.dumps(cleaned), None

    if queue_key == "speech":
        if record is None:
            return None, None, "cannot parse dead speech record"
        if "raw" not in record:
            return None, None, "dead speech record has no original payload"
        inner = _load_dict(record.get("raw"))
        inner_persona = None
        if isinstance(inner, dict):
            raw_persona = inner.get("persona")
            if isinstance(raw_persona, str) and raw_persona.strip():
                inner_persona = raw_persona.strip().lower()
        outer_persona = record.get("persona")
        if isinstance(outer_persona, str) and outer_persona.strip():
            outer_persona = outer_persona.strip().lower()
        else:
            outer_persona = None
        job_persona = inner_persona or outer_persona
        if job_persona is not None and job_persona not in ("derf", "nic"):
            return None, None, f"unknown job persona `{clip_text(job_persona, 24)}`"

        explicit = record.get("queue")
        destination = None
        if isinstance(explicit, str) and explicit:
            if explicit not in SPEECH_QUEUES:
                return None, None, f"recorded queue `{explicit}` is not a speech queue"
            destination = explicit
            expected_persona = _persona_of_queue(destination)
            if (
                job_persona is not None
                and expected_persona is not None
                and job_persona != expected_persona
            ):
                return (
                    None,
                    None,
                    f"job persona `{job_persona}` does not match queue `{destination}`",
                )
        if destination is None:
            if job_persona not in ("derf", "nic"):
                return (
                    None,
                    None,
                    "cannot infer persona from dead speech job; refusing to misroute",
                )
            stage = str(record.get("stage") or "").strip().lower()
            if stage == "playback" or (
                isinstance(inner, dict) and "opus_path" in inner
            ):
                destination = (
                    NIC_PLAYBACK_QUEUE
                    if job_persona == "nic"
                    else DERF_PLAYBACK_QUEUE
                )
            elif stage == "control":
                destination = (
                    VOICE_CONTROL_NIC_QUEUE
                    if job_persona == "nic"
                    else VOICE_CONTROL_DERF_QUEUE
                )
            else:
                destination = (
                    NIC_AUDIO_QUEUE if job_persona == "nic" else DERF_AUDIO_QUEUE
                )
        payload = record.get("raw")
        if not isinstance(payload, str):
            payload = _raw_string(payload)
        inner_raw = _load_dict(payload)
        if inner_raw is not None and "attempt" in inner_raw:
            inner_raw["attempt"] = 1
            payload = json.dumps(inner_raw)
        return destination, payload, None

    return None, None, f"unknown dead-letter queue `{queue_key}`"


def build_deadletter_plan(
    redis_client,
    queue_keys,
    mode,
    target,
    persona,
    *,
    max_items=DEADLETTER_MAX_ACTION_ITEMS,
):
    selected, truncated = fetch_deadletter_selection(
        redis_client, queue_keys, target, max_items=max_items
    )
    entries = []
    skipped = []
    for item in selected:
        if mode == "requeue":
            destination, payload, error = build_requeue_payload(
                item["raw"], item["queue"], persona
            )
            if error:
                skipped.append(
                    {
                        "queue": item["queue"],
                        "index": item["index"],
                        "reason": error,
                    }
                )
                continue
            entries.append(
                {
                    **item,
                    "destination": destination,
                    "payload": payload,
                }
            )
        else:
            entries.append(dict(item))
    return {
        "mode": mode,
        "queue_keys": list(queue_keys),
        "entries": entries,
        "skipped": skipped,
        "truncated": truncated,
        "target": target,
    }


def execute_deadletter_plan(redis_client, plan):
    result = {"requeued": 0, "purged": 0, "errors": [], "destinations": {}}
    mode = plan["mode"]
    for entry in plan["entries"]:
        source_name = dead_queue_name(entry["queue"])
        try:
            if mode == "requeue":
                redis_client.lpush(entry["destination"], entry["payload"])
                redis_client.lrem(source_name, 1, entry["raw"])
                result["requeued"] += 1
                dest = entry["destination"]
                result["destinations"][dest] = result["destinations"].get(dest, 0) + 1
            else:
                removed = redis_client.lrem(source_name, 1, entry["raw"])
                result["purged"] += int(removed or 0)
        except Exception as error:
            result["errors"].append(type(error).__name__)
    return result


class DeadLetterConfirmView(discord.ui.View):
    """Two-button confirmation prompt restricted to the invoking user."""

    def __init__(self, author_id, on_confirm, *, timeout=60):
        super().__init__(timeout=timeout)
        self.author_id = author_id
        self._on_confirm = on_confirm
        self.message = None

    async def interaction_check(self, interaction):
        theirs = getattr(getattr(interaction, "user", None), "id", None)
        if (
            theirs is not None
            and self.author_id is not None
            and theirs != self.author_id
        ):
            await interaction.response.send_message(
                "Only the person who requested this can confirm this action.",
                ephemeral=True,
            )
            return False
        return True

    def _disable_buttons(self):
        for child in self.children:
            child.disabled = True

    async def on_timeout(self):
        self._disable_buttons()
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        self._disable_buttons()
        try:
            content = self._on_confirm()
            if hasattr(content, "__await__"):
                content = await content
        except Exception:
            content = "The dead-letter action failed; see the bot logs."
        await interaction.response.edit_message(content=content, view=self)
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        self._disable_buttons()
        await interaction.response.edit_message(
            content="Dead-letter action cancelled.", view=self
        )
        self.stop()
