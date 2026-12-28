"""Shared fakeredis emulation for API request lifecycle tests."""

from __future__ import annotations

import json
import time

from fakeredis import FakeStrictRedis

import main


def _emulate_queue(script, count, *args, fake):
    keys = args[:count]
    argv = args[count:]
    retry, queue, stage, ready = keys
    digest, payload, uid, ttl, legacy_digest, limit, *extra = argv
    caller = extra[0] if len(extra) > 0 else ""
    client_limit = int(extra[1]) if len(extra) > 1 else 0
    stage_ttl = int(extra[2]) if len(extra) > 2 else int(ttl)
    if retry:
        previous = fake.get(retry)
        if previous:
            previous_digest = previous[:64]
            previous_id = previous[64:]
            if previous_digest == digest:
                return previous_id
            if previous_digest == legacy_digest:
                mobile = fake.exists(f"pet_stage:{previous_id}") or fake.exists(
                    f"pet_result:{previous_id}"
                )
                if mobile == bool(stage):
                    return previous_id
            return ""
    if not fake.exists(ready):
        return "offline"
    if fake.llen(queue) >= int(limit):
        return "busy"
    if client_limit > 0 and caller:
        owners = 0
        for item in fake.lrange(queue, 0, main._QUEUE_SCAN_LIMIT - 1):
            try:
                job_id = json.loads(item).get("unique_id")
            except (TypeError, ValueError):
                continue
            if job_id and fake.get(f"request_caller:{job_id}") == caller:
                owners += 1
        if owners >= client_limit:
            return "busy_client"
    if stage:
        fake.set(stage, "queued", ex=stage_ttl)
    fake.lpush(queue, payload)
    task = json.loads(payload)
    depth = fake.llen(queue)
    stage_data = {
        "request_id": uid,
        "stage": "queued",
        "source": task.get("source"),
        "client": task.get("source"),
        "queue": queue,
        "queued_at": task.get("queued_at"),
        "updated_at": task.get("queued_at"),
        "queue_position": depth,
        "queue_depth": depth,
        "cancelled": False,
    }
    if caller:
        stage_data["caller"] = caller
        fake.set(f"request_caller:{uid}", caller, ex=stage_ttl)
    fake.set(f"request_stage:{uid}", json.dumps(stage_data), ex=stage_ttl)
    if retry:
        fake.set(retry, digest + uid, ex=int(ttl))
    return uid


def _emulate_speech(script, count, *args, fake):
    keys = args[:count]
    argv = args[count:]
    result_key, key, marker, queue = keys[:4]
    desktop_key = keys[4] if len(keys) > 4 else None
    result_raw = fake.get(result_key)
    if result_raw is None:
        desktop_raw = fake.get(desktop_key) if desktop_key else None
        if desktop_raw is None:
            return 0
        try:
            decoded = json.loads(desktop_raw)
            text = decoded.get("response", "") if isinstance(decoded, dict) else str(desktop_raw)
        except (TypeError, ValueError):
            text = str(desktop_raw)
    else:
        decoded = json.loads(result_raw)
        text = decoded.get("response", "") if isinstance(decoded, dict) else str(decoded)
    if not isinstance(text, str) or not text.strip():
        return 0
    uid, expires_at, stale, generation, attempt = argv
    current = fake.get(marker)
    if current and (current != attempt or generation != attempt):
        # Minimal replay/idempotency handling; detailed cooldown lives in the Lua script.
        return 1
    fake.set(marker, attempt, ex=main._PET_TTS_TTL_S)
    stage_key = f"request_stage:{uid}"
    stage = main._decode_marker(fake.get(stage_key))
    job = {
        "unique_id": uid,
        "response": text,
        "expires_at": int(expires_at),
        "attempt": attempt,
    }
    language_meta = stage.get("language") if isinstance(stage, dict) else None
    if isinstance(language_meta, dict):
        lang = language_meta.get("speech_language")
        if isinstance(lang, str) and lang and lang != "auto":
            job["language"] = lang
    fake.lpush(queue, json.dumps(job))
    if stage:
        stage["tts_status"] = "tts_queued"
        stage["tts_stage"] = "tts_queued"
        stage["updated_at"] = time.time()
        fake.set(stage_key, json.dumps(stage), ex=main._REQUEST_STAGE_TTL_S)
    return 1


