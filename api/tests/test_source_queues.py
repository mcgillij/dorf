"""Source/priority queue topology, admission, health, and lifecycle tests."""

import json
import time

import pytest
from fastapi.testclient import TestClient

import main
from main import app
from request_harness import make_fake


@pytest.fixture
def api(monkeypatch):
    fake = make_fake(monkeypatch)
    with TestClient(app) as client:
        yield client, fake


def _submit(http, query="hello", *, headers=None, **extra):
    response = http.post(
        "/api/process_query", json={"query": query, **extra}, headers=headers
    )
    assert response.status_code == 200, response.text
    return response.json()["unique_id"]


def test_contract_declares_explicit_source_queues_and_bounds():
    sources = main._QUEUE_SOURCES
    assert sources == {
        "discord": main.RESPONSE_QUEUE,
        "android": main.ANDROID_RESPONSE_QUEUE,
        "desktop": main.DESKTOP_RESPONSE_QUEUE,
        "quick": main.PET_CHECK_QUEUE,
    }
    assert len(set(sources.values())) == 4
    for queue in sources.values():
        assert main._queue_limit(queue) == 8
        assert queue in main._HEALTH_CONFIG["required_workers"]
        assert queue in main._HEALTH_CONFIG["worker_queues"]
        assert queue in main._HEALTH_CONFIG["queues"]


def test_process_query_routes_sources_quick_checks_and_legacy(api, monkeypatch):
    client, fake = api
    # Legacy unauthenticated desktop stays on the desktop generation queue.
    legacy = _submit(client, "legacy hello")
    legacy_task = json.loads(fake.rpop(main.DESKTOP_RESPONSE_QUEUE))
    assert legacy_task["unique_id"] == legacy
    assert legacy_task["source"] == "godot"
    assert "allow_diagnostics" not in legacy_task
    legacy_stage = json.loads(fake.get(f"request_stage:{legacy}"))
    assert legacy_stage["queue"] == main.DESKTOP_RESPONSE_QUEUE
    assert legacy_stage["source"] == "godot"

    # Legacy quick-check text must not gain diagnostics or the quick queue.
    legacy_check = _submit(client, "  GPU load ")
    legacy_check_task = json.loads(fake.rpop(main.DESKTOP_RESPONSE_QUEUE))
    assert legacy_check_task["unique_id"] == legacy_check
    assert "allow_diagnostics" not in legacy_check_task
    assert fake.llen(main.PET_CHECK_QUEUE) == 0

    monkeypatch.setattr(main, "DORF_API_TOKEN", "desktop-token")
    auth = {"X-Dorf-Token": "desktop-token"}
    desktop = _submit(client, "desktop hello", headers=auth)
    desktop_task = json.loads(fake.rpop(main.DESKTOP_RESPONSE_QUEUE))
    assert desktop_task["unique_id"] == desktop
    assert desktop_task["source"] == "godot"
    assert desktop_task["allow_diagnostics"] is True
    assert json.loads(fake.get(f"request_stage:{desktop}"))["queue"] == (
        main.DESKTOP_RESPONSE_QUEUE
    )

    desktop_check = _submit(client, "GPU load", headers=auth)
    desktop_check_task = json.loads(fake.rpop(main.PET_CHECK_QUEUE))
    assert desktop_check_task["unique_id"] == desktop_check
    assert desktop_check_task["source"] == "godot"
    assert desktop_check_task["allow_diagnostics"] is True
    assert fake.llen(main.DESKTOP_RESPONSE_QUEUE) == 0

    # Follow-up context from a quick-check prompt uses generation, not quick.
    desktop_followup = _submit(
        client,
        "GPU load",
        headers=auth,
        context={"question": "q", "answer": "a"},
    )
    desktop_followup_task = json.loads(fake.rpop(main.DESKTOP_RESPONSE_QUEUE))
    assert desktop_followup_task["unique_id"] == desktop_followup
    assert fake.llen(main.PET_CHECK_QUEUE) == 0

    android = _submit(client, "android hello", headers=auth, client="android")
    android_task = json.loads(fake.rpop(main.ANDROID_RESPONSE_QUEUE))
    assert android_task["unique_id"] == android
    assert android_task["source"] == "android"
    assert fake.get(f"pet_stage:{android}") == "queued"
    android_stage = json.loads(fake.get(f"request_stage:{android}"))
    assert android_stage["queue"] == main.ANDROID_RESPONSE_QUEUE
    assert android_stage["source"] == "android"
    assert fake.llen(main.DESKTOP_RESPONSE_QUEUE) == 0

    android_check = _submit(
        client, "Service health", headers=auth, client="android"
    )
    android_check_task = json.loads(fake.rpop(main.PET_CHECK_QUEUE))
    assert android_check_task["unique_id"] == android_check
    assert android_check_task["source"] == "android"
    assert fake.llen(main.ANDROID_RESPONSE_QUEUE) == 0

    android_followup = _submit(
        client,
        "GPU load",
        headers=auth,
        client="android",
        context={"question": "q", "answer": "a"},
    )
    assert json.loads(fake.rpop(main.ANDROID_RESPONSE_QUEUE))["unique_id"] == (
        android_followup
    )

    # History and SSE stage snapshots carry the source queue name.
    entries = {
        entry["request_id"]: entry
        for entry in client.get("/api/requests?limit=50", headers=auth).json()["requests"]
    }
    assert entries[legacy]["queue"] == main.DESKTOP_RESPONSE_QUEUE
    assert entries[android]["queue"] == main.ANDROID_RESPONSE_QUEUE
    assert entries[desktop_check]["queue"] == main.PET_CHECK_QUEUE
    assert main._read_request_events_sync(android)[0]["queue"] == (
        main.ANDROID_RESPONSE_QUEUE
    )
    assert main._read_request_events_sync(desktop_check)[0]["queue"] == (
        main.PET_CHECK_QUEUE
    )


