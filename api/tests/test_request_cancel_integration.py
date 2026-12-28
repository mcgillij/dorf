"""Exercise request cancel/stage Lua against a disposable Redis server."""
import json
import os
import time

import pytest
import redis
from fastapi.testclient import TestClient

import main

PORT = os.getenv("DORF_TEST_REDIS_PORT")
pytestmark = pytest.mark.skipif(not PORT, reason="run via scripts/run-redis-tests.sh")


@pytest.fixture
def live(monkeypatch):
    with redis.Redis(host="127.0.0.1", port=int(PORT), decode_responses=True) as db:
        db.flushdb()
        monkeypatch.setattr(main, "redis_client", db)
        monkeypatch.setattr(main, "DORF_API_TOKEN", "test")
        monkeypatch.setattr(main, "DORF_TAILSCALE_LOGIN", "")
        for queue in main._HEALTH_CONFIG["required_workers"]:
            db.set(f"worker_ready:{queue}", "1", ex=60)
        try:
            with TestClient(main.app, headers={"X-Dorf-Token": "test"}) as client:
                yield client, db
        finally:
            db.flushdb()


def test_submit_stage_cancel_queue_removal_and_repeat(live):
    client, db = live
    first = client.post("/api/process_query", json={"query": "first", "client": "android"}).json()["unique_id"]
    second = client.post("/api/process_query", json={"query": "second"}).json()["unique_id"]

    staged = json.loads(db.get(f"request_stage:{first}"))
    assert staged["stage"] == "queued"
    assert staged["source"] == "android"
    assert db.get(f"pet_stage:{first}") == "queued"
    assert json.loads(db.get(f"request_stage:{second}"))["source"] == "godot"
    assert db.get(f"pet_stage:{second}") is None

    state = client.get(f"/api/requests/{first}").json()
    assert state["queue"] == main.ANDROID_RESPONSE_QUEUE
    assert state["queue_position"] == 1
    assert state["queue_depth"] == 1
    assert state["elapsed_seconds"] >= 0
    second_state = client.get(f"/api/requests/{second}").json()
    assert second_state["queue"] == main.DESKTOP_RESPONSE_QUEUE
    assert second_state["queue_position"] == 1
    assert second_state["queue_depth"] == 1

    cancelled = client.post(f"/api/pet/requests/{first}/cancel")
    assert cancelled.status_code == 202
    assert cancelled.json()["removed_queues"] == [main.ANDROID_RESPONSE_QUEUE]
    assert db.llen(main.ANDROID_RESPONSE_QUEUE) == 0
    assert db.llen(main.DESKTOP_RESPONSE_QUEUE) == 1
    assert json.loads(db.get(f"pet_result:{first}"))["cancelled"] is True
    assert 0 < db.ttl(f"request_cancel:{first}") <= main._REQUEST_CANCEL_TTL_S
    assert client.get(f"/api/pet/requests/{first}").json() == {"stage": "cancelled"}
    assert client.get(f"/api/requests/{first}").json()["stage"] == "cancelled"

    repeated = client.delete(f"/api/requests/{first}")
    assert repeated.status_code == 202
    assert repeated.json()["status"] == "already_cancelled"

    ready = {"response": "saved", "speech_on_demand": True}
    db.set(f"pet_result:{second}", json.dumps(ready), ex=3600)
    conflict = client.post(f"/api/pet/requests/{second}/cancel")
    assert conflict.status_code == 409
    assert json.loads(db.get(f"pet_result:{second}")) == ready


def test_cancel_inflight_desktop_and_tts_stage(live):
    client, db = live
    desktop = client.post("/api/process_query", json={"query": "desktop"}).json()["unique_id"]
    raw = json.dumps({"unique_id": desktop, "message": "desktop", "source": "godot"})
    db.lpush(f"{main.DESKTOP_RESPONSE_QUEUE}:inflight", raw)
    # Remove the queued copy so this simulates a worker holding the claim.
    db.rpop(main.DESKTOP_RESPONSE_QUEUE)
    cancelled = client.post(f"/api/requests/{desktop}/cancel")
    assert cancelled.status_code == 202
    assert cancelled.json()["removed_inflight"] == [f"{main.DESKTOP_RESPONSE_QUEUE}:inflight"]
    assert db.llen(f"{main.DESKTOP_RESPONSE_QUEUE}:inflight") == 0
    assert db.get(f"pet_response:{desktop}") == ""
    assert client.post("/api/fetch_response", json={"unique_id": desktop}).json() == {"response": ""}
    assert client.delete(f"/api/requests/{desktop}").json()["status"] == "already_cancelled"

    speech_id = "speech-stage"
    db.set(
        f"request_stage:{speech_id}",
        json.dumps({
            "request_id": speech_id,
            "stage": "ready",
            "source": "android",
            "queued_at": time.time() - 2,
            "finished_at": time.time() - 1,
        }),
        ex=3600,
    )
    db.set(f"pet_result:{speech_id}", json.dumps({"response": "hello", "speech_on_demand": True}), ex=3600)
    assert client.post(f"/api/pet/requests/{speech_id}/speech").status_code == 202
    stage = json.loads(db.get(f"request_stage:{speech_id}"))
    assert stage["tts_status"] == "tts_queued"
    assert db.llen(main.PET_TTS_QUEUE) == 1
    assert client.get(f"/api/requests/{speech_id}").json()["tts_status"] == "tts_queued"