def _emulate_cancel(script, count, *args, fake):
    keys = list(args[:count])
    argv = list(args[count:])
    (
        request_stage_key, pet_stage_key, pet_result_key, pet_response_key,
        response_key, cancel_key, tts_requested_key,
    ) = keys[:7]
    (
        uid, now_text, cancel_ttl, stage_ttl, result_ttl, marker, mobile_result,
        desktop_result, scan_limit, queue_count_text, *queue_names,
    ) = argv
    queue_count = int(queue_count_text)
    queue_keys = keys[7 : 7 + queue_count]
    inflight_keys = keys[7 + queue_count : 7 + 2 * queue_count]
    now = float(now_text)
    stage = main._decode_marker(fake.get(request_stage_key))
    pet_stage = fake.get(pet_stage_key)
    if (
        (stage and (stage.get("stage") == "cancelled" or stage.get("cancelled") is True))
        or pet_stage == "cancelled"
        or fake.exists(cancel_key)
    ):
        return ["already_cancelled", "", ""]
    ready_key = ""
    for key in (pet_result_key, pet_response_key, response_key):
        if fake.exists(key):
            ready_key = key
            break
    if ready_key:
        decoded = main._decode_marker(fake.get(ready_key))
        if ready_key == pet_result_key and decoded.get("cancelled") is True:
            return ["already_cancelled", "", ""]
        if stage and stage.get("stage") in ("ready", "failed"):
            return ["finished", stage["stage"]]
        return ["ready", ready_key, ""]
    if stage and stage.get("stage") in ("ready", "failed"):
        return ["finished", stage["stage"]]
    if pet_stage in ("ready", "failed"):
        return ["finished", pet_stage]

    removed_queues, removed_inflight = [], []

    def scan_remove(list_key, label, destination):
        for raw in fake.lrange(list_key, 0, int(scan_limit) - 1):
            try:
                job = json.loads(raw)
            except ValueError:
                continue
            if str(job.get("unique_id")) == uid and fake.lrem(list_key, 0, raw):
                destination.append(label)
                break

    for key, label in zip(queue_keys, queue_names, strict=True):
        scan_remove(key, label, removed_queues)
    for key, label in zip(inflight_keys, queue_names, strict=True):
        scan_remove(key, label + ":inflight", removed_inflight)
    if not stage and not pet_stage and not removed_queues and not removed_inflight:
        return ["unknown", "", ""]
    mobile = bool(stage and stage.get("source") == "android") or (
        not stage and pet_stage is not None
    )
    stage = dict(stage or {"request_id": uid, "queued_at": now})
    stage.update({
        "request_id": uid,
        "stage": "cancelled",
        "cancelled": True,
        "source": stage.get("source") or ("android" if mobile else "godot"),
        "updated_at": now,
        "finished_at": now,
        "cancelled_at": now,
        "cancel_reason": "user_cancelled",
    })
    stage["client"] = stage["source"]
    if mobile:
        fake.set(pet_result_key, mobile_result, ex=int(result_ttl))
    else:
        fake.set(pet_response_key, desktop_result, ex=int(result_ttl))
    fake.set(request_stage_key, json.dumps(stage), ex=int(stage_ttl))
    fake.set(pet_stage_key, "cancelled", ex=int(stage_ttl))
    fake.set(cancel_key, marker, ex=int(cancel_ttl))
    tts_queue_name = queue_names[-1] if queue_names else ""
    removed_tts = any(
        label in (tts_queue_name, tts_queue_name + ":inflight")
        for label in (*removed_queues, *removed_inflight)
    )
    if removed_tts:
        fake.delete(tts_requested_key)
    return ["cancelled", ",".join(removed_queues), ",".join(removed_inflight)]


