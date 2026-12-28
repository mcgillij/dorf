import json
import time
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from redis.exceptions import ConnectionError

import main
from main import app
from request_harness import make_fake


@pytest.fixture
def api(monkeypatch):
    fake = make_fake(monkeypatch)
    with TestClient(app) as client:
        yield client, fake


def _submit(http, query="hello", headers=None, **extra):
    response = http.post(
        "/api/process_query", json={"query": query, **extra}, headers=headers
    )
    assert response.status_code == 200, response.text
    return response.json()["unique_id"]


def test_request_history_records_bounded_metadata_without_prompt_text(api, monkeypatch):
    client, fake = api
    monkeypatch.setattr(main, "_REQUEST_HISTORY_MAX", 2)
    first = _submit(client, "secret-prompt-one")
    second = _submit(client, "secret-prompt-two")
    third = _submit(client, "secret-prompt-three")

    assert fake.get(f"request_history:{first}") is None
    history = client.get("/api/requests?limit=10")
    assert history.status_code == 200
    body = history.json()
    assert body["newest_first"] is True
    assert body["max_limit"] == main._REQUEST_HISTORY_LIST_LIMIT_MAX
    assert body["count"] == 2
    entries = body["requests"]
    assert [entry["request_id"] for entry in entries] == [third, second]
    assert all(entry["stage"] == "queued" for entry in entries)
    assert all(entry["caller"] == "legacy" for entry in entries)
    assert all(entry["source"] == "godot" for entry in entries)
    assert "secret-prompt" not in history.text
    for request_id in (first, second, third):
        raw = fake.get(f"request_history:{request_id}")
        if raw is not None:
            assert "secret-prompt" not in raw
        assert fake.get(f"request_stage:{request_id}") is not None
        assert "secret-prompt" not in (fake.get(f"request_stage:{request_id}") or "")
    indexed = fake.zrange(main.REQUEST_HISTORY_INDEX_KEY, 0, -1)
    assert len(indexed) == 2

    assert client.get("/api/requests?limit=0").status_code == 422
    assert (
        client.get(
            f"/api/requests?limit={main._REQUEST_HISTORY_LIST_LIMIT_MAX + 1}"
        ).status_code
        == 422
    )
    assert client.get("/api/requests?limit=1").json()["count"] == 1


def test_request_history_requires_auth_when_configured(api, monkeypatch):
    client, _ = api
    monkeypatch.setattr(main, "DORF_API_TOKEN", "history-token")
    assert client.get("/api/requests").status_code == 401
    ok = client.get("/api/requests", headers={"X-Dorf-Token": "history-token"})
    assert ok.status_code == 200
    assert ok.json()["requests"] == []


def test_request_history_merges_stages_results_tts_and_cancel(api, monkeypatch):
    client, fake = api
    monkeypatch.setattr(main, "DORF_API_TOKEN", "test-token")
    headers = {"X-Dorf-Token": "test-token"}
    uid = _submit(client, "android query", headers=headers, client="android")
    entry = client.get("/api/requests", headers=headers).json()["requests"][0]
    assert entry["request_id"] == uid
    assert entry["stage"] == "queued"
    assert entry["result_ready"] is False
    assert entry["tts_status"] is None

    stage = json.loads(fake.get(f"request_stage:{uid}"))
    stage.update({"stage": "generating", "updated_at": time.time()})
    fake.set(f"request_stage:{uid}", json.dumps(stage), ex=3600)
    fake.set(
        f"pet_result:{uid}",
        json.dumps({"response": "answer text", "speech_on_demand": True}),
        ex=3600,
    )
    fake.set(f"pet_tts:{uid}", "/tmp/pet.wav", ex=600)
    entry = client.get("/api/requests", headers=headers).json()["requests"][0]
    assert entry["stage"] == "ready"
    assert entry["result_ready"] is True
    assert entry["result_status"] == "ready"
    assert entry["tts_status"] == "tts_ready"
    assert "answer text" not in json.dumps(entry)
    assert "android query" not in json.dumps(entry)

    cancelled_id = _submit(client, "cancel me", headers=headers)
    cancelled = client.post(f"/api/requests/{cancelled_id}/cancel", headers=headers)
    assert cancelled.status_code == 202
    cancelled_entry = next(
        item
        for item in client.get("/api/requests", headers=headers).json()["requests"]
        if item["request_id"] == cancelled_id
    )
    assert cancelled_entry["stage"] == "cancelled"
    assert cancelled_entry["cancelled"] is True


