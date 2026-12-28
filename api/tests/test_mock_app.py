import io
import json
import socket
import wave

import pytest
from fastapi.testclient import TestClient

import mock_app


@pytest.fixture
def client(monkeypatch):
    mock_app.reset_state()
    monkeypatch.setattr(mock_app, "STAGE_SECONDS", 0.2)
    monkeypatch.setattr(mock_app, "TTS_DELAY_SECONDS", 0.15)
    monkeypatch.setattr(mock_app, "FETCH_MAX_WAIT_S", 0.2)
    with TestClient(mock_app.app) as test_client:
        yield test_client
    mock_app.reset_state()


def _submit(http, query="hello", **extra):
    response = http.post("/api/process_query", json={"query": query, **extra})
    assert response.status_code == 200, response.text
    return response.json()["unique_id"]


def _age_request(uid, seconds):
    mock_app._REQUESTS[uid].created_at -= seconds
    mock_app._REQUESTS[uid].queued_at -= seconds


def _parse_sse(text):
    events = []
    comments = []
    for block in text.replace("\r\n", "\n").strip().split("\n\n"):
        block = block.strip()
        if not block:
            continue
        if block.startswith(":"):
            comments.append(block)
            continue
        event_id = None
        event_type = "message"
        data = {}
        for line in block.splitlines():
            if line.startswith("id:"):
                event_id = int(line.split(":", 1)[1].strip())
            elif line.startswith("event:"):
                event_type = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data = json.loads(line.split(":", 1)[1].strip())
        events.append((event_id, event_type, data))
    return events, comments


def test_health_status_avatar_version_and_capabilities(client):
    health = client.get("/api/health")
    assert health.status_code == 200
    body = health.json()
    assert body["status"] == "ok"
    assert body["redis"] is True
    assert body["version"] == mock_app._api_version()
    assert body["timestamp"].endswith("Z")
    assert body["uptime_seconds"] >= 0
    assert set(body["components"]) == {
        "redis", "workers", "queues", "dead_letters", "tts",
        "whisper_http", "discord", "model",
    }
    assert body["components"]["workers"]["ok"] is True
    assert body["components"]["queues"]["items"]["response_queue"]["depth"] == 0
    assert client.get("/api/status").json()["status"] == "ok"
    assert client.get("/api/pet/status").json() == {"status": "ok"}
    assert client.get("/api/avatar_state").json() == {"state": "idle"}

    version = client.get("/api/version")
    assert version.status_code == 200
    assert version.json()["api_version"] == mock_app._api_version()
    assert version.json()["git_sha"] == "mock"
    assert client.get("/api/v1/version").json()["api_version"] == mock_app._api_version()

    caps = client.get("/api/capabilities")
    assert caps.status_code == 200
    data = caps.json()
    assert data["streaming"] is True
    assert data["stream"]["endpoint"] == "/api/requests/{request_id}/events"
    assert data["capabilities"]["request_cancel"] is True
    assert data["capabilities"]["desktop_quick_checks"] is True
    assert data["links"] is True
    assert data["tts_on_demand"] is True
    assert data["languages"]["default"] == "auto"
    assert any(check["id"] == "gpu load" for check in data["pet_checks"])
    assert data["limits"]["max_prompt_chars"] == mock_app.MAX_PROMPT_CHARS
    assert client.get("/api/v1/capabilities").json()["streaming"] is True
    assert client.get("/api/tts/voices").status_code == 200


def test_request_id_and_uniform_errors(client):
    response = client.get("/api/avatar_state", headers={"X-Request-ID": "trace-123"})
    assert response.headers["X-Request-ID"] == "trace-123"
    assert client.get("/api/avatar_state").headers["X-Request-ID"]
    missing = client.get("/api/requests/missing")
    assert missing.status_code == 404
    assert missing.json()["detail"] == "Request expired or unknown"
    assert missing.json()["code"] == "not_found"
    assert missing.json()["request_id"] == missing.headers["X-Request-ID"]
    invalid = client.post("/api/process_query", json={"query": " "})
    assert invalid.status_code == 422
    assert invalid.json()["code"] == "unprocessable_entity"