def test_per_queue_admission_bounds_retry_after_and_rate_limit(api, monkeypatch):
    client, fake = api
    monkeypatch.setattr(main, "DORF_API_TOKEN", "desktop-token")
    client.headers.update({"X-Dorf-Token": "desktop-token"})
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
    monkeypatch.setattr(main, "_ADMISSION_RETRY_AFTER_MIN_S", 1)
    monkeypatch.setattr(main, "_ADMISSION_RETRY_AFTER_MAX_S", 10)
    monkeypatch.setattr(main, "_CLIENT_RATE_LIMIT_PER_MINUTE", 100)

    fake.delete(f"worker_ready:{main.ANDROID_RESPONSE_QUEUE}")
    offline = client.post(
        "/api/process_query", json={"query": "phone", "client": "android"}
    )
    assert offline.status_code == 503
    assert offline.json()["code"] == "worker_offline"
    assert offline.headers["X-Queue-Limit"] == "2"
    assert offline.headers["Retry-After"] == "1"

    # A missing Android worker does not block desktop or quick admission.
    assert client.post("/api/process_query", json={"query": "desktop"}).status_code == 200
    fake.set(f"worker_ready:{main.ANDROID_RESPONSE_QUEUE}", "1")
    fake.delete(f"worker_ready:{main.PET_CHECK_QUEUE}")
    quick_offline = client.post(
        "/api/process_query",
        json={"query": "GPU load", "client": "android"},
    )
    assert quick_offline.status_code == 503
    assert quick_offline.headers["X-Queue-Limit"] == "4"
    fake.set(f"worker_ready:{main.PET_CHECK_QUEUE}", "1")

    for index in range(2):
        accepted = client.post(
            "/api/process_query",
            json={"query": f"phone-{index}", "client": "android"},
        )
        assert accepted.status_code == 200
    full = client.post(
        "/api/process_query", json={"query": "phone-full", "client": "android"}
    )
    assert full.status_code == 503
    assert full.json()["code"] == "queue_full"
    assert full.headers["X-Queue-Depth"] == "2"
    assert full.headers["X-Queue-Limit"] == "2"
    assert full.headers["Retry-After"] == "10"
    assert fake.llen(main.ANDROID_RESPONSE_QUEUE) == 2

    # Desktop still has room in its own queue while Android is full.
    assert client.post("/api/process_query", json={"query": "desk-2"}).status_code == 200
    assert fake.llen(main.DESKTOP_RESPONSE_QUEUE) == 2

    # Fill the quick queue independently of both generation queues.
    for index in range(4):
        assert client.post(
            "/api/process_query",
            json={"query": "GPU load", "client": "android"},
        ).status_code == 200
    quick_full = client.post(
        "/api/process_query", json={"query": "Service health"}
    )
    assert quick_full.status_code == 503
    assert quick_full.headers["X-Queue-Depth"] == "4"
    assert quick_full.headers["X-Queue-Limit"] == "4"
    assert client.post("/api/process_query", json={"query": "desk-3"}).status_code == 200

    # Rate-limit headers report the target queue's bound.
    fake.delete(main.DESKTOP_RESPONSE_QUEUE)
    fake.delete(f"{main.CLIENT_RATE_KEY_PREFIX}:desktop")
    monkeypatch.setattr(main, "_CLIENT_RATE_LIMIT_PER_MINUTE", 1)
    current = client.post("/api/process_query", json={"query": "one"})
    assert current.status_code == 200
    limited = client.post("/api/process_query", json={"query": "two"})
    assert limited.status_code == 429
    assert limited.json()["code"] == "rate_limited"
    assert limited.headers["X-Queue-Limit"] == "3"

    fake.delete(f"{main.CLIENT_RATE_KEY_PREFIX}:desktop")
    fake.delete(main.DESKTOP_RESPONSE_QUEUE)
    monkeypatch.setattr(main, "_CLIENT_RATE_LIMIT_PER_MINUTE", 100)
    monkeypatch.setattr(main, "_CLIENT_QUEUE_LIMIT", 1)
    assert client.post(
        "/api/process_query", json={"query": "d1", "client": "android"}
    ).status_code == 503  # Android queue still full (not a client cap rejection)
    fake.delete(main.ANDROID_RESPONSE_QUEUE)
    assert client.post(
        "/api/process_query", json={"query": "d2", "client": "android"}
    ).status_code == 200
    capped = client.post(
        "/api/process_query", json={"query": "d3", "client": "android"}
    )
    assert capped.status_code == 503
    assert capped.json()["code"] == "queue_full"
    assert capped.headers["X-Queue-Depth"] == "1"
    assert capped.headers["X-Queue-Limit"] == "1"
    assert client.post("/api/process_query", json={"query": "desk-4"}).status_code == 200


