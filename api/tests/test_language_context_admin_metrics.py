import json
import logging
import time
from hashlib import sha256
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from redis.exceptions import ConnectionError as RedisConnectionError

import main
from main import app
from request_harness import make_fake


def _api(monkeypatch, **kwargs):
    fake = make_fake(monkeypatch, **kwargs)
    monkeypatch.setattr(main, "DORF_ADMIN_TOKEN", None)
    client = TestClient(app)
    return client, fake


# ---------------------------------------------------------------------------
# V6 language payload
# ---------------------------------------------------------------------------


def test_process_query_validates_and_passes_language(monkeypatch):
    client, fake = _api(monkeypatch)
    response = client.post(
        "/api/process_query",
        json={"query": "hello", "language": " EN-us "},
    )
    assert response.status_code == 200
    task = json.loads(fake.rpop(main.DESKTOP_RESPONSE_QUEUE))
    assert task["language"] == "en-US"
    uid = response.json()["unique_id"]

    auto = client.post(
        "/api/process_query", json={"query": "नमस्कार", "language": "auto"}
    )
    assert auto.status_code == 200
    assert json.loads(fake.rpop(main.DESKTOP_RESPONSE_QUEUE))["language"] == "auto"

    for bad in ("zz", "", "english!", 42, "x" * 64):
        rejected = client.post(
            "/api/process_query",
            json={"query": "hello", "language": bad},
            headers={"X-Request-ID": "lang-422"},
        )
        assert rejected.status_code == 422
        body = rejected.json()
        assert body["code"] == "unprocessable_entity"
        assert body["request_id"] == "lang-422"
        assert "language" in body["detail"].lower() or "Unsupported language" in body["detail"]
    assert fake.llen(main.DESKTOP_RESPONSE_QUEUE) == 0
    assert uid


def test_process_query_language_default_omitted_and_idempotency_digest(monkeypatch):
    client, fake = _api(monkeypatch)
    response = client.post("/api/process_query", json={"query": "hello"})
    assert response.status_code == 200
    task = json.loads(fake.rpop(main.DESKTOP_RESPONSE_QUEUE))
    assert "language" not in task

    operation = Mock(return_value="previous-id")
    monkeypatch.setattr(fake, "eval", operation)
    headers = {"Idempotency-Key": "lang-key"}
    client.post("/api/process_query", json={"query": "same"}, headers=headers)
    client.post(
        "/api/process_query",
        json={"query": "same", "language": "mr"},
        headers=headers,
    )
    calls = [call.args for call in operation.call_args_list]
    assert calls[0][6] == sha256(json.dumps(["godot", "same"]).encode("ascii")).hexdigest()
    assert calls[1][6] != calls[0][6]
    assert json.loads(calls[1][7])["language"] == "mr"


# ---------------------------------------------------------------------------
# R8 desktop context and quick checks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("client_value", ["godot", None, "desktop"])
def test_process_query_accepts_context_for_desktop_sources(monkeypatch, client_value):
    client, fake = _api(monkeypatch, legacy_token="desktop-token")
    body = {
        "query": "follow up",
        "context": {"question": "Earlier", "answer": "Reply"},
    }
    if client_value is not None:
        body["client"] = client_value
    response = client.post(
        "/api/process_query",
        json=body,
        headers={"X-Dorf-Token": "desktop-token"},
    )
    assert response.status_code == 200, response.text
    task = json.loads(fake.rpop(main.DESKTOP_RESPONSE_QUEUE))
    assert task["source"] == "godot"
    assert task["context"] == {"question": "Earlier", "answer": "Reply"}
    assert task["allow_diagnostics"] is True


