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
        for queue in main._HEALTH_CONFIG["required_workers"]:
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
    assert db.llen(main.ANDROID_RESPONSE_QUEUE) == 1
    assert json.loads(db.rpop(main.ANDROID_RESPONSE_QUEUE))["unique_id"] == results[0]
    assert 0 < db.ttl(f"pet_stage:{results[0]}") <= 3600
    assert 0 < db.ttl("pet_submission:simultaneous") <= 3600
    db.expire("pet_submission:simultaneous", 0)
    assert submit().json()["unique_id"] != results[0]
    assert db.rpop(main.ANDROID_RESPONSE_QUEUE)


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
    monkeypatch.setattr(
        main,
        "_QUEUE_LIMITS",
        {**main._QUEUE_LIMITS, main.ANDROID_RESPONSE_QUEUE: 1},
    )

    def submit(query="hi", key="existing"):
        return client.post("/api/process_query", json={"query": query, "client": "android"},
                           headers={"Idempotency-Key": key})

    original = submit().json()["unique_id"]
    assert submit(key="new").status_code == 503
    assert submit().json() == {"unique_id": original}
    assert submit("GPU load", "check").status_code == 200
    db.delete(f"worker_ready:{main.ANDROID_RESPONSE_QUEUE}")
    assert submit(key="new").status_code == 503
    assert submit().json() == {"unique_id": original}
    assert submit(query="changed").status_code == 409
    assert db.llen(main.ANDROID_RESPONSE_QUEUE) == db.llen(main.PET_CHECK_QUEUE) == 1
    assert db.llen(main.DESKTOP_RESPONSE_QUEUE) == 0
    db.delete(
        main.ANDROID_RESPONSE_QUEUE,
        main.DESKTOP_RESPONSE_QUEUE,
        main.PET_CHECK_QUEUE,
    )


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
        queue = main.ANDROID_RESPONSE_QUEUE if mobile else main.DESKTOP_RESPONSE_QUEUE
        assert db.rpop(queue)
    assert submit(not mobile).status_code == 409
    assert submit(mobile).json() == {"unique_id": uid}
    assert db.llen(main.ANDROID_RESPONSE_QUEUE) == 0
    assert db.llen(main.DESKTOP_RESPONSE_QUEUE) == 0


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
    assert db.rpop(main.DESKTOP_RESPONSE_QUEUE)

    scoped = submit("session-to-session", "scope-a")
    assert scoped.status_code == 200
    assert submit("session-to-session", "scope-b").status_code == 409
    assert submit("session-to-session", "scope-a").json() == scoped.json()
    assert db.rpop(main.DESKTOP_RESPONSE_QUEUE)


def test_followup_change_conflicts(live):
    client, db = live

    def submit(answer):
        return client.post("/api/process_query", headers={"Idempotency-Key": "context"}, json={
            "client": "android", "query": "why?", "context": {"question": "first", "answer": answer},
        })

    assert submit("yes").status_code == 200
    assert submit("no").status_code == 409
    assert db.rpop(main.ANDROID_RESPONSE_QUEUE)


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


