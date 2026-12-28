import json
import time
from unittest.mock import Mock

import pytest
from fakeredis import FakeStrictRedis
from fastapi.testclient import TestClient
from redis.exceptions import ConnectionError

import main
from main import app


def _emulate_queue(script, count, *args, fake):
    retry, queue, stage, ready = args[:4]
    digest, payload, uid, ttl, legacy_digest, limit, *extra = args[4:]
    caller = extra[0] if len(extra) > 0 else ""
    client_limit = int(extra[1]) if len(extra) > 1 else 0
    stage_ttl = int(extra[2]) if len(extra) > 2 else int(ttl)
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
    if fake.get(marker):
        fake.set(key, str(fake.get(key) or ""))
    fake.set(marker, attempt, ex=main._PET_TTS_TTL_S)
    fake.lpush(queue, json.dumps({"unique_id": uid, "response": text, "expires_at": int(expires_at), "attempt": attempt}))
    stage_key = f"request_stage:{uid}"
    stage = main._decode_marker(fake.get(stage_key))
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


@pytest.fixture
def api(monkeypatch):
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
        raise AssertionError("unexpected Lua script")

    monkeypatch.setattr(fake, "eval", dispatch)
    monkeypatch.setattr(main, "redis_client", fake)
    monkeypatch.setattr(main, "DORF_API_TOKEN", "test")
    monkeypatch.setattr(main, "DORF_TAILSCALE_LOGIN", "")
    monkeypatch.setattr(main, "RESPONSE_MAX_WAIT_S", 0.2)
    with TestClient(app, headers={"X-Dorf-Token": "test"}) as client:
        yield client, fake


def _submit(http, query="hello", **extra):
    response = http.post("/api/process_query", json={"query": query, **extra})
    assert response.status_code == 200, response.text
    return response.json()["unique_id"]


def test_process_query_writes_unified_stage_for_desktop_and_mobile(api):
    client, fake = api
    mobile_resp = client.post("/api/process_query", json={"query": "mobile", "client": "android"})
    assert mobile_resp.status_code == 200
    mobile_id = mobile_resp.json()["unique_id"]
    desktop_id = _submit(client, "desktop")

    mobile_stage = json.loads(fake.get(f"request_stage:{mobile_id}"))
    assert mobile_stage["stage"] == "queued"
    assert mobile_stage["source"] == mobile_stage["client"] == "android"
    assert mobile_stage["queue"] == main.ANDROID_RESPONSE_QUEUE
    assert mobile_stage["queued_at"] is not None
    assert mobile_stage["updated_at"] is not None
    assert fake.get(f"pet_stage:{mobile_id}") == "queued"

    desktop_stage = json.loads(fake.get(f"request_stage:{desktop_id}"))
    assert desktop_stage["stage"] == "queued"
    assert desktop_stage["source"] == desktop_stage["client"] == "godot"
    assert desktop_stage["queue"] == main.DESKTOP_RESPONSE_QUEUE
    assert fake.get(f"pet_stage:{desktop_id}") is None

    mobile_state = client.get(f"/api/requests/{mobile_id}").json()
    assert mobile_state["stage"] == "queued"
    assert mobile_state["queue"] == main.ANDROID_RESPONSE_QUEUE
    assert mobile_state["queue_position"] == 1
    assert mobile_state["queue_depth"] == 1
    assert mobile_state["result_ready"] is False
    assert mobile_state["result_status"] == "pending"
    assert mobile_state["source"] == "android"
    assert mobile_state["elapsed_seconds"] >= 0

    desktop_state = client.get(f"/api/requests/{desktop_id}").json()
    assert desktop_state["stage"] == "queued"
    assert desktop_state["queue_position"] == 1
    assert desktop_state["queue_depth"] == 1
    assert desktop_state["source"] == "godot"
    assert desktop_state["client"] == "godot"