def test_process_query_validation_and_idempotency(client):
    assert client.post("/api/process_query", json={}).status_code == 422
    assert client.post("/api/process_query", json={"query": ""}).status_code == 422
    assert client.post(
        "/api/process_query", json={"query": "x" * (mock_app.MAX_PROMPT_CHARS + 1)}
    ).status_code == 422
    assert client.post(
        "/api/process_query",
        content=b"x" * (mock_app.MAX_BODY_BYTES + 1),
        headers={"content-type": "application/json"},
    ).status_code == 413
    assert client.post("/api/process_query", json="not-an-object").status_code == 422
    assert client.post(
        "/api/process_query", json={"query": "hi", "language": "xx-invalid"}
    ).status_code == 422
    assert client.post(
        "/api/process_query", json={"query": "hi", "context": {"question": "q"}}
    ).status_code == 422
    assert client.post(
        "/api/process_query", json={"query": "hi", "session_id": "bad space"}
    ).status_code == 422
    assert client.post(
        "/api/process_query", json={"query": "hi", "speech": "no"}
    ).status_code == 422
    assert client.post(
        "/api/process_query",
        json={"query": "hi"},
        headers={"Idempotency-Key": "bad key"},
    ).status_code == 422

    headers = {"Idempotency-Key": "retry-1"}
    first = client.post("/api/process_query", json={"query": "hello"}, headers=headers)
    second = client.post("/api/process_query", json={"query": "hello"}, headers=headers)
    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json()["unique_id"] == second.json()["unique_id"]
    conflict = client.post(
        "/api/process_query", json={"query": "different"}, headers=headers
    )
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "conflict"


def test_stage_progression_queue_position_and_fetch(client, monkeypatch):
    monkeypatch.setattr(mock_app, "STAGE_SECONDS", 60)
    first = _submit(client, "first")
    second = _submit(client, "second")
    state = client.get(f"/api/requests/{first}").json()
    assert state["stage"] == "queued"
    assert state["queue_position"] == 1
    assert state["queue_depth"] == 2
    assert state["result_ready"] is False
    assert state["result_status"] == "pending"
    second_state = client.get(f"/api/requests/{second}").json()
    assert second_state["queue_position"] == 2
    # Advance the first request through the deterministic stages.
    _age_request(first, 61)
    state = client.get(f"/api/requests/{first}").json()
    assert state["stage"] == "working"
    assert state["in_flight"] is True
    assert state["started_at"] is not None
    _age_request(first, 60)
    assert client.get(f"/api/requests/{first}").json()["stage"] == "generating"
    _age_request(first, 60)
    state = client.get(f"/api/requests/{first}").json()
    assert state["stage"] == "ready"
    assert state["result_ready"] is True
    assert state["result_available"] is True
    assert state["finished_at"] is not None
    assert state["elapsed_seconds"] >= 180
    assert client.get(f"/api/pet/requests/{first}").json() == {"stage": "ready"}

    fetched = client.post("/api/fetch_response", json={"unique_id": first})
    assert fetched.status_code == 200
    assert fetched.json() == {"response": "Mock reply: first"}
    # Mobile fetch includes mobile metadata.
    mobile = _submit(client, "phone", client="android")
    monkeypatch.setattr(mock_app, "STAGE_SECONDS", 0)
    fetched = client.post("/api/fetch_response", json={"unique_id": mobile})
    assert fetched.status_code == 200
    assert fetched.json() == {"response": "Mock reply: phone", "speech_on_demand": True}


def test_fetch_response_timeout_and_validation(client, monkeypatch):
    monkeypatch.setattr(mock_app, "FETCH_MAX_WAIT_S", 0)
    assert client.post(
        "/api/fetch_response", json={"unique_id": "missing"}
    ).status_code == 504
    assert client.post(
        "/api/fetch_response", json={"unique_id": 42}
    ).status_code == 422
    assert client.post("/api/fetch_response", json={}).status_code == 422


def test_quick_checks_cards_and_links(client, monkeypatch):
    monkeypatch.setattr(mock_app, "STAGE_SECONDS", 60)
    uid = _submit(client, "GPU load", client="android")
    state = client.get(f"/api/requests/{uid}").json()
    assert state["stage"] == "queued"
    assert state["queue"] == "pet_check_queue"
    _age_request(uid, 61)
    state = client.get(f"/api/requests/{uid}").json()
    assert state["stage"] == "checking_gpu"
    assert state["started_at"] is not None
    _age_request(uid, 60)
    result = client.post("/api/fetch_response", json={"unique_id": uid}).json()
    assert result["response"] == "Reading from one GPU."
    assert result["speech_on_demand"] is True
    assert result["card"]["kind"] == "gpu"
    assert result["card"]["checked_at"] > 0
    assert result["card"]["rows"][0]["label"] == "mock-host"
    assert client.get(f"/api/pet/requests/{uid}").json() == {"stage": "ready"}

    monkeypatch.setattr(mock_app, "STAGE_SECONDS", 0)
    mobile_link = _submit(client, "search links", client="android")
    fetched = client.post("/api/fetch_response", json={"unique_id": mobile_link}).json()
    assert fetched["links"] == ["https://example.invalid/dorf/mock"]
    assert "https://example.invalid/dorf/mock" in fetched["response"]

    desktop_link = _submit(client, "find https://docs.example/path", speech=True)
    fetched = client.post("/api/fetch_response", json={"unique_id": desktop_link}).json()
    assert fetched == {"response": "Mock reply: find https://docs.example/path"}