def test_source_queue_routing_readiness_and_bounds_real_lua(live, monkeypatch):
    client, db = live
    monkeypatch.setattr(
        main,
        "_QUEUE_LIMITS",
        {
            **main._QUEUE_LIMITS,
            main.ANDROID_RESPONSE_QUEUE: 2,
            main.DESKTOP_RESPONSE_QUEUE: 3,
            main.PET_CHECK_QUEUE: 4,
        },
    )
    for queue in (
        main.ANDROID_RESPONSE_QUEUE,
        main.DESKTOP_RESPONSE_QUEUE,
        main.PET_CHECK_QUEUE,
    ):
        db.delete(queue)
    db.delete(f"{main.CLIENT_RATE_KEY_PREFIX}:desktop")
    db.delete(f"{main.CLIENT_RATE_KEY_PREFIX}:tailscale")

    android = client.post(
        "/api/process_query", json={"query": "phone", "client": "android"}
    )
    assert android.status_code == 200
    desktop = client.post("/api/process_query", json={"query": "desktop"})
    assert desktop.status_code == 200
    quick = client.post(
        "/api/process_query", json={"query": "GPU load", "client": "android"}
    )
    assert quick.status_code == 200
    assert db.llen(main.ANDROID_RESPONSE_QUEUE) == 1
    assert db.llen(main.DESKTOP_RESPONSE_QUEUE) == 1
    assert db.llen(main.PET_CHECK_QUEUE) == 1
    assert json.loads(db.get(f"request_stage:{android.json()['unique_id']}"))["queue"] == (
        main.ANDROID_RESPONSE_QUEUE
    )
    assert json.loads(db.get(f"request_stage:{desktop.json()['unique_id']}"))["queue"] == (
        main.DESKTOP_RESPONSE_QUEUE
    )

    db.delete(f"worker_ready:{main.ANDROID_RESPONSE_QUEUE}")
    offline = client.post(
        "/api/process_query", json={"query": "offline", "client": "android"}
    )
    assert offline.status_code == 503
    assert offline.json()["code"] == "worker_offline"
    assert offline.headers["X-Queue-Limit"] == "2"
    assert offline.headers["X-Queue-Depth"] == "1"
    assert client.post("/api/process_query", json={"query": "still ok"}).status_code == 200
    db.set(f"worker_ready:{main.ANDROID_RESPONSE_QUEUE}", "1", ex=60)

    # Fill the Android queue to its per-queue bound; desktop still admits.
    assert client.post(
        "/api/process_query", json={"query": "phone-2", "client": "android"}
    ).status_code == 200
    full = client.post(
        "/api/process_query", json={"query": "phone-full", "client": "android"}
    )
    assert full.status_code == 503
    assert full.json()["code"] == "queue_full"
    assert full.headers["X-Queue-Depth"] == "2"
    assert full.headers["X-Queue-Limit"] == "2"
    assert int(full.headers["Retry-After"]) >= 1
    assert client.post("/api/process_query", json={"query": "desktop room"}).status_code == 200
    assert db.llen(main.DESKTOP_RESPONSE_QUEUE) == 3
    for queue in (
        main.ANDROID_RESPONSE_QUEUE,
        main.DESKTOP_RESPONSE_QUEUE,
        main.PET_CHECK_QUEUE,
    ):
        db.delete(queue)


def test_real_cancel_and_purge_scan_old_and_new_queues(live):
    client, db = live
    for queue in main._REQUEST_SCAN_QUEUES:
        db.delete(queue, f"{queue}:inflight")

    android = client.post(
        "/api/process_query", json={"query": "android", "client": "android"}
    ).json()["unique_id"]
    desktop = client.post("/api/process_query", json={"query": "desktop"}).json()["unique_id"]
    quick = client.post("/api/process_query", json={"query": "GPU load"}).json()["unique_id"]
    assert db.llen(main.ANDROID_RESPONSE_QUEUE) == 1
    assert db.llen(main.DESKTOP_RESPONSE_QUEUE) == 1
    assert db.llen(main.PET_CHECK_QUEUE) == 1

    for uid, queue in (
        (android, main.ANDROID_RESPONSE_QUEUE),
        (desktop, main.DESKTOP_RESPONSE_QUEUE),
        (quick, main.PET_CHECK_QUEUE),
    ):
        response = client.post(f"/api/requests/{uid}/cancel")
        assert response.status_code == 202, response.text
        assert response.json()["removed_queues"] == [queue]
        assert db.llen(queue) == 0

    # Old pet jobs still queued on response_queue are found and cancelled with
    # their existing mobile/desktop result semantics.
    legacy_phone = "legacy-phone-real"
    legacy_pet = "legacy-pet-real"
    db.lpush(
        main.RESPONSE_QUEUE,
        json.dumps({"unique_id": legacy_phone, "message": "old", "source": "android"}),
        json.dumps({"unique_id": legacy_pet, "message": "old", "source": "godot"}),
    )
    for uid, source in ((legacy_phone, "android"), (legacy_pet, "godot")):
        db.set(
            f"request_stage:{uid}",
            json.dumps({
                "request_id": uid,
                "stage": "queued",
                "source": source,
                "queue": main.RESPONSE_QUEUE,
                "queued_at": 1.0,
            }),
            ex=3600,
        )
    db.set(f"pet_stage:{legacy_phone}", "queued", ex=3600)

    phone_cancel = client.post(f"/api/requests/{legacy_phone}/cancel")
    assert phone_cancel.status_code == 202
    assert phone_cancel.json()["removed_queues"] == [main.RESPONSE_QUEUE]
    assert json.loads(db.get(f"pet_result:{legacy_phone}"))["cancelled"] is True
    pet_cancel = client.post(f"/api/requests/{legacy_pet}/cancel")
    assert pet_cancel.status_code == 202
    assert pet_cancel.json()["removed_queues"] == [main.RESPONSE_QUEUE]
    assert db.get(f"pet_response:{legacy_pet}") == ""
    assert db.llen(main.RESPONSE_QUEUE) == 0

    purge_id = "purge-all-real"
    raw = json.dumps({"unique_id": purge_id, "message": "x", "source": "android"})
    for queue in main._REQUEST_SCAN_QUEUES:
        db.lpush(queue, raw)
        db.lpush(f"{queue}:inflight", raw)
    db.set(
        f"request_stage:{purge_id}",
        json.dumps({"request_id": purge_id, "stage": "queued", "source": "android"}),
        ex=3600,
    )
    purged = client.delete(f"/api/requests/{purge_id}/purge")
    assert purged.status_code == 200, purged.text
    body = purged.json()
    assert set(body["removed_queues"]) == set(main._REQUEST_SCAN_QUEUES)
    assert set(body["removed_inflight"]) == {
        f"{queue}:inflight" for queue in main._REQUEST_SCAN_QUEUES
    }
    for queue in main._REQUEST_SCAN_QUEUES:
        assert db.llen(queue) == 0
        assert db.llen(f"{queue}:inflight") == 0
    assert db.get(f"request_stage:{purge_id}") is None