@pytest.mark.parametrize(
    "context",
    [
        "not-an-object",
        ["list"],
        {},
        {"question": "q"},
        {"answer": "a"},
        {"question": 1, "answer": "a"},
        {"question": "q", "answer": ["a"]},
        {"question": " ", "answer": "a"},
        {"question": "q", "answer": " "},
        {"question": "q" * 1001, "answer": "a"},
        {"question": "q", "answer": "a" * 4001},
    ],
)
def test_process_query_rejects_malformed_context_for_desktop_and_mobile(
    monkeypatch, context
):
    client, fake = _api(monkeypatch, legacy_token="desktop-token")
    auth = {"X-Dorf-Token": "desktop-token"}
    for client_value in (None, "godot", "android"):
        body = {"query": "hi", "context": context}
        if client_value is not None:
            body["client"] = client_value
        rejected = client.post("/api/process_query", json=body, headers=auth)
        assert rejected.status_code == 422
        assert rejected.json()["code"] == "unprocessable_entity"
        assert "context" in rejected.json()["detail"].lower()
    assert fake.llen(main.DESKTOP_RESPONSE_QUEUE) == 0
    assert fake.llen(main.ANDROID_RESPONSE_QUEUE) == 0


@pytest.mark.parametrize("prompt", ["Service health", " GPU load "])
def test_desktop_and_mobile_quick_checks_route_to_check_queue_when_authorized(
    monkeypatch, prompt
):
    client, fake = _api(monkeypatch, legacy_token="desktop-token")
    auth = {"X-Dorf-Token": "desktop-token"}
    desktop = client.post(
        "/api/process_query", json={"query": prompt}, headers=auth
    )
    assert desktop.status_code == 200
    task = json.loads(fake.rpop(main.PET_CHECK_QUEUE))
    assert task["source"] == "godot"
    assert task["allow_diagnostics"] is True

    mobile = client.post(
        "/api/process_query",
        json={"query": prompt, "client": "android"},
        headers=auth,
    )
    assert mobile.status_code == 200
    task = json.loads(fake.rpop(main.PET_CHECK_QUEUE))
    assert task["source"] == "android"

    # Follow-up context must not bypass the model path.
    followup = client.post(
        "/api/process_query",
        json={
            "query": prompt,
            "context": {"question": "q", "answer": "a"},
        },
        headers=auth,
    )
    assert followup.status_code == 200
    assert json.loads(fake.rpop(main.DESKTOP_RESPONSE_QUEUE))["source"] == "godot"
    assert fake.llen(main.PET_CHECK_QUEUE) == 0


def test_legacy_unauthenticated_desktop_quick_check_does_not_gain_diagnostics(
    monkeypatch,
):
    client, fake = _api(monkeypatch)
    response = client.post(
        "/api/process_query", json={"query": "GPU load"}
    )
    assert response.status_code == 200
    task = json.loads(fake.rpop(main.DESKTOP_RESPONSE_QUEUE))
    assert "allow_diagnostics" not in task
    assert f"worker_ready:{main.PET_CHECK_QUEUE}" in fake
    assert fake.llen(main.PET_CHECK_QUEUE) == 0
    assert fake.llen(main.RESPONSE_QUEUE) == 0


def test_capabilities_advertise_language_desktop_context_and_limits(monkeypatch):
    client, _ = _api(monkeypatch)
    caps = client.get("/api/capabilities").json()
    for flag in (
        "language_preferences",
        "translation",
        "links",
        "desktop_followup_context",
        "desktop_quick_checks",
        "source_queues",
    ):
        assert caps[flag] is True
        assert caps["capabilities"][flag] is True
    assert caps["queue_sources"] == main.CONTRACT["queue_sources"]
    assert caps["context_clients"] == ["android", "godot"]
    assert caps["quick_check_clients"] == ["android", "godot"]
    assert caps["pet_checks"] == main.CONTRACT["pet_checks"]
    assert caps["languages"]["default"] == "auto"
    assert "mr" in {entry["code"] for entry in caps["languages"]["catalog"]}
    assert caps["limits"]["admin_deadletter_sample_max"] == 100
    assert caps["limits"]["admin_deadletter_action_max"] == 100


def test_desktop_deferred_speech_submission_and_speech_route(monkeypatch):
    client, fake = _api(monkeypatch)
    response = client.post(
        "/api/process_query", json={"query": "quiet reply", "speech": False}
    )
    assert response.status_code == 200
    uid = response.json()["unique_id"]
    task = json.loads(fake.rpop(main.DESKTOP_RESPONSE_QUEUE))
    assert task["speech"] is False

    fake.set(f"pet_response:{uid}", "desktop answer", ex=3600)
    speech = client.post(f"/api/pet/requests/{uid}/speech")
    assert speech.status_code == 202
    job = json.loads(fake.rpop(main.PET_TTS_QUEUE))
    assert job["unique_id"] == uid
    assert job["response"] == "desktop answer"

    loud = client.post(
        "/api/process_query", json={"query": "loud reply", "speech": True}
    )
    assert loud.status_code == 200
    assert "speech" not in json.loads(fake.rpop(main.DESKTOP_RESPONSE_QUEUE))