def test_health_pet_status_and_metrics_account_for_all_source_queues(api, monkeypatch):
    client, fake = api
    monkeypatch.setattr(main, "DORF_API_TOKEN", "mobile-token")
    headers = {"X-Dorf-Token": "mobile-token"}

    assert client.get("/api/pet/status", headers=headers).json() == {"status": "ok"}
    body = client.get("/api/health").json()
    assert body["status"] == "ok"
    workers = body["components"]["workers"]["queues"]
    queues = body["components"]["queues"]["items"]
    for queue in main._QUEUE_SOURCES.values():
        assert workers[queue]["ready"] is True
        assert queues[queue] == {"depth": 0, "limit": 8}

    for queue in (
        main.ANDROID_RESPONSE_QUEUE,
        main.DESKTOP_RESPONSE_QUEUE,
        main.PET_CHECK_QUEUE,
        main.RESPONSE_QUEUE,
    ):
        fake.delete(f"worker_ready:{queue}")
        degraded = client.get("/api/health").json()
        assert degraded["status"] == "degraded"
        assert degraded["components"]["workers"]["ok"] is False
        assert degraded["components"]["workers"]["queues"][queue]["ready"] is False
        assert queue in degraded["components"]["workers"]["detail"]
        assert client.get("/api/pet/status", headers=headers).status_code == 503
        fake.set(f"worker_ready:{queue}", "1")

    monkeypatch.setenv("METRICS_ENABLED", "true")
    text = client.get("/metrics").text
    for queue in main._QUEUE_SOURCES.values():
        assert f'dorf_queue_limit{{queue="{queue}"}} 8' in text
        assert f'dorf_worker_ready{{queue="{queue}"}} 1' in text
        assert f'dorf_queue_depth{{queue="{queue}"}} 0' in text