def test_real_redis_attachment_media_query_and_purge(live, tmp_path, monkeypatch):
    client, db = live
    monkeypatch.setenv("API_MEDIA_DIR", str(tmp_path / "api-media"))
    gif = (
        b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff"
        b"!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00"
        b"\x00\x02\x02D\x01\x00;"
    )
    upload = client.post(
        "/api/attachments",
        content=gif,
        headers={"Content-Type": "image/gif", "X-File-Name": "dot.gif"},
    )
    assert upload.status_code == 201, upload.text
    media_id = upload.json()["attachment_id"]
    assert 0 < db.ttl(f"api_attachment:{media_id}") <= main._MEDIA_ATTACHMENT_TTL_S
    served = client.get(f"/api/media/{media_id}")
    assert served.status_code == 200
    assert served.content == gif
    assert served.headers["content-type"] == "image/gif"

    headers = {"Idempotency-Key": f"media-{media_id}"}
    payload = {
        "query": "describe image",
        "client": "android",
        "attachments": [media_id],
    }
    first = client.post("/api/process_query", json=payload, headers=headers)
    assert first.status_code == 200, first.text
    uid = first.json()["unique_id"]
    task = json.loads(db.rpop(main.ANDROID_RESPONSE_QUEUE))
    assert task["unique_id"] == uid
    assert task["attachments"][0]["attachment_id"] == media_id
    assert "path" not in task["attachments"][0]
    replay = client.post("/api/process_query", json=payload, headers=headers)
    assert replay.status_code == 200
    assert replay.json()["unique_id"] == uid
    assert db.llen(main.ANDROID_RESPONSE_QUEUE) == 0

    generated_file = tmp_path / "api-media" / "generatedreal.png"
    generated_file.write_bytes(gif)
    db.set(
        "api_media:generatedreal",
        json.dumps(
            {
                "id": "generatedreal",
                "media_id": "generatedreal",
                "kind": "image",
                "mime": "image/gif",
                "bytes": len(gif),
                "width": 1,
                "height": 1,
                "ext": "gif",
                "expires_at": int(__import__("time").time()) + 600,
                "request_id": uid,
            }
        ),
        ex=600,
    )
    generated_file_gif = tmp_path / "api-media" / "generatedreal.gif"
    generated_file.rename(generated_file_gif)
    assert client.get("/api/media/generatedreal").content == gif

    purged = client.delete(f"/api/requests/{uid}/purge")
    assert purged.status_code == 200, purged.text
    assert db.get("api_media:generatedreal") is None
    assert not generated_file_gif.exists()
    deleted = client.delete(f"/api/attachments/{media_id}")
    assert deleted.status_code == 200
    assert db.get(f"api_attachment:{media_id}") is None
    assert client.get(f"/api/media/{media_id}").status_code == 404
    assert not (tmp_path / "api-media" / f"{media_id}.gif").exists()