def test_cancel_queued_request_removes_queue_and_marks_cancelled(api):
    client, fake = api
    uid = _submit(client, "cancel me", client="android")
    assert fake.llen(main.ANDROID_RESPONSE_QUEUE) == 1

    response = client.post(f"/api/pet/requests/{uid}/cancel")
    assert response.status_code == 202
    body = response.json()
    assert body["request_id"] == uid
    assert body["status"] == "accepted"
    assert body["stage"] == "cancelled"
    assert body["removed"] is True
    assert body["removed_queues"] == [main.ANDROID_RESPONSE_QUEUE]
    assert fake.llen(main.ANDROID_RESPONSE_QUEUE) == 0
    assert 0 < fake.ttl(f"request_cancel:{uid}") <= main._REQUEST_CANCEL_TTL_S
    marker = json.loads(fake.get(f"request_cancel:{uid}"))
    assert marker["request_id"] == uid
    assert marker["reason"] == "user_cancelled"

    cancelled_result = json.loads(fake.get(f"pet_result:{uid}"))
    assert cancelled_result == {"response": "", "cancelled": True, "speech_on_demand": True}
    stage = json.loads(fake.get(f"request_stage:{uid}"))
    assert stage["stage"] == "cancelled"
    assert stage["cancelled"] is True
    assert stage["finished_at"] >= stage["queued_at"]
    assert fake.get(f"pet_stage:{uid}") == "cancelled"

    assert client.get(f"/api/pet/requests/{uid}").json() == {"stage": "cancelled"}
    assert client.post("/api/fetch_response", json={"unique_id": uid}).json() == cancelled_result
    state = client.get(f"/api/requests/{uid}").json()
    assert state["stage"] == "cancelled"
    assert state["cancelled"] is True
    assert state["result_status"] == "cancelled"
    assert state["result_available"] is True
    assert state["result_ready"] is False
    assert state["finished_at"] is not None

    repeated = client.delete(f"/api/requests/{uid}")
    assert repeated.status_code == 202
    assert repeated.json()["status"] == "already_cancelled"
    assert repeated.json()["already_cancelled"] is True
    assert json.loads(fake.get(f"pet_result:{uid}")) == cancelled_result


def test_cancel_inflight_request_removes_inflight_entry(api):
    client, fake = api
    uid = "inflight-request"
    raw = json.dumps({"unique_id": uid, "message": "hello", "source": "android"})
    fake.lpush(f"{main.ANDROID_RESPONSE_QUEUE}:inflight", raw)
    fake.set(
        f"request_stage:{uid}",
        json.dumps({
            "request_id": uid,
            "stage": "working",
            "source": "android",
            "queue": main.ANDROID_RESPONSE_QUEUE,
            "queued_at": time.time() - 2,
            "started_at": time.time() - 1,
            "updated_at": time.time() - 1,
        }),
        ex=3600,
    )
    response = client.post(f"/api/requests/{uid}/cancel")
    assert response.status_code == 202
    body = response.json()
    assert body["removed_inflight"] == [f"{main.ANDROID_RESPONSE_QUEUE}:inflight"]
    assert body["removed_queues"] == []
    assert fake.llen(f"{main.ANDROID_RESPONSE_QUEUE}:inflight") == 0
    assert 0 < fake.ttl(f"request_cancel:{uid}") <= main._REQUEST_CANCEL_TTL_S
    state = client.get(f"/api/requests/{uid}").json()
    assert state["stage"] == "cancelled"
    assert state["elapsed_seconds"] >= 1


def test_cancel_desktop_request_writes_empty_result_and_is_idempotent(api):
    client, fake = api
    uid = _submit(client, "desktop cancel")
    response = client.post(f"/api/requests/{uid}/cancel")
    assert response.status_code == 202
    assert response.json()["removed_queues"] == [main.DESKTOP_RESPONSE_QUEUE]
    assert fake.get(f"pet_response:{uid}") == ""
    assert fake.get(f"pet_result:{uid}") is None
    assert client.post("/api/fetch_response", json={"unique_id": uid}).json() == {"response": ""}
    state = client.get(f"/api/requests/{uid}").json()
    assert state["stage"] == "cancelled"
    assert state["result_status"] == "cancelled"
    repeat = client.post(f"/api/requests/{uid}/cancel")
    assert repeat.status_code == 202
    assert repeat.json()["status"] == "already_cancelled"
    assert fake.get(f"request_cancel:{uid}") is not None