def test_real_per_client_queue_cap_and_stage_caller(live, monkeypatch):
    client, db = live
    monkeypatch.setattr(
        main, "CLIENT_TOKENS", {"phone": "phone-token", "tablet": "tablet-token"}
    )
    monkeypatch.setattr(main, "_CLIENT_QUEUE_LIMIT", 1)
    monkeypatch.setattr(
        main,
        "_QUEUE_LIMITS",
        {**main._QUEUE_LIMITS, main.DESKTOP_RESPONSE_QUEUE: 4},
    )
    monkeypatch.setattr(main, "_CLIENT_RATE_LIMIT_PER_MINUTE", 100)

    first = client.post(
        "/api/process_query",
        json={"query": "phone one"},
        headers={"X-Dorf-Token": "phone-token"},
    )
    assert first.status_code == 200
    assert json.loads(db.get(f"request_stage:{first.json()['unique_id']}"))["caller"] == "phone"
    capped = client.post(
        "/api/process_query",
        json={"query": "phone two"},
        headers={"X-Dorf-Token": "phone-token"},
    )
    assert capped.status_code == 503
    assert capped.json()["code"] == "queue_full"
    assert capped.headers["X-Queue-Depth"] == "1"
    assert capped.headers["X-Queue-Limit"] == "1"
    tablet = client.post(
        "/api/process_query",
        json={"query": "tablet one"},
        headers={"X-Dorf-Token": "tablet-token"},
    )
    assert tablet.status_code == 200
    history = client.get(
        "/api/requests?limit=5", headers={"X-Dorf-Token": "tablet-token"}
    ).json()["requests"]
    assert {entry["caller"] for entry in history} == {"phone", "tablet"}


def test_real_stage_and_history_ttls_use_effective_config(live, monkeypatch):
    client, db = live
    monkeypatch.setattr(main, "_REQUEST_STAGE_TTL_S", 88)
    monkeypatch.setattr(main, "_REQUEST_HISTORY_TTL_S", 77)
    uid = client.post(
        "/api/process_query",
        json={"query": "ttl", "client": "android"},
    ).json()["unique_id"]
    assert 0 < db.ttl(f"request_stage:{uid}") <= 88
    assert 0 < db.ttl(f"pet_stage:{uid}") <= 88
    assert 0 < db.ttl(f"request_caller:{uid}") <= 88
    assert 0 < db.ttl(f"request_history:{uid}") <= 77
    assert 0 < db.ttl(main.REQUEST_HISTORY_INDEX_KEY) <= 77


def test_real_request_history_purge_and_terminal_delete(live, tmp_path, monkeypatch):
    client, db = live
    monkeypatch.setenv("AUDIO_OUTPUT_DIR", str(tmp_path))
    audio_dir = tmp_path / "pet-speech"
    audio_dir.mkdir()
    first = client.post("/api/process_query", json={"query": "history secret one"}).json()["unique_id"]
    second = client.post("/api/process_query", json={"query": "history secret two"}).json()["unique_id"]
    history = client.get("/api/requests?limit=10")
    assert history.status_code == 200
    body = history.json()
    assert [entry["request_id"] for entry in body["requests"]] == [second, first]
    assert "history secret" not in history.text
    assert 0 < db.ttl(f"request_history:{first}") <= main._REQUEST_HISTORY_TTL_S

    # Cancel updates history metadata.
    assert client.post(f"/api/requests/{first}/cancel").status_code == 202
    entries = {entry["request_id"]: entry for entry in client.get("/api/requests").json()["requests"]}
    assert entries[first]["cancelled"] is True
    assert entries[first]["stage"] == "cancelled"

    wav = audio_dir / f"pet_{second}.wav"
    wav.write_bytes(b"RIFF")
    db.set(f"pet_tts:{second}", str(wav), ex=600)
    db.set(f"pet_tts_error:{second}", "failed", ex=600)
    db.set(f"request_caller:{second}", "desktop", ex=600)
    purged = client.delete(f"/api/requests/{second}/purge")
    assert purged.status_code == 200
    assert purged.json()["removed_files"] == 1
    assert not wav.exists()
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
        assert db.get(f"{prefix}:{second}") is None, prefix
    assert db.zscore(main.REQUEST_HISTORY_INDEX_KEY, second) is None
    assert db.get(f"request_history:{first}") is not None

    # DELETE purges a completed request but cancels a pending one.
    ready_id = client.post("/api/process_query", json={"query": "ready"}).json()["unique_id"]
    db.set(f"pet_result:{ready_id}", json.dumps({"response": "done"}), ex=600)
    terminal = client.delete(f"/api/requests/{ready_id}")
    assert terminal.status_code == 200
    assert terminal.json()["status"] == "purged"
    assert db.get(f"pet_result:{ready_id}") is None
    assert db.get(f"request_history:{ready_id}") is None