# ---------------------------------------------------------------------------
# O2 metrics
# ---------------------------------------------------------------------------


def _metrics_setup(monkeypatch, *, enabled=True, token=None):
    fake = make_fake(monkeypatch)
    monkeypatch.setattr(main, "DORF_API_TOKEN", None)
    monkeypatch.setattr(main, "CLIENT_TOKENS", {})
    monkeypatch.setattr(main, "DORF_TAILSCALE_LOGIN", "")
    monkeypatch.setenv("METRICS_ENABLED", "true" if enabled else "false")
    if token is None:
        monkeypatch.delenv("METRICS_TOKEN", raising=False)
    else:
        monkeypatch.setenv("METRICS_TOKEN", token)
    return TestClient(app), fake


def test_metrics_disabled_by_default_and_exposes_no_route(monkeypatch):
    client, _ = _metrics_setup(monkeypatch, enabled=False)
    response = client.get("/metrics", headers={"X-Request-ID": "metrics-off"})
    assert response.status_code == 404
    assert response.json()["code"] == "not_found"
    assert response.json()["request_id"] == "metrics-off"


def test_metrics_content_healthy_degraded_and_no_leakage(monkeypatch, caplog):
    client, fake = _metrics_setup(monkeypatch, enabled=True)
    secret_prompt = "private-prompt-marker-991"
    secret_answer = "private-answer-marker-992"
    monkeypatch.setattr(main, "DORF_API_TOKEN", "private-token-marker-993")
    client.post(
        "/api/process_query",
        json={"query": secret_prompt, "language": "mr"},
        headers={"X-Dorf-Token": "private-token-marker-993"},
    )
    uid = next(iter(fake.lrange(main.DESKTOP_RESPONSE_QUEUE, 0, -1)))
    task = json.loads(uid)
    request_id = task["unique_id"]
    stage = json.loads(fake.get(f"request_stage:{request_id}"))
    stage.update(
        {
            "stage": "ready",
            "result_status": "ready",
            "tts_status": "tts_ready",
            "queued_at": time.time() - 2,
            "finished_at": time.time(),
            "elapsed_seconds": 2.0,
        }
    )
    fake.set(f"request_stage:{request_id}", json.dumps(stage), ex=3600)
    fake.set(
        f"pet_result:{request_id}",
        json.dumps({"response": secret_answer}),
        ex=3600,
    )
    fake.lpush(main.PET_TTS_QUEUE, "audio")
    fake.lpush("whisper_dead_queue", json.dumps({"message": secret_prompt}))
    fake.set("avatar_state", "talking")
    fake.set("discord_heartbeat:derfbot", str(time.time()), ex=30)
    fake.set("pet_tts_error:abc", "{}", ex=60)
    fake.set("tts_ready:kokoro", '{"status":"ready"}', ex=30)

    response = client.get("/metrics")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    text = response.text
    assert "# TYPE dorf_api_uptime_seconds gauge" in text
    assert 'dorf_api_info{git_sha=' in text
    assert "dorf_metrics_redis_up 1" in text
    assert f'dorf_queue_depth{{queue="{main.PET_TTS_QUEUE}"}} 1' in text
    assert f'dorf_queue_limit{{queue="{main.RESPONSE_QUEUE}"}} 8' in text
    assert f'dorf_worker_ready{{queue="{main.RESPONSE_QUEUE}"}} 1' in text
    assert "dorf_worker_heartbeat_age_seconds" in text
    assert 'dorf_dead_letter_count{queue="whisper_dead_queue"} 1' in text
    assert "dorf_dead_letters_total 1" in text
    assert "dorf_requests_recorded 1" in text
    assert 'dorf_request_stage_count{stage="ready"} 1' in text
    assert 'dorf_request_result_count{result_status="ready"} 1' in text
    assert 'dorf_request_tts_count{tts_status="tts_ready"} 1' in text
    assert "dorf_request_duration_seconds_count 1" in text
    assert "dorf_request_duration_seconds_sum 2" in text
    assert "dorf_tts_error_markers 1" in text
    assert 'dorf_tts_provider_ready{provider="kokoro"} 1' in text
    assert 'dorf_avatar_state{state="talking"} 1' in text
    assert "dorf_avatar_active 1" in text
    assert 'dorf_discord_heartbeat_present{bot="derfbot"} 1' in text
    assert secret_prompt not in text
    assert secret_answer not in text
    assert "private-token-marker-993" not in text
    assert secret_prompt not in caplog.text
    assert secret_answer not in caplog.text

    # Degraded state is reflected without crashing.
    fake.delete(main.RESPONSE_QUEUE)
    fake.delete(f"worker_ready:{main.RESPONSE_QUEUE}")
    for _ in range(8):
        fake.lpush(main.RESPONSE_QUEUE, "full")
    degraded = client.get("/metrics").text
    assert f'dorf_worker_ready{{queue="{main.RESPONSE_QUEUE}"}} 0' in degraded
    assert f'dorf_queue_depth{{queue="{main.RESPONSE_QUEUE}"}} 8' in degraded