def test_cancel_and_purge_remove_old_and_new_queue_entries(api, monkeypatch):
    client, fake = api
    monkeypatch.setattr(main, "DORF_API_TOKEN", "token")
    auth = {"X-Dorf-Token": "token"}

    android = _submit(client, "android cancel", headers=auth, client="android")
    desktop = _submit(client, "desktop cancel", headers=auth)
    quick = _submit(client, "GPU load", headers=auth)
    assert fake.llen(main.ANDROID_RESPONSE_QUEUE) == 1
    assert fake.llen(main.DESKTOP_RESPONSE_QUEUE) == 1
    assert fake.llen(main.PET_CHECK_QUEUE) == 1

    for uid, queue in (
        (android, main.ANDROID_RESPONSE_QUEUE),
        (desktop, main.DESKTOP_RESPONSE_QUEUE),
        (quick, main.PET_CHECK_QUEUE),
    ):
        response = client.post(f"/api/requests/{uid}/cancel", headers=auth)
        assert response.status_code == 202
        assert response.json()["removed_queues"] == [queue]
        assert fake.llen(queue) == 0

    # Jobs already queued on legacy response_queue from old pet API versions
    # are still found and cancelled with the right result key semantics.
    for uid, source, result_key in (
        ("legacy-phone", "android", "pet_result"),
        ("legacy-pet", "godot", "pet_response"),
    ):
        raw = json.dumps({"unique_id": uid, "message": "old", "source": source})
        fake.lpush(main.RESPONSE_QUEUE, raw)
        fake.set(
            f"request_stage:{uid}",
            json.dumps({
                "request_id": uid,
                "stage": "queued",
                "source": source,
                "queue": main.RESPONSE_QUEUE,
                "queued_at": time.time(),
            }),
            ex=3600,
        )
        if source == "android":
            fake.set(f"pet_stage:{uid}", "queued", ex=3600)
        response = client.post(f"/api/requests/{uid}/cancel", headers=auth)
        assert response.status_code == 202
        assert response.json()["removed_queues"] == [main.RESPONSE_QUEUE]
        if result_key == "pet_result":
            assert json.loads(fake.get(f"{result_key}:{uid}"))["cancelled"] is True
        else:
            assert fake.get(f"{result_key}:{uid}") == ""

    # Purge scans every generation/quick queue and their inflight lists.
    purge_id = "purge-every-source"
    copies = []
    for queue in (
        main.RESPONSE_QUEUE,
        main.ANDROID_RESPONSE_QUEUE,
        main.DESKTOP_RESPONSE_QUEUE,
        main.PET_CHECK_QUEUE,
    ):
        raw = json.dumps({"unique_id": purge_id, "message": "x", "source": "godot"})
        fake.lpush(queue, raw)
        fake.lpush(f"{queue}:inflight", raw)
        copies.append((queue, raw))
    fake.set(
        f"request_stage:{purge_id}",
        json.dumps({
            "request_id": purge_id,
            "stage": "queued",
            "source": "godot",
            "queued_at": time.time(),
        }),
        ex=3600,
    )
    purged = client.delete(f"/api/requests/{purge_id}/purge", headers=auth)
    assert purged.status_code == 200, purged.text
    body = purged.json()
    assert set(body["removed_queues"]) == {
        main.RESPONSE_QUEUE,
        main.ANDROID_RESPONSE_QUEUE,
        main.DESKTOP_RESPONSE_QUEUE,
        main.PET_CHECK_QUEUE,
    }
    assert set(body["removed_inflight"]) == {
        f"{main.RESPONSE_QUEUE}:inflight",
        f"{main.ANDROID_RESPONSE_QUEUE}:inflight",
        f"{main.DESKTOP_RESPONSE_QUEUE}:inflight",
        f"{main.PET_CHECK_QUEUE}:inflight",
    }
    for queue, raw in copies:
        assert raw not in fake.lrange(queue, 0, -1)


def test_request_state_and_sse_scan_new_queues_without_stage_queue(api):
    client, fake = api
    uid = _submit(client, "scan me")
    raw = json.dumps({"unique_id": uid, "message": "scan me", "source": "godot"})
    fake.lpush(main.DESKTOP_RESPONSE_QUEUE, raw)
    fake.set(
        f"request_stage:{uid}",
        json.dumps({
            "request_id": uid,
            "stage": "queued",
            "source": "godot",
            "queued_at": time.time(),
        }),
        ex=3600,
    )
    state = client.get(f"/api/requests/{uid}").json()
    assert state["queue"] == main.DESKTOP_RESPONSE_QUEUE
    assert state["queue_depth"] == 2
    assert state["queue_position"] == 2
    assert state["in_flight"] is False

    # SSE snapshots use the same state reader and include the queue name.
    main._append_request_event_sync(uid, "stage", stage="queued")
    events = main._read_request_events_sync(uid)
    assert events[-1]["stage"] == "queued"
