"""Exercise real submission and speech scripts in a disposable Redis 8 server."""
import json
import os
import wave
from concurrent.futures import ThreadPoolExecutor

import pytest
import redis
from fastapi.testclient import TestClient

import main

PORT = os.getenv("DORF_TEST_REDIS_PORT")
pytestmark = pytest.mark.skipif(not PORT, reason="run via scripts/run-redis-tests.sh")


@pytest.fixture
def live(monkeypatch):
    with redis.Redis(host="127.0.0.1", port=int(PORT), decode_responses=True) as db:
        monkeypatch.setattr(main, "redis_client", db)
        monkeypatch.setattr(main, "DORF_API_TOKEN", "test")
        for queue in (main.RESPONSE_QUEUE, main.PET_CHECK_QUEUE):
            db.set(f"worker_ready:{queue}", "1", ex=60)
        with TestClient(main.app, headers={"X-Dorf-Token": "test"}) as client:
            yield client, db


def test_concurrent_submission_conflict_and_expiry(live):
    client, db = live

    def submit(query="hi"):
        return client.post("/api/process_query", json={"query": query, "client": "android"},
                           headers={"Idempotency-Key": "simultaneous"})

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: submit().json()["unique_id"], range(8)))
    assert len(set(results)) == 1
    assert submit("changed").status_code == 409
    assert db.llen(main.RESPONSE_QUEUE) == 1
    assert json.loads(db.rpop(main.RESPONSE_QUEUE))["unique_id"] == results[0]
    assert 0 < db.ttl(f"pet_stage:{results[0]}") <= 3600
    assert 0 < db.ttl("pet_submission:simultaneous") <= 3600
    db.expire("pet_submission:simultaneous", 0)
    assert submit().json()["unique_id"] != results[0]
    assert db.rpop(main.RESPONSE_QUEUE)


def test_concurrent_replay(live):
    client, db = live
    db.set("pet_result:replay", json.dumps({"response": "hello"}), ex=3600)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: client.post("/api/pet/requests/replay/speech"), range(8)))
    assert all(r.status_code == 202 for r in results)
    assert db.llen("pet_tts_queue") == 1
    assert json.loads(db.rpop("pet_tts_queue"))["response"] == "hello"
    assert 0 < db.ttl("pet_tts_requested:replay") <= 600


def test_admission_requires_a_ready_worker_and_keeps_existing_retries(live, monkeypatch):
    client, db = live
    monkeypatch.setattr(main, "_QUEUE_LIMIT", 1)

    def submit(query="hi", key="existing"):
        return client.post("/api/process_query", json={"query": query, "client": "android"},
                           headers={"Idempotency-Key": key})

    original = submit().json()["unique_id"]
    assert submit(key="new").status_code == 503
    assert submit().json() == {"unique_id": original}
    assert submit("GPU load", "check").status_code == 200
    db.delete(f"worker_ready:{main.RESPONSE_QUEUE}")
    assert submit(key="new").status_code == 503
    assert submit().json() == {"unique_id": original}
    assert submit(query="changed").status_code == 409
    assert db.llen(main.RESPONSE_QUEUE) == db.llen(main.PET_CHECK_QUEUE) == 1
    db.delete(main.RESPONSE_QUEUE, main.PET_CHECK_QUEUE)


@pytest.mark.parametrize("mobile", [True, False])
@pytest.mark.parametrize("legacy", [True, False])
def test_retry_mode_conflict(live, mobile, legacy):
    from hashlib import sha256

    client, db = live
    key = f"mode-{mobile}-{legacy}"

    def submit(android):
        return client.post("/api/process_query", json={"query": "same", "client": "android" if android else "godot"},
                           headers={"Idempotency-Key": key})

    if legacy:
        uid = "old-" + key
        db.set("pet_submission:" + key, sha256(json.dumps("same").encode()).hexdigest() + uid, ex=3600)
        if mobile:
            db.set("pet_stage:" + uid, "queued", ex=3600)
    else:
        uid = submit(mobile).json()["unique_id"]
        assert db.rpop(main.RESPONSE_QUEUE)
    assert submit(not mobile).status_code == 409
    assert submit(mobile).json() == {"unique_id": uid}
    assert db.llen(main.RESPONSE_QUEUE) == 0


def test_session_id_change_conflicts(live):
    client, db = live

    def submit(key, session_id=None):
        payload = {"query": "same"}
        if session_id is not None:
            payload["session_id"] = session_id
        return client.post(
            "/api/process_query", json=payload, headers={"Idempotency-Key": key}
        )

    plain = submit("plain-to-session")
    assert plain.status_code == 200
    assert submit("plain-to-session", "scope-a").status_code == 409
    assert db.rpop(main.RESPONSE_QUEUE)

    scoped = submit("session-to-session", "scope-a")
    assert scoped.status_code == 200
    assert submit("session-to-session", "scope-b").status_code == 409
    assert submit("session-to-session", "scope-a").json() == scoped.json()
    assert db.rpop(main.RESPONSE_QUEUE)


def test_followup_change_conflicts(live):
    client, db = live

    def submit(answer):
        return client.post("/api/process_query", headers={"Idempotency-Key": "context"}, json={
            "client": "android", "query": "why?", "context": {"question": "first", "answer": answer},
        })

    assert submit("yes").status_code == 200
    assert submit("no").status_code == 409
    assert db.rpop(main.RESPONSE_QUEUE)


def test_replay_missing_file_and_retry_after_synthesis_failure(live, tmp_path):
    client, db = live
    key = "pet_tts:lost"
    path = tmp_path / "speech.wav"
    with wave.open(str(path), "wb") as output:
        output.setparams((1, 2, 24000, 0, "NONE", ""))
        output.writeframes(b"\0\0")
    db.set("pet_result:lost", json.dumps({"response": "hello"}), ex=3600)
    db.set("pet_tts_requested:lost", "1", ex=500)
    db.set(key, str(path), ex=600)

    def replay():
        return client.post("/api/pet/requests/lost/speech")

    assert replay().status_code == 202
    assert db.llen("pet_tts_queue") == 0
    path.write_bytes(b"RIFF")
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert all(r.status_code == 202 for r in pool.map(lambda _: replay(), range(8)))
    assert db.get(key) is None
    assert db.llen("pet_tts_queue") == 1
    assert json.loads(db.rpop("pet_tts_queue"))["unique_id"] == "lost"
    db.set(key, "failed", ex=600)
    assert replay().status_code == 429
    assert db.llen("pet_tts_queue") == 0
    db.expire(key, 584)
    assert replay().status_code == 202
    assert db.get(key) is None
    assert db.llen("pet_tts_queue") == 1
    db.rpop("pet_tts_queue")


def test_earlier_missing_file_observation_cannot_evict_new_audio_at_same_path(live):
    client, db = live
    keys = ["pet_result:raced", "pet_tts:raced", "pet_tts_requested:raced", "pet_tts_queue"]
    db.set(keys[0], json.dumps({"response": "answer"}), ex=3600)
    assert client.post("/api/pet/requests/raced/speech").status_code == 202
    attempt = json.loads(db.rpop(keys[3]))["attempt"]
    assert db.get(keys[2]) == attempt
    path = "/same/location.wav"
    db.set(keys[1], path, ex=600)
    assert db.eval(main._REQUEST_SPEECH, 4, *keys, "raced", 123, path, "old", "later") == 1
    assert db.get(keys[1]) == path
    assert db.get(keys[2]) == attempt
    assert not db.llen(keys[3])