def test_metrics_redis_down_still_returns_static_metrics(monkeypatch):
    client, fake = _metrics_setup(monkeypatch, enabled=True)
    monkeypatch.setattr(
        fake, "ping", Mock(side_effect=RedisConnectionError("down"))
    )
    response = client.get("/metrics")
    assert response.status_code == 200
    text = response.text
    assert "dorf_metrics_redis_up 0" in text
    assert "dorf_api_uptime_seconds" in text
    assert f'dorf_queue_depth{{queue="{main.RESPONSE_QUEUE}"}} NaN' in text
    assert "dorf_dead_letters_total NaN" in text


def test_metrics_token_auth_is_separate_and_constant_time(monkeypatch):
    client, _ = _metrics_setup(monkeypatch, enabled=True, token="metrics-secret")
    monkeypatch.setattr(main, "DORF_API_TOKEN", "pet-secret")
    assert client.get("/metrics").status_code == 401
    assert (
        client.get("/metrics", headers={"Authorization": "Bearer wrong"}).status_code
        == 401
    )
    assert (
        client.get(
            "/metrics", headers={"X-Dorf-Token": "pet-secret"}
        ).status_code
        == 401
    )
    ok_bearer = client.get(
        "/metrics", headers={"Authorization": "Bearer metrics-secret"}
    )
    assert ok_bearer.status_code == 200
    ok_header = client.get("/metrics", headers={"X-Metrics-Token": "metrics-secret"})
    assert ok_header.status_code == 200


# ---------------------------------------------------------------------------
# O4 admin API
# ---------------------------------------------------------------------------


def _admin_setup(monkeypatch, *, token="admin-secret"):
    client, fake = _api(monkeypatch)
    monkeypatch.setattr(main, "DORF_ADMIN_TOKEN", token)
    return client, fake


def test_admin_auth_disabled_missing_wrong_and_ordinary_tokens(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="dorf.api")
    client, _ = _api(monkeypatch)
    monkeypatch.setattr(main, "DORF_API_TOKEN", "pet-secret")
    disabled = client.get("/api/admin/queues", headers={"X-Request-ID": "adm-503"})
    assert disabled.status_code == 503
    assert disabled.json()["code"] == "admin_disabled"
    assert disabled.json()["request_id"] == "adm-503"
    assert "admin.audit" in caplog.text

    monkeypatch.setattr(main, "DORF_ADMIN_TOKEN", "admin-secret")
    assert client.get("/api/admin/queues").status_code == 401
    wrong = client.get("/api/admin/queues", headers={"X-Admin-Token": "wrong"})
    assert wrong.status_code == 401
    assert wrong.json()["code"] == "unauthorized"
    ordinary = client.get(
        "/api/admin/queues", headers={"X-Dorf-Token": "pet-secret"}
    )
    assert ordinary.status_code == 403
    assert ordinary.json()["code"] == "forbidden"

    ok = client.get(
        "/api/admin/queues", headers={"Authorization": "Bearer admin-secret"}
    )
    assert ok.status_code == 200
    assert "admin.audit actor=admin action=queues.list target=queues outcome=ok" in caplog.text
    denied = client.get(
        "/api/health", headers={"X-Admin-Token": "admin-secret"}
    )
    assert denied.status_code == 200  # admin token is not a pet API token


