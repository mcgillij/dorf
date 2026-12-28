import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import Mock

import pytest
from redis.exceptions import ConnectionError
from fakeredis import FakeStrictRedis
from fastapi.testclient import TestClient

import main
from main import app


@pytest.fixture
def api(monkeypatch):
    # decode_responses=True matches the production redis_client — without it
    # .get returns bytes and str-valued keys (pet_tts wav paths) behave
    # differently than in prod.
    fake = FakeStrictRedis(decode_responses=True)
    for queue in main._HEALTH_CONFIG["required_workers"]:
        fake.set(f"worker_ready:{queue}", "1")

    def enqueue(
        script, count, retry, queue, stage, ready, digest, payload, uid, ttl,
        previous, limit, *extra,
    ):
        # Contract tests observe the Redis handoff. The actual Lua runs in the integration suite.
        assert script == main._QUEUE_IDEMPOTENT_QUERY and count == 4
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
            "queued_at": task.get("queued_at", time.time()),
            "updated_at": task.get("queued_at", time.time()),
            "queue_position": depth,
            "queue_depth": depth,
            "cancelled": False,
        }
        if caller:
            stage_data["caller"] = caller
            fake.set(f"request_caller:{uid}", caller, ex=stage_ttl)
        fake.set(
            f"request_stage:{uid}",
            json.dumps(stage_data),
            ex=stage_ttl,
        )
        return uid

    monkeypatch.setattr(fake, "eval", enqueue)
    monkeypatch.setattr(main, "redis_client", fake)
    monkeypatch.setattr(main, "DORF_API_TOKEN", None)
    monkeypatch.setattr(main, "DORF_TAILSCALE_LOGIN", "")
    monkeypatch.setattr(main, "RESPONSE_MAX_WAIT_S", 0.2)
    with TestClient(app) as c:
        yield c, fake