def test_follow_up_context_and_language_metadata(client, monkeypatch):
    monkeypatch.setattr(mock_app, "STAGE_SECONDS", 0)
    upsert = _submit(
        client,
        "What changed?",
        client="android",
        language="mr",
        context={"question": "GPU load", "answer": "56 C"},
    )
    state = client.get(f"/api/requests/{upsert}").json()
    assert state["effective_language"] == "mr"
    assert state["language"]["target_language"] == "mr"
    result = client.post("/api/fetch_response", json={"unique_id": upsert}).json()
    assert "(Follow-up to: GPU load)" in result["response"]


def test_cancel_repeat_ready_and_delete_purge(client, monkeypatch):
    monkeypatch.setattr(mock_app, "STAGE_SECONDS", 60)
    uid = _submit(client, "cancel me", client="android")
    cancelled = client.post(f"/api/requests/{uid}/cancel")
    assert cancelled.status_code == 202
    body = cancelled.json()
    assert body["status"] == "accepted"
    assert body["stage"] == "cancelled"
    assert body["removed"] is True
    assert body["removed_queues"] == ["response_queue"]
    again = client.post(f"/api/requests/{uid}/cancel")
    assert again.status_code == 202
    assert again.json()["status"] == "already_cancelled"
    assert again.json()["already_cancelled"] is True
    state = client.get(f"/api/requests/{uid}").json()
    assert state["stage"] == "cancelled"
    assert state["cancelled"] is True
    assert state["result_status"] == "cancelled"
    assert client.get(f"/api/pet/requests/{uid}").json() == {"stage": "cancelled"}
    fetched = client.post("/api/fetch_response", json={"unique_id": uid}).json()
    assert fetched == {"response": "", "cancelled": True, "speech_on_demand": True}
    assert client.post(f"/api/pet/requests/{uid}/cancel").json()["status"] == "already_cancelled"
    assert client.post("/api/requests/missing/cancel").status_code == 404
    assert client.post("/api/requests/bad.char/cancel").status_code == 422

    desktop = _submit(client, "cancel desktop")
    assert client.delete(f"/api/requests/{desktop}").status_code == 202
    assert client.post("/api/fetch_response", json={"unique_id": desktop}).json() == {
        "response": ""
    }

    monkeypatch.setattr(mock_app, "STAGE_SECONDS", 0)
    ready = _submit(client, "finished", client="android")
    assert client.get(f"/api/requests/{ready}").json()["stage"] == "ready"
    assert client.post(f"/api/requests/{ready}/cancel").status_code == 409
    deleted = client.delete(f"/api/requests/{ready}")
    assert deleted.status_code == 200
    assert deleted.json()["status"] == "purged"
    assert client.get(f"/api/requests/{ready}").status_code == 404
    assert client.delete(f"/api/requests/{ready}/purge").status_code == 404
    assert client.post(f"/api/requests/{ready}/purge").status_code == 404


def test_request_history_metadata_limits_and_purge(client, monkeypatch):
    monkeypatch.setattr(mock_app, "STAGE_SECONDS", 0)
    for index in range(3):
        _submit(client, f"secret prompt {index}", client="android")
    history = client.get("/api/requests?limit=2")
    assert history.status_code == 200
    body = history.json()
    assert body["count"] == 2
    assert body["limit"] == 2
    assert body["max_limit"] == mock_app.HISTORY_LIST_LIMIT_MAX
    assert body["newest_first"] is True
    assert body["requests"][0]["stage"] == "ready"
    for entry in body["requests"]:
        assert "query" not in entry
        assert "answer" not in entry
        assert "context" not in entry
    assert client.get("/api/requests?limit=0").status_code == 422
    assert client.get(
        f"/api/requests?limit={mock_app.HISTORY_LIST_LIMIT_MAX + 1}"
    ).status_code == 422
    oldest = body["requests"][-1]["request_id"]
    assert client.delete(f"/api/requests/{oldest}/purge").status_code == 200
    ids = [entry["request_id"] for entry in client.get("/api/requests").json()["requests"]]
    assert oldest not in ids