def test_admin_queues_and_redis_down(monkeypatch):
    client, fake = _admin_setup(monkeypatch)
    auth = {"X-Admin-Token": "admin-secret"}
    fake.lpush(main.RESPONSE_QUEUE, "a", "b")
    fake.lpush(f"{main.PET_TTS_QUEUE}:inflight", "c")
    body = client.get("/api/admin/queues", headers=auth).json()
    assert body["redis_ok"] is True
    assert body["queues"][main.RESPONSE_QUEUE]["depth"] == 2
    assert body["queues"][main.RESPONSE_QUEUE]["limit"] == 8
    assert body["queues"][main.PET_TTS_QUEUE]["depth"] == 0
    assert body["queues"][main.PET_TTS_QUEUE]["inflight"] == 1
    assert body["total_depth"] == 2

    monkeypatch.setattr(
        fake, "llen", Mock(side_effect=RedisConnectionError("down"))
    )
    down = client.get("/api/admin/queues", headers=auth)
    assert down.status_code == 503
    assert down.json()["code"] == "queue_unavailable"


def test_admin_deadletters_redacted_bounded_and_audited(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="dorf.api")
    client, fake = _admin_setup(monkeypatch)
    auth = {"X-Admin-Token": "admin-secret"}
    secret = "SECRET_DEADLETTER_PAYLOAD_77"
    record = {
        "raw": json.dumps({"message": secret, "unique_id": "uid1"}),
        "queue": main.RESPONSE_QUEUE,
        "stage": "response",
        "dead_reason": "invalid_job",
        "error_type": "ValueError",
        "attempt": 3,
        "time": 123.456,
    }
    fake.rpush(
        "whisper_dead_queue",
        "not-json-secret-" + secret,
        json.dumps(record),
        json.dumps({"message": secret}),
    )
    fake.lpush("voice_response_dead_queue", json.dumps({"unique_id": "bad id", "raw": secret}))
    response = client.get(
        "/api/admin/deadletters?queue=whisper_dead_queue&limit=2", headers=auth
    )
    assert response.status_code == 200
    body = response.json()
    assert body["queue"] == "whisper_dead_queue"
    assert body["count"] == 3
    assert body["limit"] == 2
    assert body["returned"] == 2
    assert len(body["samples"]) == 2
    assert all(sample["redacted"] is True for sample in body["samples"])
    assert secret not in response.text
    assert secret not in caplog.text
    assert "admin.audit actor=admin action=deadletters.list target=whisper_dead_queue outcome=ok" in caplog.text
    # Unparseable sample reports size only, never raw content.
    unparseable = body["samples"][0]
    assert unparseable["format"] == "unparseable"
    assert unparseable["bytes"] > 0 and "raw" not in unparseable
    parsed = body["samples"][1]
    assert parsed["dead_reason"] == "invalid_job"
    assert parsed["error_type"] == "ValueError"
    assert parsed["attempt"] == 3
    assert parsed["has_payload"] is True
    assert parsed["fields_redacted"] >= 1

    all_queues = client.get("/api/admin/deadletters?limit=1", headers=auth).json()
    assert all_queues["queue"] == "all"
    assert all_queues["count"] == 4
    assert all_queues["returned"] <= 1
    assert "voice_response_dead_queue" in all_queues["queues"]
    assert secret not in json.dumps(all_queues)

    invalid = client.get(
        "/api/admin/deadletters?queue=response_queue", headers=auth
    )
    assert invalid.status_code == 422
    assert invalid.json()["code"] == "invalid_queue"
    assert client.get(
        "/api/admin/deadletters?limit=101", headers=auth
    ).status_code == 422
    assert client.get(
        "/api/admin/deadletters?limit=0", headers=auth
    ).status_code == 422