def test_cancel_preserves_ready_answer_and_rejects_finished_requests(api):
    client, fake = api
    uid = _submit(client, "ready", client="android")
    saved = {"response": "final answer", "speech_on_demand": True}
    fake.set(f"pet_result:{uid}", json.dumps(saved), ex=3600)
    conflict = client.post(f"/api/pet/requests/{uid}/cancel")
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "conflict"
    assert json.loads(fake.get(f"pet_result:{uid}")) == saved
    assert not fake.exists(f"request_cancel:{uid}")
    assert fake.llen(main.ANDROID_RESPONSE_QUEUE) == 1

    failed_id = "already-failed"
    fake.set(
        f"request_stage:{failed_id}",
        json.dumps({"request_id": failed_id, "stage": "failed", "source": "godot"}),
        ex=3600,
    )
    assert client.post(f"/api/requests/{failed_id}/cancel").status_code == 409
    assert not fake.exists(f"request_cancel:{failed_id}")
    assert client.get(f"/api/requests/{failed_id}").json()["stage"] == "failed"


def test_cancel_unknown_invalid_and_auth(api, monkeypatch):
    client, fake = api
    assert client.post("/api/pet/requests/missing/cancel").status_code == 404
    assert client.delete("/api/requests/missing").status_code == 404
    assert client.post("/api/pet/requests/bad.char/cancel").status_code == 422
    assert client.get("/api/requests/missing").status_code == 404
    assert client.get("/api/requests/bad.char").status_code == 422

    monkeypatch.setattr(main, "DORF_API_TOKEN", "secret")
    assert client.post("/api/pet/requests/missing/cancel").status_code == 401
    assert client.get("/api/requests/missing").status_code == 401
    headers = {"X-Dorf-Token": "secret"}
    assert client.post("/api/pet/requests/missing/cancel", headers=headers).status_code == 404
    assert client.get("/api/requests/missing", headers=headers).status_code == 404


def test_cancel_and_unified_status_enforce_tailscale(api, monkeypatch):
    _, fake = api
    uid = _submit_without_token(fake)
    monkeypatch.setattr(main, "DORF_TAILSCALE_LOGIN", "owner@example.com")
    identity = {"Tailscale-User-Login": "owner@example.com"}
    with TestClient(app, base_url="http://127.0.0.1:8100") as local:
        assert local.get(f"/api/requests/{uid}").status_code == 401
        assert local.get(f"/api/requests/{uid}", headers={"Tailscale-User-Login": "other@example.com"}).status_code == 403
        assert local.get(f"/api/requests/{uid}", headers=identity).status_code == 200
        assert local.post(f"/api/pet/requests/{uid}/cancel").status_code == 401
        assert local.post(f"/api/pet/requests/{uid}/cancel", headers=identity).status_code == 202
    with TestClient(app) as remote:
        assert remote.get(f"/api/requests/{uid}", headers=identity).status_code == 401


def _submit_without_token(fake):
    # Seed a valid queued request before switching to Tailscale auth.
    uid = "tailscale-request"
    payload = json.dumps({"unique_id": uid, "message": "hello", "source": "android", "queued_at": time.time()})
    fake.set(f"worker_ready:{main.ANDROID_RESPONSE_QUEUE}", "1")
    fake.set(f"request_stage:{uid}", json.dumps({
        "request_id": uid, "stage": "queued", "source": "android",
        "queue": main.ANDROID_RESPONSE_QUEUE, "queued_at": time.time(),
    }), ex=3600)
    fake.set(f"pet_stage:{uid}", "queued", ex=3600)
    fake.lpush(main.ANDROID_RESPONSE_QUEUE, payload)
    return uid


def test_unified_request_status_reports_queue_position_timing_and_tts_states(api):
    client, fake = api
    uid = _submit(client, "tts", client="android")
    # Move from queued to working and record a result plus TTS transitions.
    stage = json.loads(fake.get(f"request_stage:{uid}"))
    now = time.time()
    stage.update({
        "stage": "working",
        "queued_at": now - 5,
        "started_at": now - 4,
        "updated_at": now - 1,
    })
    fake.set(f"request_stage:{uid}", json.dumps(stage), ex=3600)
    fake.set(f"pet_result:{uid}", json.dumps({"response": "hello", "speech_on_demand": True}), ex=3600)
    assert fake.rpop(main.ANDROID_RESPONSE_QUEUE)
    state = client.get(f"/api/requests/{uid}").json()
    assert state["stage"] == "ready"
    assert state["result_ready"] is True
    assert state["result_available"] is True
    assert state["queue_position"] is None
    assert state["elapsed_seconds"] >= 4

    response = client.post(f"/api/pet/requests/{uid}/speech")
    assert response.status_code == 202
    state = client.get(f"/api/requests/{uid}").json()
    assert state["tts_status"] == "tts_queued"
    assert state["tts"]["status"] == "tts_queued"

    fake.set(f"pet_tts:{uid}", "/tmp/pet_speech.wav", ex=600)
    state = client.get(f"/api/requests/{uid}").json()
    assert state["tts_status"] == "tts_ready"
    assert state["tts_stage"] == "tts_ready"

    fake.set(f"pet_tts:{uid}", "failed", ex=600)
    state = client.get(f"/api/requests/{uid}").json()
    assert state["tts_status"] == "tts_failed"