def test_request_purge_cleans_keys_history_queue_and_pet_wav(api, monkeypatch, tmp_path):
    client, fake = api
    audio_dir = tmp_path / "pet-speech"
    audio_dir.mkdir()
    monkeypatch.setenv("AUDIO_OUTPUT_DIR", str(tmp_path))
    uid = _submit(client, "purge me")
    other_id = _submit(client, "keep me")
    other_wav = audio_dir / f"pet_{other_id}.wav"
    other_wav.write_bytes(b"keep")

    wav = audio_dir / f"pet_{uid}.wav"
    wav.write_bytes(b"inside")
    outside = tmp_path / "outside.wav"
    outside.write_bytes(b"outside")
    symlink = audio_dir / f"pet_{uid}-link.wav"
    symlink.symlink_to(outside)
    fake.set(f"pet_tts:{uid}", str(symlink), ex=600)
    fake.set(f"pet_tts_requested:{uid}", "attempt", ex=600)
    fake.set(f"pet_tts_error:{uid}", "failed", ex=600)
    fake.set(f"request_cancel:{uid}", "1", ex=600)
    fake.set(f"pet_stage:{uid}", "working", ex=600)
    fake.set(f"pet_result:{uid}", json.dumps({"response": "hidden"}), ex=600)
    fake.set(f"pet_response:{uid}", "desktop", ex=600)
    fake.set(f"response:{uid}", "legacy", ex=600)
    fake.set("unrelated:key", "keep")

    purged = client.delete(f"/api/requests/{uid}/purge")
    assert purged.status_code == 200, purged.text
    body = purged.json()
    assert body["status"] == "purged"
    assert body["removed"] is True
    assert body["removed_files"] == 1
    assert body["removed_keys"] >= 7
    assert main.DESKTOP_RESPONSE_QUEUE in body["removed_queues"]

    for prefix in (
        main.REQUEST_STAGE_KEY_PREFIX,
        main.PET_STAGE_KEY_PREFIX,
        main.PET_RESULT_KEY_PREFIX,
        main.PET_RESPONSE_KEY_PREFIX,
        main.RESPONSE_KEY_PREFIX,
        main.PET_TTS_KEY_PREFIX,
        main.PET_TTS_REQUESTED_KEY_PREFIX,
        main.PET_TTS_ERROR_KEY_PREFIX,
        main.REQUEST_CANCEL_KEY_PREFIX,
        main.REQUEST_HISTORY_KEY_PREFIX,
        main.REQUEST_CALLER_KEY_PREFIX,
    ):
        assert fake.get(f"{prefix}:{uid}") is None, prefix
    assert wav.exists() is False
    assert outside.read_bytes() == b"outside"
    assert symlink.is_symlink()
    assert other_wav.read_bytes() == b"keep"
    assert fake.get("unrelated:key") == "keep"
    assert fake.get(f"request_stage:{other_id}") is not None
    assert fake.get(f"request_history:{other_id}") is not None
    assert fake.zscore(main.REQUEST_HISTORY_INDEX_KEY, uid) is None
    listed_ids = [item["request_id"] for item in client.get("/api/requests").json()["requests"]]
    assert uid not in listed_ids
    assert other_id in listed_ids

    # Unknown and invalid IDs are rejected, and a repeated purge is a 404.
    assert client.delete(f"/api/requests/{uid}/purge").status_code == 404
    assert client.delete("/api/requests/bad.char/purge").status_code == 422
    assert client.post("/api/requests/bad.char/purge").status_code == 422
    assert client.delete("/api/requests/missing/purge").status_code == 404