def test_admin_deadletter_requeue_and_purge_bounded(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="dorf.api")
    client, fake = _admin_setup(monkeypatch)
    auth = {"X-Admin-Token": "admin-secret"}
    secret = "SECRET_REQUEUE_CONTENT_88"
    fake.rpush(
        "whisper_dead_queue",
        json.dumps({"message": secret, "dead_reason": "x", "attempt": 4}),
        json.dumps({"message": "second", "dead_reason": "y"}),
        json.dumps({"message": "third"}),
    )
    response = client.post(
        "/api/admin/deadletters/whisper_dead_queue/requeue?limit=2",
        headers=auth,
    )
    assert response.status_code == 200
    body = response.json()
    assert body["requeued"] == 2
    assert body["limit"] == 2
    assert body["remaining"] == 1
    assert body["destinations"] == {"whisper_queue": 2}
    assert fake.llen("whisper_dead_queue") == 1
    queued = [json.loads(item) for item in fake.lrange("whisper_queue", 0, -1)]
    assert {item["message"] for item in queued} == {secret, "second"}
    assert all("dead_reason" not in item and "attempt" not in item for item in queued)
    assert secret not in response.text
    assert secret not in caplog.text
    assert "action=deadletters.requeue target=whisper_dead_queue outcome=ok" in caplog.text

    # Response dead-letter wrapper maps to its recorded queue; invalid destination skipped.
    fake.lpush(
        "voice_response_dead_queue",
        json.dumps(
            {
                "raw": json.dumps({"unique_id": "r1", "message": secret}),
                "queue": main.RESPONSE_QUEUE,
            }
        ),
        json.dumps({"raw": "x", "queue": "not_a_queue"}),
    )
    req = client.post(
        "/api/admin/deadletters/voice_response_dead_queue/requeue?limit=10",
        headers=auth,
    ).json()
    assert req["requeued"] == 1
    assert req["destinations"] == {main.RESPONSE_QUEUE: 1}
    assert req["skipped"] == [{"reason": "invalid_destination"}]
    assert json.loads(fake.lrange(main.RESPONSE_QUEUE, 0, 0)[0])["unique_id"] == "r1"

    # Speech dead-letter wrapper maps by persona and resets attempt.
    fake.lpush(
        "voice_speech_dead_queue",
        json.dumps(
            {
                "raw": json.dumps(
                    {"unique_id": "s1", "persona": "nic", "attempt": 3, "text": secret}
                ),
                "stage": "synthesis",
            }
        ),
    )
    speech = client.post(
        "/api/admin/deadletters/voice_speech_dead_queue/requeue?limit=1",
        headers=auth,
    ).json()
    assert speech["requeued"] == 1
    assert speech["destinations"] == {main._QUEUES["nic_audio"]: 1}
    speech_job = json.loads(fake.lrange(main._QUEUES["nic_audio"], 0, 0)[0])
    assert speech_job["attempt"] == 1
    assert secret not in json.dumps(speech)

    # Bounded purge removes at most limit from the head.
    fake.delete("whisper_dead_queue")
    for index in range(5):
        fake.lpush("whisper_dead_queue", json.dumps({"message": f"m{index}"}))
    purged = client.post(
        "/api/admin/deadletters/whisper_dead_queue/purge?limit=2",
        headers=auth,
    ).json()
    assert purged["purged"] == 2
    assert purged["remaining"] == 3
    assert fake.llen("whisper_dead_queue") == 3
    assert "action=deadletters.purge target=whisper_dead_queue outcome=ok" in caplog.text

    invalid = client.post(
        "/api/admin/deadletters/response_queue/purge", headers=auth
    )
    assert invalid.status_code == 422
    assert invalid.json()["code"] == "invalid_queue"
    assert client.post(
        "/api/admin/deadletters/whisper_dead_queue/purge?limit=101", headers=auth
    ).status_code == 422