def test_health_ok(api):
    c, _ = api
    resp = c.get("/api/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["redis"] is True
    assert body["version"] == main.app.version
    assert isinstance(body["uptime_seconds"], float) and body["uptime_seconds"] >= 0
    assert body["timestamp"].endswith("Z")
    assert "git_sha" in body
    components = body["components"]
    assert set(components) == {
        "redis", "workers", "queues", "dead_letters", "tts",
        "whisper_http", "discord", "model",
    }
    assert components["redis"]["ok"] is True
    assert components["redis"]["latency_ms"] >= 0
    assert components["workers"]["ok"] is True
    for queue in (
        main.RESPONSE_QUEUE,
        main.ANDROID_RESPONSE_QUEUE,
        main.DESKTOP_RESPONSE_QUEUE,
        main.PET_CHECK_QUEUE,
    ):
        assert components["workers"]["queues"][queue]["ready"] is True
        assert components["queues"]["items"][queue] == {"depth": 0, "limit": 8}
    assert components["queues"]["items"][main.PET_TTS_QUEUE] == {"depth": 0, "limit": None}
    assert components["dead_letters"]["total"] == 0
    assert components["tts"]["status"] == "unknown"
    assert components["tts"]["ok"] is None
    assert components["whisper_http"]["status"] == "unconfigured"
    assert components["model"]["status"] == "unconfigured"
    assert components["discord"]["status"] == "unknown"


def test_request_id_is_logged_and_echoed(api, caplog):
    c, _ = api
    caplog.set_level(logging.INFO, logger="dorf.api")
    resp = c.get("/api/avatar_state", headers={"X-Request-ID": "trace-abc"})
    assert resp.status_code == 200
    assert resp.headers["X-Request-ID"] == "trace-abc"
    records = [
        record
        for record in caplog.records
        if record.name == "dorf.api" and "http.request" in record.getMessage()
    ]
    assert records
    assert records[-1].request_id == "trace-abc"
    assert "path=/api/avatar_state" in records[-1].getMessage()


def test_health_reports_redis_down_without_hanging(api, monkeypatch):
    c, fake = api
    monkeypatch.setattr(fake, "ping", Mock(side_effect=ConnectionError("down")))
    resp = c.get("/api/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "degraded"
    assert body["redis"] is False
    components = body["components"]
    assert components["redis"]["status"] == "unavailable"
    assert components["redis"]["ok"] is False
    assert components["redis"]["detail"] == "ConnectionError"
    assert components["workers"]["ok"] is False
    assert components["queues"]["items"] == {}
    assert components["dead_letters"]["counts"] == {}


def test_health_bounds_a_hung_redis_call(api, monkeypatch):
    import time

    c, fake = api

    def slow_ping():
        time.sleep(0.3)
        return True

    monkeypatch.setattr(main, "_HEALTH_REDIS_TIMEOUT_S", 0.05)
    monkeypatch.setattr(fake, "ping", slow_ping)
    started = time.monotonic()
    response = c.get("/api/health")
    assert response.status_code == 200
    assert time.monotonic() - started < 0.25
    assert response.json()["redis"] is False
    assert response.json()["status"] == "degraded"


def test_health_worker_heartbeat_absence_and_ttl_age(api):
    c, fake = api
    fake.delete(f"worker_ready:{main.RESPONSE_QUEUE}")
    fake.set(f"worker_ready:{main.PET_CHECK_QUEUE}", "owner", ex=12)
    body = c.get("/api/health").json()
    workers = body["components"]["workers"]
    assert body["status"] == "degraded"
    assert workers["ok"] is False
    response_state = workers["queues"][main.RESPONSE_QUEUE]
    assert response_state == {"ready": False, "ttl_seconds": None, "age_seconds": None}
    check_state = workers["queues"][main.PET_CHECK_QUEUE]
    assert check_state["ready"] is True
    assert check_state["ttl_seconds"] == 12
    assert check_state["age_seconds"] == 3.0
    assert "response_queue" in workers["detail"]


def test_health_reports_queue_depths_limits_and_full_queue(api):
    c, fake = api
    fake.lpush(main.PET_TTS_QUEUE, "speech")
    for _ in range(8):
        fake.lpush(main.RESPONSE_QUEUE, "job")
    body = c.get("/api/health").json()
    queues = body["components"]["queues"]
    assert queues["items"][main.RESPONSE_QUEUE] == {"depth": 8, "limit": 8}
    assert queues["items"][main.ANDROID_RESPONSE_QUEUE] == {"depth": 0, "limit": 8}
    assert queues["items"][main.DESKTOP_RESPONSE_QUEUE] == {"depth": 0, "limit": 8}
    assert queues["items"][main.PET_CHECK_QUEUE] == {"depth": 0, "limit": 8}
    assert queues["items"][main.PET_TTS_QUEUE] == {"depth": 1, "limit": None}
    assert queues["ok"] is False
    assert queues["status"] == "degraded"
    assert body["status"] == "degraded"


def test_health_reports_dead_letters(api):
    c, fake = api
    fake.lpush("whisper_dead_queue", "bad-a", "bad-b")
    fake.lpush("voice_speech_dead_queue", "bad-c")
    body = c.get("/api/health").json()
    dead = body["components"]["dead_letters"]
    assert dead["counts"] == {
        "whisper_dead_queue": 2,
        "voice_response_dead_queue": 0,
        "voice_speech_dead_queue": 1,
    }
    assert dead["total"] == 3
    assert dead["ok"] is False
    assert body["status"] == "degraded"


def test_health_reads_optional_tts_readiness_keys(api):
    c, fake = api
    fake.set("tts_ready:kokoro", "1", ex=30)
    body = c.get("/api/health").json()
    tts = body["components"]["tts"]
    assert tts["ok"] is True
    assert tts["providers"]["kokoro"] == {
        "ready": True, "status": "ok", "error": None, "ttl_seconds": 30,
    }
    assert body["status"] == "ok"

    fake.delete("tts_ready:kokoro")
    fake.set("tts_error:kokoro", "model missing")
    body = c.get("/api/health").json()
    tts = body["components"]["tts"]
    assert tts["ok"] is False
    assert tts["providers"]["kokoro"]["status"] == "error"
    assert tts["providers"]["kokoro"]["error"] == "model missing"
    assert body["status"] == "degraded"


def test_health_optional_whisper_and_model_probes(api, monkeypatch):
    c, _ = api
    monkeypatch.setenv("WHISPER_URL", "http://whisper.invalid:9191/inference")
    monkeypatch.setenv("LMSTUDIO_URL", "http://lmstudio.invalid:1234")
    calls = []

    def probe(url, timeout=main._HEALTH_HTTP_TIMEOUT_S):
        calls.append((url, timeout))
        if "whisper.invalid" in url:
            return False, "URLError", 1.5
        return True, None, 2.5

    monkeypatch.setattr(main, "_probe_http", probe)
    body = c.get("/api/health").json()
    components = body["components"]
    assert components["whisper_http"]["status"] == "unavailable"
    assert components["whisper_http"]["ok"] is False
    assert components["whisper_http"]["detail"] == "URLError"
    assert components["model"]["status"] == "ok"
    assert components["model"]["ok"] is True
    assert body["status"] == "degraded"
    assert any(url.endswith("/") for url, _ in calls)
    assert any(url.endswith("/v1/models") for url, _ in calls)
    assert all(0 < timeout <= 1 for _, timeout in calls)


def test_health_reads_optional_discord_heartbeats(api):
    import time

    c, fake = api
    fake.set("discord_heartbeat:derfbot", str(time.time() - 2), ex=30)
    body = c.get("/api/health").json()
    discord = body["components"]["discord"]
    assert discord["ok"] is True
    assert discord["bots"]["derfbot"]["present"] is True
    assert discord["bots"]["derfbot"]["ttl_seconds"] == 30
    assert 1 <= discord["bots"]["derfbot"]["age_seconds"] <= 5
    assert discord["bots"]["nic_bot"]["present"] is False
    assert body["status"] == "ok"


def test_status_alias_and_metadata_overrides(api, monkeypatch):
    c, _ = api
    monkeypatch.setenv("DORF_API_VERSION", "9.9.9")
    monkeypatch.setenv("GIT_SHA", "abc1234")
    status = c.get("/api/status")
    assert status.status_code == 200
    body = status.json()
    assert body["version"] == "9.9.9"
    assert body["git_sha"] == "abc1234"
    assert body["status"] == "ok"
    assert body["redis"] is True
    assert "components" in body
    assert body["uptime_seconds"] >= 0
    assert body["timestamp"].endswith("Z")


def test_pet_status_checks_token_and_queue_without_submitting(api, monkeypatch):
    client, fake = api
    assert client.get("/api/pet/status").status_code == 503
    monkeypatch.setattr(main, "DORF_API_TOKEN", "test-pet-token")
    assert client.get("/api/pet/status").status_code == 401
    headers = {"X-Dorf-Token": "test-pet-token"}
    assert client.get("/api/pet/status", headers=headers).json() == {"status": "ok"}
    fake.delete(f"worker_ready:{main.PET_CHECK_QUEUE}")
    assert client.get("/api/pet/status", headers=headers).status_code == 503
    fake.set(f"worker_ready:{main.PET_CHECK_QUEUE}", "1")
    fake.delete(f"worker_ready:{main.ANDROID_RESPONSE_QUEUE}")
    assert client.get("/api/pet/status", headers=headers).status_code == 503
    fake.set(f"worker_ready:{main.ANDROID_RESPONSE_QUEUE}", "1")
    assert fake.llen(main.ANDROID_RESPONSE_QUEUE) == 0


def test_serve_identity_and_desktop_token(api, monkeypatch):
    _, fake = api
    monkeypatch.setattr(main, "DORF_TAILSCALE_LOGIN", "owner@example.com")
    identity = {"Tailscale-User-Login": "owner@example.com"}
    with TestClient(app, base_url="http://127.0.0.1:8100") as local:
        assert local.get("/api/pet/status", headers=identity).json() == {"status": "ok"}
        for headers, status in [({}, 401), ({"Tailscale-User-Login": "other@example.com"}, 403)]:
            assert local.post("/api/process_query", json={"query": "hi"}, headers=headers).status_code == status
        assert fake.llen(main.DESKTOP_RESPONSE_QUEUE) == 0
        assert local.post("/api/process_query", json={"query": "hi"}, headers=identity).status_code == 200
        assert json.loads(fake.rpop(main.DESKTOP_RESPONSE_QUEUE))["allow_diagnostics"] is True
        monkeypatch.setattr(main, "DORF_API_TOKEN", "desktop-token")
        assert local.get("/api/pet/status", headers=identity).status_code == 200
        assert local.get("/api/pet/status", headers={"X-Dorf-Token": "desktop-token"}).status_code == 200
        assert local.get("/api/pet/status", headers={"X-Dorf-Token": "wrong"}).status_code == 401
        assert local.get("/api/pet/status", headers=list(identity.items()) * 2).status_code == 403

    remote, _ = api
    assert remote.get("/api/pet/status", headers=identity).status_code == 401


def test_process_query_pushes_plain_text(api):
    """The old code pushed f"godot_dwarf:{query}" — the LLM received the whole
    request dict's repr. The payload must be the bare query text. The
    "source": "godot" tag is what makes the response worker synthesize local
    pet speech (pet_tts:{uid}) instead of leaving it to the Discord voice
    path."""
    c, fake = api
    resp = c.post("/api/process_query", json={"query": "what is a dorf"})
    assert resp.status_code == 200
    unique_id = resp.json()["unique_id"]
    assert len(unique_id) == 32  # uuid4 hex
    raw = fake.rpop(main.DESKTOP_RESPONSE_QUEUE)
    assert raw is not None
    payload = json.loads(raw)
    assert payload.pop("deadline") - payload.pop("queued_at") == 120
    assert payload == {
        "unique_id": unique_id,
        "message": "what is a dorf",
        "source": "godot",
    }


@pytest.mark.parametrize("payload", [{"wrong": "field"}, {"query": "  "}, {"query": 42}])
def test_process_query_rejects_invalid_text(api, payload):
    c, _ = api
    resp = c.post("/api/process_query", json=payload)
    assert resp.status_code == 422


def test_process_query_pushes_session_id(api):
    c, fake = api
    resp = c.post("/api/process_query", json={"query": "remember this", "session_id": "pet_session-1"})
    assert resp.status_code == 200
    payload = json.loads(fake.rpop(main.DESKTOP_RESPONSE_QUEUE))
    payload.pop("deadline")
    payload.pop("queued_at")
    assert payload == {
        "unique_id": resp.json()["unique_id"],
        "message": "remember this",
        "source": "godot",
        "session_id": "pet_session-1",
    }


@pytest.mark.parametrize(
    "session_id",
    ["", "bad char", "bad/slash", "x" * 129, "line\nbreak", 42],
)
def test_process_query_rejects_invalid_session_id(api, session_id):
    c, fake = api
    resp = c.post("/api/process_query", json={"query": "hi", "session_id": session_id})
    assert resp.status_code == 422
    assert fake.llen(main.DESKTOP_RESPONSE_QUEUE) == 0


def test_process_query_idempotency_includes_session_id(api, monkeypatch):
    client, fake = api
    from hashlib import sha256

    operation = Mock(return_value="previous-id")
    monkeypatch.setattr(fake, "eval", operation)
    headers = {"Idempotency-Key": "session-key"}

    plain = client.post("/api/process_query", json={"query": "same"}, headers=headers)
    plain_again = client.post("/api/process_query", json={"query": "same"}, headers=headers)
    with_session = client.post(
        "/api/process_query", json={"query": "same", "session_id": "scope-a"}, headers=headers
    )
    other_session = client.post(
        "/api/process_query", json={"query": "same", "session_id": "scope-b"}, headers=headers
    )

    assert plain.json() == plain_again.json() == with_session.json() == other_session.json()
    calls = [call.args for call in operation.call_args_list]
    expected = sha256(json.dumps(["godot", "same"]).encode("ascii")).hexdigest()
    assert calls[0][6] == calls[1][6] == expected
    assert calls[0][10] == calls[1][10] == sha256(json.dumps("same").encode("ascii")).hexdigest()
    assert calls[2][6] != calls[3][6] != calls[0][6]
    assert calls[2][6] != calls[0][6]
    # The legacy digest keeps matching only pre-client-mode records.
    legacy = sha256(json.dumps("same").encode("ascii")).hexdigest()
    assert calls[2][10] == calls[3][10] == legacy
    assert "session_id" not in json.loads(calls[0][7])
    assert "session_id" not in json.loads(calls[1][7])
    assert json.loads(calls[2][7])["session_id"] == "scope-a"
    assert json.loads(calls[3][7])["session_id"] == "scope-b"


def test_process_query_ids_dont_collide(api):
    """md5-of-query reused ids for repeat queries and replayed stale answers."""
    c, _ = api
    a = c.post("/api/process_query", json={"query": "same"}).json()["unique_id"]
    b = c.post("/api/process_query", json={"query": "same"}).json()["unique_id"]
    assert a != b


def test_process_query_uses_the_recorded_submission_id(api, monkeypatch):
    client, fake = api
    operation = Mock(return_value="previous-id")
    monkeypatch.setattr(fake, "eval", operation)
    headers = {"Idempotency-Key": "picked-for-this-query"}

    first = client.post("/api/process_query", json={"query": "same"}, headers=headers)
    again = client.post("/api/process_query", json={"query": "same"}, headers=headers)

    assert first.json() == again.json() == {"unique_id": "previous-id"}
    first_args, again_args = [call.args for call in operation.call_args_list]
    assert first_args[1:7] == again_args[1:7]  # Redis keys and prompt digest are stable.
    assert first_args[2:4] == (
        "pet_submission:picked-for-this-query",
        main.DESKTOP_RESPONSE_QUEUE,
    )
    assert json.loads(first_args[7])["message"] == "same"
    assert first_args[9] == 3600


@pytest.mark.parametrize("key", ["", "spaces inside", "x" * 129])
def test_process_query_rejects_invalid_retry_key(api, key):
    client, fake = api
    response = client.post("/api/process_query", json={"query": "hi"}, headers={"Idempotency-Key": key})
    assert response.status_code == 422
    assert fake.llen(main.DESKTOP_RESPONSE_QUEUE) == 0


def test_process_query_reports_conflict_and_queue_unavailable(api, monkeypatch):
    client, fake = api
    operation = Mock(side_effect=["", ConnectionError("unavailable")])
    monkeypatch.setattr(fake, "eval", operation)
    headers = {"Idempotency-Key": "retry-key"}

    conflicting = client.post("/api/process_query", json={"query": "different"}, headers=headers)
    unavailable = client.post("/api/process_query", json={"query": "hi"}, headers=headers)

    assert conflicting.status_code == 409
    assert unavailable.status_code == 503


def test_fetch_response_returns_and_deletes_key(api):
    c, fake = api
    fake.set("response:abc123", "the answer")
    resp = c.post("/api/fetch_response", json={"unique_id": "abc123"})
    assert resp.status_code == 200
    assert resp.json() == {"response": "the answer"}
    # The old code deleted the bare id, never the fetched key — repeat polls
    # replayed the same answer until the 3600s TTL.
    assert fake.get("response:abc123") is None


def test_fetch_response_can_be_retried_for_a_pet_result(api):
    client, fake = api
    fake.set("pet_response:abc123", "the answer", ex=3600)

    for _ in range(2):
        response = client.post("/api/fetch_response", json={"unique_id": "abc123"})
        assert response.status_code == 200
        assert response.json() == {"response": "the answer"}

    assert 0 < fake.ttl("pet_response:abc123") <= 3600


def test_concurrent_fetches_consume_response_only_once(api, monkeypatch):
    client, fake = api
    key = "response:shared"
    fake.set(key, "one reply")
    plain_get = fake.get
    barrier = Barrier(2, timeout=2)

    def read_before_delete(name):
        value = plain_get(name)
        if name == key and value is not None:
            # Make the old GET-then-DELETE implementation read the same reply twice.
            barrier.wait()
        return value

    monkeypatch.setattr(fake, "get", read_before_delete)

    def fetch():
        return client.post("/api/fetch_response", json={"unique_id": "shared"})

    with ThreadPoolExecutor(max_workers=2) as executor:
        requests = [executor.submit(fetch) for _ in range(2)]
        replies = [request.result(timeout=5) for request in requests]

    assert sorted(reply.status_code for reply in replies) == [200, 504]
    assert next(reply for reply in replies if reply.status_code == 200).json() == {"response": "one reply"}


def test_fetch_response_times_out(api):
    c, _ = api
    resp = c.post("/api/fetch_response", json={"unique_id": "nope"})
    assert resp.status_code == 504


def test_avatar_state(api):
    c, fake = api
    assert c.get("/api/avatar_state").json() == {"state": "idle"}
    fake.set("avatar_state", "talking")
    assert c.get("/api/avatar_state").json() == {"state": "talking"}


def test_redis_read_failure_is_distinct_from_idle(api, monkeypatch):
    client, fake = api
    monkeypatch.setattr(fake, "get", Mock(side_effect=ConnectionError("offline")))
    assert client.get("/api/avatar_state").status_code == 503


def test_process_query_limits_prompt_and_body(api):
    client, fake = api
    assert client.post("/api/process_query", json={"query": "x" * 4001}).status_code == 422
    assert client.post("/api/process_query", json={"query": "x" * main._MAX_QUERY_BODY_BYTES}).status_code == 413
    assert fake.llen(main.RESPONSE_QUEUE) == 0


def test_token_auth_rejects_missing_header(api, monkeypatch):
    monkeypatch.setattr(main, "DORF_API_TOKEN", "sekrit")
    c, _ = api
    resp = c.post("/api/process_query", json={"query": "hi"})
    assert resp.status_code == 401


def test_token_auth_accepts_valid_header(api, monkeypatch):
    monkeypatch.setattr(main, "DORF_API_TOKEN", "sekrit")
    c, fake = api
    resp = c.post(
        "/api/process_query",
        json={"query": "hi"},
        headers={"X-Dorf-Token": "sekrit"},
    )
    assert resp.status_code == 200
    assert json.loads(fake.rpop(main.DESKTOP_RESPONSE_QUEUE))["allow_diagnostics"] is True


def test_unconfigured_pet_cannot_request_diagnostic_permissions_in_payload(api):
    c, fake = api
    result = c.post("/api/process_query", json={"query": "hi", "allow_diagnostics": True})
    assert result.status_code == 200
    assert not json.loads(fake.rpop(main.DESKTOP_RESPONSE_QUEUE)).get("allow_diagnostics")


def test_tts_missing_key_404(api):
    """Unknown unique_id (no pet_tts key at all) → 404, never a 500."""
    c, _ = api
    resp = c.get("/api/tts/nope")
    assert resp.status_code == 404
    assert resp.headers["X-Dorf-TTS-State"] == "pending"


def test_tts_failed_marker_404(api):
    """The response worker's "failed" marker must read as text-only, not as
    an audio response the pet would try to decode."""
    c, fake = api
    fake.set("pet_tts:abc123", "failed")
    resp = c.get("/api/tts/abc123")
    assert resp.status_code == 404
    assert resp.headers["X-Dorf-TTS-State"] == "failed"


def test_tts_serves_wav_bytes(api, tmp_path):
    c, fake = api
    # 44-byte canonical 16-bit PCM wav (sine placeholder via stdlib wave).
    import io
    import struct
    import wave

    wav_path = tmp_path / "pet_abc123.wav"
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(struct.pack("<h", 0))
    wav_path.write_bytes(buf.getvalue())

    fake.set("pet_tts:abc123", str(wav_path))
    resp = c.get("/api/tts/abc123")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "audio/wav"
    assert resp.content == wav_path.read_bytes()


def test_tts_file_gone_404(api, tmp_path):
    """Wav deleted while the key is still alive (retention edge) → 404
    instead of FileResponse raising a 500."""
    c, fake = api
    fake.set("pet_tts:abc123", str(tmp_path / "vanished.wav"))
    resp = c.get("/api/tts/abc123")
    assert resp.status_code == 404
    assert resp.headers["X-Dorf-TTS-State"] == "unavailable"


def test_corrupt_wav_is_unavailable(api, tmp_path):
    client, fake = api
    wav = tmp_path / "bad.wav"
    wav.write_bytes(b"RIFF")
    fake.set("pet_tts:bad", str(wav))
    response = client.get("/api/tts/bad")
    assert response.status_code == 404
    assert response.headers["X-Dorf-TTS-State"] == "unavailable"


def test_tts_requires_token(api, monkeypatch):
    monkeypatch.setattr(main, "DORF_API_TOKEN", "sekrit")
    c, _ = api
    assert c.get("/api/tts/abc123").status_code == 401
    assert (
        c.get("/api/tts/abc123", headers={"X-Dorf-Token": "sekrit"}).status_code
        == 404  # auth passed; key simply doesn't exist
    )


def test_tts_voices_lists_contract_catalog_in_legacy_local_mode(api):
    c, _ = api
    response = c.get("/api/tts/voices")
    assert response.status_code == 200
    body = response.json()
    assert body["default_provider"] == "kokoro"
    providers = body["providers"]
    assert {"kokoro", "piper"} <= set(providers)
    assert providers == main._TTS_CONFIG["providers"]

    kokoro = providers["kokoro"]
    assert "en-US" in kokoro["languages"]
    assert kokoro["speeds"]["supported"] is True
    assert kokoro["speaker"] is False
    assert kokoro["streaming"] is False
    assert kokoro["formats"] == ["wav"]
    voices = {voice["id"]: voice for voice in kokoro["voices"]}
    assert {"am_adam", "af_nicole"} <= set(voices)
    for voice in kokoro["voices"]:
        assert {
            "id",
            "label",
            "language",
            "gender",
            "description",
        } <= set(voice)
    assert voices["af_nicole"]["gender"] == "female"
    assert voices["am_adam"]["language"] == "en-US"
    assert providers["piper"]["speaker"] is True


def test_tts_voices_requires_token_when_configured(api, monkeypatch):
    monkeypatch.setattr(main, "DORF_API_TOKEN", "sekrit")
    c, _ = api
    assert c.get("/api/tts/voices").status_code == 401
    assert (
        c.get("/api/tts/voices", headers={"X-Dorf-Token": "wrong"}).status_code
        == 401
    )
    ok = c.get("/api/tts/voices", headers={"X-Dorf-Token": "sekrit"})
    assert ok.status_code == 200
    assert "kokoro" in ok.json()["providers"]


def test_tts_voices_openapi_metadata(api):
    c, _ = api
    spec = c.get("/openapi.json").json()
    route = spec["paths"]["/api/tts/voices"]["get"]
    assert route["summary"]
    assert route["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/TtsVoicesResponse"
    }
    schemas = spec["components"]["schemas"]
    for name in (
        "TtsVoicesResponse",
        "TtsProviderInfo",
        "TtsVoice",
        "TtsSpeeds",
    ):
        assert name in schemas, name
    assert "default_provider" in schemas["TtsVoicesResponse"]["properties"]
    assert "providers" in schemas["TtsVoicesResponse"]["properties"]


def test_mobile_request_context_and_stages(api, monkeypatch):
    c, fake = api
    question = {"client": "android", "query": "What changed?", "context": {"question": "GPU load", "answer": "56°C"}}
    assert c.post("/api/process_query", json=question).status_code == 503
    assert c.get("/api/pet/requests/unknown").status_code == 503
    monkeypatch.setattr(main, "DORF_API_TOKEN", "test")
    assert c.post("/api/pet/requests/unknown/speech").status_code == 401
    c.headers.update({"X-Dorf-Token": "test"})
    assert c.get("/api/pet/requests/unknown").status_code == 404
    for key, limit in (("question", 1000), ("answer", 4000)):
        invalid = dict(question, context={**question["context"], key: "a" * (limit + 1)})
        assert c.post("/api/process_query", json=invalid).status_code == 422
    uid = c.post("/api/process_query", json=question).json()["unique_id"]
    payload = json.loads(fake.rpop(main.ANDROID_RESPONSE_QUEUE))
    assert payload.pop("deadline") - payload.pop("queued_at") == 120
    assert payload == {
        "source": "android", "message": question["query"], "unique_id": uid,
        "context": question["context"], "allow_diagnostics": True,
    }
    path = f"/api/pet/requests/{uid}"
    assert c.get(path).json() == {"stage": "queued"}
    fake.set(f"pet_stage:{uid}", "working")
    assert c.get(path).json() == {"stage": "working"}
    value = {"response": "One measurement", "card": {"kind": "gpu", "rows": []}, "speech_on_demand": True}
    fake.set(f"pet_result:{uid}", json.dumps(value))
    assert c.get(path).json() == {"stage": "ready"}
    assert c.post("/api/fetch_response", json={"unique_id": uid}).json() == value
    fake.set(f"pet_result:{uid}", '{"response":""}')
    assert c.get(path).json() == {"stage": "failed"}


def test_speech_redis_failure_reports_unavailable(api, monkeypatch):
    client, fake = api
    monkeypatch.setattr(main, "DORF_API_TOKEN", "test")
    client.headers.update({"X-Dorf-Token": "test"})
    monkeypatch.setattr(fake, "get", Mock(side_effect=ConnectionError("down")))
    monkeypatch.setattr(fake, "mget", Mock(side_effect=ConnectionError("down")))
    assert client.get("/api/pet/requests/example").status_code == 503
    assert client.get("/api/tts/example").status_code == 503
    assert client.post("/api/pet/requests/example/speech").status_code == 503


def test_poll_stops_on_disconnect_or_cancellation(api, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    _, fake = api
    read = Mock(return_value=[None, None, None])
    monkeypatch.setattr(fake, "mget", read)
    request = Mock(is_disconnected=AsyncMock(return_value=True))

    async def check():
        with pytest.raises(main.HTTPException) as failure:
            await main.poll_redis_for_key("x", request=request)
        assert failure.value.status_code == 499
        read.assert_not_called()
        task = asyncio.create_task(main.poll_redis_for_key("y"))
        while not read.called:
            await asyncio.sleep(0.001)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        read.assert_called_once()

    asyncio.run(check())


@pytest.mark.parametrize("slow", [False, True])
def test_poll_bounds_hung_read_and_sleeps(api, monkeypatch, slow):
    import asyncio
    import time

    _, fake = api

    def miss(keys):
        if slow:
            time.sleep(0.3)
        return [None] * len(keys)

    read = Mock(side_effect=miss)
    consume = Mock()
    monkeypatch.setattr(fake, "mget", read)
    monkeypatch.setattr(fake, "getdel", consume)

    async def check():
        started = time.monotonic()
        with pytest.raises(main.HTTPException) as failure:
            await main.poll_redis_for_key("missing", max_wait_s=0.05)
        assert failure.value.status_code == 504
        assert time.monotonic() - started < 0.2
        read.assert_called_once()
        consume.assert_not_called()

    asyncio.run(check())


@pytest.mark.parametrize("text", [" GPU LOAD ", "Service health"])
def test_builtin_phone_checks_have_an_independent_queue(api, monkeypatch, text):
    client, fake = api
    monkeypatch.setattr(main, "DORF_API_TOKEN", "test")
    client.headers.update({"X-Dorf-Token": "test"})
    payload = {"client": "android", "query": text}
    uid = client.post("/api/process_query", json=payload).json()["unique_id"]
    assert json.loads(fake.rpop("pet_check_queue"))["unique_id"] == uid
    payload["context"] = {"question": "q", "answer": "a"}
    client.post("/api/process_query", json=payload)
    assert fake.llen("pet_check_queue") == 0
    assert fake.llen(main.ANDROID_RESPONSE_QUEUE) == 1


def test_timed_out_pet_request_can_be_fetched_later(api, monkeypatch):
    client, db = api
    monkeypatch.setattr(main, "RESPONSE_MAX_WAIT_S", 0.05)
    assert client.post("/api/fetch_response", json={"unique_id": "late"}).status_code == 504
    db.set("pet_response:late", "saved")
    for _ in range(2):
        assert client.post("/api/fetch_response", json={"unique_id": "late"}).json() == {"response": "saved"}


def test_openapi_documents_paths_schemas_and_constraints(api):
    client, _ = api
    response = client.get("/openapi.json")
    assert response.status_code == 200
    spec = response.json()
    assert spec["info"]["title"] == "DORF API"
    assert spec["info"]["version"] == "0.1.0"
    assert spec["info"]["description"]

    expected_paths = {
        "/api/avatar_state",
        "/api/health",
        "/api/status",
        "/api/pet/status",
        "/api/process_query",
        "/api/fetch_response",
        "/api/pet/requests/{request_id}",
        "/api/pet/requests/{request_id}/speech",
        "/api/tts/{unique_id}",
    }
    assert expected_paths <= set(spec["paths"])

    schemas = spec["components"]["schemas"]
    for name in (
        "ProcessQueryRequest",
        "FollowUpContext",
        "FetchResponseRequest",
        "ProcessQueryResponse",
        "FetchResponse",
        "RequestStatusResponse",
        "SpeechRequestResponse",
        "PetStatusResponse",
        "HealthResponse",
        "AvatarStateResponse",
        "ErrorResponse",
    ):
        assert name in schemas, name

    process_query = spec["paths"]["/api/process_query"]["post"]
    assert process_query["requestBody"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/ProcessQueryRequest"
    }
    query_schema = schemas["ProcessQueryRequest"]["properties"]["query"]
    assert query_schema["minLength"] == 1
    assert query_schema["maxLength"] == 4000
    session_schema = schemas["ProcessQueryRequest"]["properties"]["session_id"]
    assert session_schema["default"] is None
    assert any(
        option.get("pattern") == "^[A-Za-z0-9_-]{1,128}$" for option in session_schema["anyOf"]
    )
    context_schema = schemas["FollowUpContext"]["properties"]
    assert context_schema["question"]["maxLength"] == 1000
    assert context_schema["answer"]["maxLength"] == 4000
    assert schemas["FetchResponse"]["additionalProperties"] is True
    assert {"detail", "code", "request_id"} <= set(schemas["ErrorResponse"]["properties"])

    request_param = spec["paths"]["/api/pet/requests/{request_id}"]["get"]["parameters"][0]
    assert request_param["name"] == "request_id"
    assert request_param["schema"]["pattern"]
    tts_param = spec["paths"]["/api/tts/{unique_id}"]["get"]["parameters"][0]
    assert tts_param["name"] == "unique_id"
    assert "pattern" not in tts_param["schema"]
    health_schema = spec["paths"]["/api/health"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    assert health_schema == {"$ref": "#/components/schemas/HealthResponse"}
    status_schema = spec["paths"]["/api/status"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    assert status_schema == {"$ref": "#/components/schemas/HealthResponse"}
    assert {
        "version", "git_sha", "uptime_seconds", "timestamp", "components",
    } <= set(schemas["HealthResponse"]["properties"])
    for operation in spec["paths"].values():
        for route in operation.values():
            for status, response_doc in route["responses"].items():
                if status.startswith(("4", "5")):
                    assert response_doc["content"]["application/json"]["schema"] == {
                        "$ref": "#/components/schemas/ErrorResponse"
                    }


def test_request_id_header_is_generated_and_echoed(api):
    client, _ = api
    generated = client.get("/api/health")
    assert re.fullmatch(r"[0-9a-f]{32}", generated.headers["X-Request-ID"])

    echoed = client.get("/api/health", headers={"X-Request-ID": "client-request_7"})
    assert echoed.headers["X-Request-ID"] == "client-request_7"

    replaced = client.get("/api/health", headers={"X-Request-ID": "bad/value"})
    assert replaced.headers["X-Request-ID"] != "bad/value"
    assert re.fullmatch(r"[0-9a-f]{32}", replaced.headers["X-Request-ID"])


def test_uniform_error_payload_preserves_detail_and_headers(api):
    client, _ = api
    invalid = client.post(
        "/api/process_query",
        json={"query": 42},
        headers={"X-Request-ID": "req-422"},
    )
    assert invalid.status_code == 422
    assert invalid.json() == {
        "detail": "Missing 'query' string field",
        "code": "unprocessable_entity",
        "request_id": "req-422",
    }
    assert invalid.headers["X-Request-ID"] == "req-422"

    missing_tts = client.get("/api/tts/nope", headers={"X-Request-ID": "req-404"})
    assert missing_tts.status_code == 404
    assert missing_tts.headers["X-Dorf-TTS-State"] == "pending"
    assert missing_tts.json() == {
        "detail": "No TTS for this query",
        "code": "not_found",
        "request_id": "req-404",
    }
    assert missing_tts.headers["X-Request-ID"] == "req-404"

    unknown_route = client.get("/api/not-a-route", headers={"X-Request-ID": "req-route"})
    assert unknown_route.status_code == 404
    assert unknown_route.json() == {
        "detail": "Not Found",
        "code": "not_found",
        "request_id": "req-route",
    }


def test_fetch_response_validation_error_uses_uniform_schema(api):
    client, _ = api
    response = client.post(
        "/api/fetch_response",
        json={"unique_id": 42},
        headers={"X-Request-ID": "fetch-bad"},
    )
    assert response.status_code == 422
    body = response.json()
    assert isinstance(body["detail"], str)
    assert body["code"] == "unprocessable_entity"
    assert body["request_id"] == "fetch-bad"
    assert response.headers["X-Request-ID"] == "fetch-bad"


def test_pydantic_models_are_strict_strings():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        main.ProcessQueryRequest.model_validate({"query": 42})
    with pytest.raises(ValidationError):
        main.ProcessQueryRequest.model_validate({"query": "   "})
    with pytest.raises(ValidationError):
        main.ProcessQueryRequest.model_validate(
            {"query": "hi", "client": "android", "context": {"question": "q"}}
        )
    with pytest.raises(ValidationError):
        main.ProcessQueryRequest.model_validate(
            {"query": "hi", "context": {"question": " ", "answer": "a"}}
        )
    with pytest.raises(ValidationError):
        main.ProcessQueryRequest.model_validate({"query": "hi", "language": "zz"})
    desktop_followup = main.ProcessQueryRequest.model_validate(
        {"query": "hi", "context": {"question": "q", "answer": "a"}}
    )
    assert desktop_followup.context.question == "q"
    assert desktop_followup.client is None
    assert main.ProcessQueryRequest.model_validate(
        {"query": "hi", "language": "en-us"}
    ).language == "en-US"
    with pytest.raises(ValidationError):
        main.FetchResponseRequest.model_validate({"unique_id": 42})
    parsed = main.ProcessQueryRequest.model_validate(
        {
            "query": "hi",
            "client": "android",
            "context": {"question": "q", "answer": "a", "ignored": True},
        }
    )
    assert parsed.context.question == "q"
    assert parsed.context.answer == "a"