def test_unified_request_status_redis_errors_return_503(api, monkeypatch):
    client, fake = api
    monkeypatch.setattr(fake, "mget", Mock(side_effect=ConnectionError("down")))
    assert client.get("/api/requests/example").status_code == 503
    monkeypatch.setattr(fake, "eval", Mock(side_effect=ConnectionError("down")))
    assert client.post("/api/pet/requests/example/cancel").status_code == 503


def test_version_capabilities_endpoints_and_openapi(api, monkeypatch):
    client, _ = api
    monkeypatch.setenv("DORF_API_VERSION", "9.9.9")
    monkeypatch.setenv("GIT_SHA", "abc1234")

    version = client.get("/api/version")
    assert version.status_code == 200
    body = version.json()
    assert body["name"] == "DORF API"
    assert body["version"] == body["api_version"] == "9.9.9"
    assert body["git_sha"] == "abc1234"
    assert body["contract_schema_version"] == 1
    assert body["features"]["request_cancel"] is True
    assert body["capabilities"]["unified_stages"] is True
    assert body["timestamp"].endswith("Z")
    assert client.get("/api/v1/version").json()["version"] == "9.9.9"

    capabilities = client.get("/api/capabilities")
    assert capabilities.status_code == 200
    caps = capabilities.json()
    assert caps["api_version"] == "9.9.9"
    assert caps["request_cancel"] is True
    assert caps["unified_stages"] is True
    assert caps["streaming"] is True
    assert caps["tts_on_demand"] is True
    assert caps["max_prompt_chars"] == 4000
    assert caps["queue_limit"] == 8
    assert caps["queue_limits"] == {
        "response_queue": 8,
        "response_android_queue": 8,
        "response_desktop_queue": 8,
        "pet_check_queue": 8,
    }
    assert caps["limits"]["max_prompt_chars"] == 4000
    assert caps["limits"]["request_cancel_ttl_s"] == main._REQUEST_CANCEL_TTL_S
    assert "cancelled" in caps["stages"]["request"]
    assert "tts_ready" in caps["stages"]["tts"]
    assert "kokoro" in caps["models"]["tts"]
    assert caps["cancel_status_codes"]["finished"] == 409
    assert client.get("/api/v1/capabilities").json()["max_prompt_chars"] == 4000

    spec = client.get("/openapi.json").json()
    assert spec["info"]["version"] == "0.1.0"
    assert {
        "/api/version",
        "/api/capabilities",
        "/api/requests/{request_id}",
        "/api/requests/{request_id}/cancel",
        "/api/pet/requests/{request_id}/cancel",
        "/api/pet/requests/{request_id}",
        "/api/pet/requests/{request_id}/speech",
        "/api/tts/voices",
    } <= set(spec["paths"])
    schemas = spec["components"]["schemas"]
    for name in (
        "RequestStateResponse",
        "CancelRequestResponse",
        "VersionResponse",
        "CapabilitiesResponse",
    ):
        assert name in schemas
    for operation in spec["paths"].values():
        for route in operation.values():
            for status, response_doc in route["responses"].items():
                if status.startswith(("4", "5")):
                    assert response_doc["content"]["application/json"]["schema"] == {
                        "$ref": "#/components/schemas/ErrorResponse"
                    }


def test_pet_status_contract_remains_exact_with_new_capabilities_endpoint(api, monkeypatch):
    client, _ = api
    monkeypatch.setattr(main, "DORF_API_TOKEN", "token")
    headers = {"X-Dorf-Token": "token"}
    assert client.get("/api/pet/status", headers=headers).json() == {"status": "ok"}
    assert client.get("/api/capabilities").status_code == 200