def test_delete_terminal_request_purges_but_delete_pending_cancels(api):
    client, fake = api
    ready_id = _submit(client, "ready")
    fake.set(f"pet_result:{ready_id}", json.dumps({"response": "done"}), ex=600)
    fake.set(f"request_stage:{ready_id}", json.dumps({
        "request_id": ready_id, "stage": "ready", "source": "android", "cancelled": False,
    }), ex=600)
    purged = client.delete(f"/api/requests/{ready_id}")
    assert purged.status_code == 200
    assert purged.json()["status"] == "purged"
    assert fake.get(f"pet_result:{ready_id}") is None
    assert fake.get(f"request_stage:{ready_id}") is None
    assert fake.get(f"request_history:{ready_id}") is None

    pending_id = _submit(client, "pending")
    cancelled = client.delete(f"/api/requests/{pending_id}")
    assert cancelled.status_code == 202
    assert cancelled.json()["status"] == "accepted"
    assert json.loads(fake.get(f"request_stage:{pending_id}"))["stage"] == "cancelled"
    # Cancelled requests keep their cancellation result until explicitly purged.
    repeat = client.delete(f"/api/requests/{pending_id}")
    assert repeat.status_code == 202
    assert repeat.json()["status"] == "already_cancelled"
    assert fake.get(f"pet_response:{pending_id}") is not None
    explicit = client.post(f"/api/requests/{pending_id}/purge")
    assert explicit.status_code == 200
    assert fake.get(f"pet_response:{pending_id}") is None
    assert fake.get(f"request_history:{pending_id}") is None


def test_purge_pending_request_removes_queued_job_and_inflight(api):
    client, fake = api
    uid = _submit(client, "queued purge")
    inflight = json.dumps({"unique_id": uid, "message": "x", "source": "godot"})
    fake.lpush(f"{main.DESKTOP_RESPONSE_QUEUE}:inflight", inflight)
    response = client.delete(f"/api/requests/{uid}/purge")
    assert response.status_code == 200
    body = response.json()
    assert main.DESKTOP_RESPONSE_QUEUE in body["removed_queues"]
    assert f"{main.DESKTOP_RESPONSE_QUEUE}:inflight" in body["removed_inflight"]
    assert fake.llen(main.DESKTOP_RESPONSE_QUEUE) == 0
    assert fake.llen(f"{main.DESKTOP_RESPONSE_QUEUE}:inflight") == 0


def test_purge_reports_redis_failure(api, monkeypatch):
    client, fake = api
    uid = _submit(client, "purge error")
    monkeypatch.setattr(fake, "eval", Mock(side_effect=ConnectionError("down")))
    response = client.delete(f"/api/requests/{uid}/purge")
    assert response.status_code == 503
    assert response.json()["code"] == "queue_unavailable"
    assert "Retry-After" in response.headers


def test_history_ttl_and_env_config_helpers(api, monkeypatch):
    client, fake = api
    monkeypatch.setattr(main, "_REQUEST_HISTORY_TTL_S", 123)
    uid = _submit(client, "ttl")
    assert 0 < fake.ttl(f"request_history:{uid}") <= 123
    assert 0 < fake.ttl(main.REQUEST_HISTORY_INDEX_KEY) <= 123

    monkeypatch.setenv("REQUEST_HISTORY_TTL_S", "42")
    assert main._env_positive_int("REQUEST_HISTORY_TTL_S", 3600) == 42
    monkeypatch.setenv("REQUEST_HISTORY_TTL_S", "not-a-number")
    assert main._env_positive_int("REQUEST_HISTORY_TTL_S", 3600) == 3600
    monkeypatch.setenv("REQUEST_HISTORY_TTL_S", "0")
    assert main._env_positive_int("REQUEST_HISTORY_TTL_S", 3600) == 1
    monkeypatch.setenv("CLIENT_RATE_LIMIT_PER_MINUTE", "0")
    assert (
        main._env_positive_int("CLIENT_RATE_LIMIT_PER_MINUTE", 30, minimum=0)
        == 0
    )
    assert main._env_positive_int("UNSET_DORF_TEST_TTL", 3600) == 3600

    caps = client.get("/api/capabilities").json()
    assert caps["limits"]["request_history_ttl_s"] == main._REQUEST_HISTORY_TTL_S
    assert caps["ttls"]["request_history_ttl_s"] == main._REQUEST_HISTORY_TTL_S
    assert caps["limits"]["response_ttl_s"] == main._RESPONSE_TTL_S
    assert caps["limits"]["request_stage_ttl_s"] == main._REQUEST_STAGE_TTL_S
    assert caps["limits"]["request_cancel_ttl_s"] == main._REQUEST_CANCEL_TTL_S
    assert caps["limits"]["pet_tts_ttl_s"] == main._PET_TTS_TTL_S