def test_admin_deadletter_redis_down_returns_503(monkeypatch):
    client, fake = _admin_setup(monkeypatch)
    auth = {"X-Admin-Token": "admin-secret"}
    monkeypatch.setattr(
        fake, "llen", Mock(side_effect=RedisConnectionError("down"))
    )
    for method, path in (
        ("get", "/api/admin/deadletters"),
        ("post", "/api/admin/deadletters/whisper_dead_queue/requeue"),
        ("post", "/api/admin/deadletters/whisper_dead_queue/purge"),
    ):
        response = getattr(client, method)(path, headers=auth)
        assert response.status_code == 503
        assert response.json()["code"] == "queue_unavailable"
        assert response.json()["request_id"]


def test_admin_config_summary_has_no_secrets(monkeypatch):
    client, _ = _admin_setup(monkeypatch, token="admin-secret")
    auth = {"X-Admin-Token": "admin-secret"}
    secrets = {
        "api-secret-token": "api-secret-token",
        "client": "client-secret-token",
        "admin-secret": "admin-secret",
        "metrics-secret": "metrics-secret",
        "redis-secret": "redis-secret",
    }
    monkeypatch.setattr(main, "DORF_API_TOKEN", secrets["api-secret-token"])
    monkeypatch.setattr(main, "CLIENT_TOKENS", {"phone": secrets["client"]})
    monkeypatch.setenv("DORF_CLIENT_TOKENS", json.dumps({"phone": secrets["client"]}))
    monkeypatch.setattr(main, "REDIS_PASSWORD", secrets["redis-secret"])
    monkeypatch.setenv("METRICS_TOKEN", secrets["metrics-secret"])
    monkeypatch.setenv("METRICS_ENABLED", "true")
    monkeypatch.setenv("DORF_TAILSCALE_LOGIN", "")

    response = client.get("/api/admin/config", headers=auth)
    assert response.status_code == 200
    body = response.json()
    text = response.text
    for secret in secrets.values():
        assert secret not in text
    assert body["api"]["name"] == "DORF API"
    assert body["api"]["contract_schema_version"] == 1
    assert body["auth"]["api_token_configured"] is True
    assert body["auth"]["client_tokens_configured"] == 1
    assert body["auth"]["admin_token_configured"] is True
    assert body["auth"]["metrics_enabled"] is True
    assert body["auth"]["metrics_token_configured"] is True
    assert body["redis"]["password_configured"] is True
    assert body["limits"]["max_prompt_chars"] == 4000
    assert body["capabilities"]["desktop_followup_context"] is True
    assert body["capabilities"]["source_queues"] is True
    assert body["languages"]["default"] == "auto"
    assert "mr" in {entry["code"] for entry in body["languages"]["catalog"]}
    assert body["tts"]["providers"]["kokoro"]["voice_count"] > 0
    assert {"derf", "nic", "summarizer"} <= set(body["personas"])
    assert body["personas"]["derf"]["voice"] == "am_adam"

    # Config summary works even while Redis is unavailable.
    monkeypatch.setattr(main, "redis_client", None)
    assert client.get("/api/admin/config", headers=auth).status_code == 200


def test_admin_audit_log_contains_no_request_bodies_or_tokens(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG, logger="dorf.api")
    client, fake = _admin_setup(monkeypatch)
    secret = "SECRET_ADMIN_AUDIT_PAYLOAD_55"
    fake.lpush("whisper_dead_queue", json.dumps({"message": secret}))
    auth = {"X-Admin-Token": "admin-secret", "X-Request-ID": "admin-trace"}
    client.get("/api/admin/queues", headers=auth)
    client.get("/api/admin/deadletters?queue=whisper_dead_queue", headers=auth)
    client.post("/api/admin/deadletters/whisper_dead_queue/requeue?limit=1", headers=auth)
    client.post("/api/admin/deadletters/whisper_dead_queue/purge?limit=1", headers=auth)
    client.get("/api/admin/config", headers=auth)
    assert secret not in caplog.text
    assert "admin-secret" not in caplog.text
    audit_lines = [record.getMessage() for record in caplog.records if "admin.audit" in record.getMessage()]
    assert audit_lines
    assert any("action=deadletters.requeue" in line for line in audit_lines)
    assert any("action=config.read" in line for line in audit_lines)
    assert all("actor=admin" in line for line in audit_lines)
    assert all("outcome=" in line for line in audit_lines)