def test_speech_tts_wav_generation_and_deferred_desktop(client, monkeypatch):
    monkeypatch.setattr(mock_app, "STAGE_SECONDS", 0)
    monkeypatch.setattr(mock_app, "TTS_DELAY_SECONDS", 10)
    uid = _submit(client, "speak this", client="android")
    # Mobile replies defer speech until requested.
    state = client.get(f"/api/requests/{uid}").json()
    assert state["tts_status"] is None
    pending = client.get(f"/api/tts/{uid}")
    assert pending.status_code == 404
    assert pending.headers["X-Dorf-TTS-State"] == "pending"
    speech = client.post(f"/api/pet/requests/{uid}/speech")
    assert speech.status_code == 202
    assert speech.json() == {"status": "accepted"}
    state = client.get(f"/api/requests/{uid}").json()
    assert state["tts_status"] == "tts_queued"
    still_pending = client.get(f"/api/tts/{uid}")
    assert still_pending.status_code == 404
    assert still_pending.headers["X-Dorf-TTS-State"] == "pending"
    mock_app._REQUESTS[uid].tts_started_at -= 11
    ready = client.get(f"/api/tts/{uid}")
    assert ready.status_code == 200
    assert ready.headers["content-type"].startswith("audio/wav")
    with wave.open(io.BytesIO(ready.content)) as wav:
        assert wav.getnchannels() == 1
        assert wav.getsampwidth() == 2
        assert wav.getnframes() > 0
    assert client.post(f"/api/pet/requests/{uid}/speech").status_code == 202
    assert client.post("/api/pet/requests/missing/speech").status_code == 404

    quiet = _submit(client, "no auto speech", speech=False)
    state = client.get(f"/api/requests/{quiet}").json()
    assert state["stage"] == "ready"
    assert state["tts_status"] is None
    assert client.get(f"/api/tts/{quiet}").status_code == 404
    assert client.post(f"/api/pet/requests/{quiet}/speech").status_code == 202
    mock_app._REQUESTS[quiet].tts_started_at -= 11
    assert client.get(f"/api/tts/{quiet}").status_code == 200

    monkeypatch.setattr(mock_app, "STAGE_SECONDS", 60)
    cancelled = _submit(client, "cancel speech", client="android")
    assert client.post(f"/api/requests/{cancelled}/cancel").status_code == 202
    # A cancelled mobile reply has an empty saved response.
    assert client.post(f"/api/pet/requests/{cancelled}/speech").status_code == 404


def test_stream_events_and_reconnect(client, monkeypatch):
    monkeypatch.setattr(mock_app, "STAGE_SECONDS", 0)
    uid = _submit(client, "stream me", client="android")
    response = client.get(f"/api/requests/{uid}/events")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    events, _ = _parse_sse(response.text)
    types = [event_type for _, event_type, _ in events]
    assert types[0] == "stage"
    assert types[-1] == "stage"
    assert "text_delta" in types
    assert "text_final" in types
    assert events[-1][2]["stage"] == "ready"
    assert all(event_id > 0 for event_id, _, _ in events)
    last_id = events[-1][0]
    reconnect = client.get(f"/api/requests/{uid}/events?since={last_id}")
    assert reconnect.status_code == 200
    assert _parse_sse(reconnect.text)[0] == []
    assert client.get(f"/api/v1/requests/{uid}/events?since={last_id}").status_code == 200
    assert client.get(
        f"/api/requests/{uid}/events", headers={"Last-Event-ID": "not-a-number"}
    ).status_code == 422
    assert client.get("/api/requests/missing/events").status_code == 404

    streaming_desktop = _submit(client, "desktop stream")
    stream = client.get(f"/api/requests/{streaming_desktop}/events")
    events, _ = _parse_sse(stream.text)
    assert any(event_type == "tts_ready" for _, event_type, _ in events)
    assert any(
        event_type == "stage" and event.get("stage") == "ready"
        for _, event_type, event in events
    )

    monkeypatch.setattr(mock_app, "STAGE_SECONDS", 60)
    pending = _submit(client, "stream pending", client="android")
    assert client.post(f"/api/requests/{pending}/cancel").status_code == 202
    cancelled_stream = client.get(f"/api/requests/{pending}/events")
    events, _ = _parse_sse(cancelled_stream.text)
    assert any(
        event_type == "error" and event["code"] == "cancelled"
        for _, event_type, event in events
    )


def test_mock_api_uses_no_external_services(client, monkeypatch):
    def fail_socket(*args, **kwargs):
        raise AssertionError("mock API attempted a network connection")

    monkeypatch.setattr(socket, "create_connection", fail_socket)
    monkeypatch.setattr(mock_app, "STAGE_SECONDS", 0)
    monkeypatch.setattr(mock_app, "TTS_DELAY_SECONDS", 0)
    assert "redis" not in mock_app.__dict__
    assert "subprocess" not in mock_app.__dict__
    assert client.get("/api/health").status_code == 200
    uid = _submit(client, "offline")
    assert client.post("/api/fetch_response", json={"unique_id": uid}).status_code == 200
    assert client.get(f"/api/tts/{uid}").status_code == 200
    assert client.get(f"/api/requests/{uid}/events").status_code == 200
