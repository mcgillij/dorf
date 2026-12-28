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
        for queue in (main.RESPONSE_QUEUE, main.PET_CHECK_QUEUE):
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
    assert state["queue_position"] == 1
    assert state["queue_depth"] == 2
    assert state["elapsed_seconds"] >= 0
    assert client.get(f"/api/requests/{second}").json()["queue_position"] == 2

    cancelled = client.post(f"/api/pet/requests/{first}/cancel")
    assert cancelled.status_code == 202
    assert cancelled.json()["removed_queues"] == [main.RESPONSE_QUEUE]
    assert db.llen(main.RESPONSE_QUEUE) == 1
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
    db.lpush(f"{main.RESPONSE_QUEUE}:inflight", raw)
    # Remove the queued copy so this simulates a worker holding the claim.
    db.rpop(main.RESPONSE_QUEUE)
    cancelled = client.post(f"/api/requests/{desktop}/cancel")
    assert cancelled.status_code == 202
    assert cancelled.json()["removed_inflight"] == [f"{main.RESPONSE_QUEUE}:inflight"]
    assert db.llen(f"{main.RESPONSE_QUEUE}:inflight") == 0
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