def _emulate_purge(script, count, *args, fake):
    keys = list(args[:count])
    argv = list(args[count:])
    uid, scan_limit, queue_count_text, *queue_names = argv
    queue_count = int(queue_count_text)
    queue_keys = keys[12 : 12 + queue_count]
    inflight_keys = keys[12 + queue_count : 12 + 2 * queue_count]
    removed_queues, removed_inflight = [], []

    def scan_remove(list_key, label, destination):
        if not list_key:
            return
        for raw in fake.lrange(list_key, 0, int(scan_limit) - 1):
            try:
                job = json.loads(raw)
            except ValueError:
                continue
            if str(job.get("unique_id")) == uid and fake.lrem(list_key, 0, raw):
                destination.append(label)
                break

    for key, label in zip(queue_keys, queue_names, strict=True):
        scan_remove(key, label, removed_queues)
    for key, label in zip(inflight_keys, queue_names, strict=True):
        scan_remove(key, label + ":inflight", removed_inflight)
    exists = any(fake.exists(key) for key in keys[:11]) or (
        fake.zscore(keys[11], uid) is not None
    )
    if not exists and not removed_queues and not removed_inflight:
        return ["unknown", "", "", "0", ""]
    pet_tts = fake.get(keys[5]) or ""
    deleted = 0
    for key in keys[:11]:
        deleted += fake.delete(key)
    fake.zrem(keys[11], uid)
    return [
        "purged",
        ",".join(removed_queues),
        ",".join(removed_inflight),
        str(deleted),
        pet_tts,
    ]


def make_fake(monkeypatch, *, tokens=None, legacy_token=None, tailscale="", rate_limit=60):
    fake = FakeStrictRedis(decode_responses=True)
    for queue in main._HEALTH_CONFIG["required_workers"]:
        fake.set(f"worker_ready:{queue}", "1")

    def dispatch(script, count, *args):
        if script == main._QUEUE_IDEMPOTENT_QUERY:
            return _emulate_queue(script, count, *args, fake=fake)
        if script == main._REQUEST_SPEECH:
            return _emulate_speech(script, count, *args, fake=fake)
        if script == main._CANCEL_REQUEST:
            return _emulate_cancel(script, count, *args, fake=fake)
        if script == main._PURGE_REQUEST:
            return _emulate_purge(script, count, *args, fake=fake)
        raise AssertionError("unexpected Lua script")

    monkeypatch.setattr(fake, "eval", dispatch)
    monkeypatch.setattr(main, "redis_client", fake)
    monkeypatch.setattr(main, "DORF_API_TOKEN", legacy_token)
    monkeypatch.setattr(main, "DORF_TAILSCALE_LOGIN", tailscale)
    monkeypatch.setattr(main, "CLIENT_TOKENS", dict(tokens or {}))
    monkeypatch.setattr(main, "_CLIENT_RATE_LIMIT_PER_MINUTE", rate_limit)
    monkeypatch.setattr(main, "_CLIENT_RATE_WINDOW_S", 60)
    monkeypatch.setattr(main, "_CLIENT_QUEUE_LIMIT", 4)
    monkeypatch.setattr(main, "_ADMISSION_RETRY_AFTER_MIN_S", 1)
    monkeypatch.setattr(main, "_ADMISSION_RETRY_AFTER_MAX_S", 30)
    monkeypatch.setattr(main, "_REQUEST_HISTORY_MAX", 100)
    monkeypatch.setattr(main, "_REQUEST_HISTORY_TTL_S", 3600)
    monkeypatch.setattr(main, "RESPONSE_MAX_WAIT_S", 0.05)
    return fake
