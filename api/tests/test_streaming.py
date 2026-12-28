import asyncio
import json

import pytest
from fastapi.testclient import TestClient

import main
from main import app
from request_harness import make_fake


def parse_sse(text):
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
                event_id = line.split(":", 1)[1].strip()
            elif line.startswith("event:"):
                event_type = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data = json.loads(line.split(":", 1)[1].strip())
        events.append((event_id, event_type, data))
    return events, comments


@pytest.fixture
def api(monkeypatch):
    fake = make_fake(monkeypatch, legacy_token="stream-token")
    with TestClient(app, headers={"X-Dorf-Token": "stream-token"}) as client:
        yield client, fake


def _submit(http, query="hello", **extra):
    response = http.post("/api/process_query", json={"query": query, **extra})
    assert response.status_code == 200, response.text
    return response.json()["unique_id"]


def _set_stage(fake, uid, **fields):
    stage = {
        "request_id": uid,
        "stage": "queued",
        "source": "godot",
        "client": "godot",
        "queue": main.DESKTOP_RESPONSE_QUEUE,
        "queued_at": 1.0,
        "updated_at": 1.0,
        "cancelled": False,
    }
    stage.update(fields)
    fake.set(f"request_stage:{uid}", json.dumps(stage), ex=3600)
    return stage


def test_streaming_capability_contract_and_routes(api):
    client, _ = api
    caps = client.get("/api/capabilities").json()
    assert caps["streaming"] is True
    assert caps["capabilities"]["streaming"] is True
    assert caps["features"]["streaming"] is True
    assert caps["stream"]["enabled"] is True
    assert caps["stream"]["transport"] == "sse"
    assert caps["stream"]["endpoint"] == "/api/requests/{request_id}/events"
    assert caps["stream"]["content_type"] == "text/event-stream"
    assert caps["stream"]["reconnect"] == {"last_event_id": True, "since_query": True}
    assert caps["limits"]["request_event_max"] == main._REQUEST_EVENT_MAX
    assert caps["limits"]["stream_heartbeat_s"] == main._STREAM_HEARTBEAT_S
    contract = json.loads(
        (main.Path(__file__).resolve().parents[2] / "shared" / "contract.json").read_text()
    )
    assert contract["api"]["capabilities"]["streaming"] is True
    assert contract["api"]["streaming"]["transport"] == "sse"
    spec = client.get("/openapi.json").json()
    assert "/api/requests/{request_id}/events" in spec["paths"]
    assert "text/event-stream" in spec["paths"][
        "/api/requests/{request_id}/events"
    ]["get"]["responses"]["200"]["content"]


def test_sse_requires_auth_and_validates_id_and_cursor(api, monkeypatch):
    client, fake = api
    uid = _submit(client, "auth")
    monkeypatch.setattr(main, "DORF_API_TOKEN", "stream-secret")
    assert client.get(f"/api/requests/{uid}/events").status_code == 401
    assert (
        client.get(
            f"/api/requests/{uid}/events", headers={"X-Dorf-Token": "wrong"}
        ).status_code
        == 401
    )
    headers = {"X-Dorf-Token": "stream-secret"}
    assert client.get("/api/requests/bad.char/events", headers=headers).status_code == 422
    assert client.get("/api/requests/missing/events", headers=headers).status_code == 404
    assert (
        client.get(
            f"/api/requests/{uid}/events",
            headers={**headers, "Last-Event-ID": "nope"},
        ).status_code
        == 422
    )
    # Legacy mode without credentials remains allowed, matching other routes.
    monkeypatch.setattr(main, "DORF_API_TOKEN", None)
    _set_stage(fake, uid, stage="ready", finished_at=3.0)
    ok = client.get(f"/api/v1/requests/{uid}/events")
    assert ok.status_code == 200
    assert ok.headers["content-type"].startswith("text/event-stream")


def test_sse_emits_stage_deltas_final_tts_and_completes(api):
    client, fake = api
    uid = _submit(client, "stream me", client="android")
    fake.delete(main.ANDROID_RESPONSE_QUEUE)
    _set_stage(fake, uid, stage="ready", tts_status="tts_ready", updated_at=5.0, finished_at=5.0)
    fake.set(f"pet_result:{uid}", json.dumps({"response": "hello stream"}), ex=3600)
    main._append_request_event_sync(uid, "stage", stage="generating")
    main._append_request_event_sync(uid, "text_delta", text="hello stream", index=0, final=True)
    main._append_request_event_sync(uid, "text_final", text="hello stream")
    main._append_request_event_sync(uid, "tts_ready", status="tts_ready", url=f"/api/tts/{uid}")

    response = client.get(f"/api/requests/{uid}/events")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-cache"
    events, _ = parse_sse(response.text)
    types = [event_type for _, event_type, _ in events]
    assert types == [
        "stage", "stage", "text_delta", "text_final", "tts_ready", "stage",
    ]
    assert all(event_id for event_id, _, _ in events[:5])
    assert events[2][2]["text"] == "hello stream"
    assert events[3][2]["type"] == "text_final"
    assert events[2][2]["text"] == events[3][2]["text"]
    assert events[4][2]["url"] == f"/api/tts/{uid}"
    assert events[-1][2]["stage"] == "ready"
    assert events[-1][2]["tts_status"] == "tts_ready"


def test_sse_synthesizes_stage_for_legacy_state_and_emits_cancel(api):
    client, fake = api
    uid = _submit(client, "cancel stream", client="android")
    response = client.post(f"/api/requests/{uid}/cancel")
    assert response.status_code == 202
    stream = client.get(f"/api/requests/{uid}/events")
    assert stream.status_code == 200
    events, _ = parse_sse(stream.text)
    types = [event_type for _, event_type, _ in events]
    assert "error" in types
    assert types[-1] == "stage"
    assert any(
        event_type == "error" and data["code"] == "cancelled"
        for _, event_type, data in events
    )
    assert events[-1][2]["stage"] == "cancelled"
    assert events[-1][2]["cancelled"] is True

    # Legacy/unknown state without stored events still gets a snapshotted stage.
    legacy = "legacy-stage"
    _set_stage(fake, legacy, stage="failed", error="empty_response", finished_at=2.0)
    legacy_events, _ = parse_sse(
        client.get(f"/api/requests/{legacy}/events").text
    )
    assert [event_type for _, event_type, _ in legacy_events] == ["stage", "error"]
    assert legacy_events[0][2]["stage"] == "failed"
    assert legacy_events[1][2]["code"] == "empty_response"


def test_sse_heartbeat_and_bounded_timeout(api, monkeypatch):
    client, fake = api
    uid = _submit(client, "wait")
    fake.delete(main.DESKTOP_RESPONSE_QUEUE)
    monkeypatch.setattr(main, "_STREAM_MAX_WAIT_S", 0.09)
    monkeypatch.setattr(main, "_STREAM_HEARTBEAT_S", 0.01)
    monkeypatch.setattr(main, "_STREAM_POLL_S", 0.01)
    response = client.get(f"/api/requests/{uid}/events")
    assert response.status_code == 200
    events, comments = parse_sse(response.text)
    assert comments and any("heartbeat" in comment for comment in comments)
    assert events[-1][2]["code"] == "stream_timeout"
    assert events[-1][2]["type"] == "error"


def test_sse_reconnect_cursors_last_event_id_and_since(api):
    client, fake = api
    uid = _submit(client, "reconnect")
    fake.delete(main.DESKTOP_RESPONSE_QUEUE)
    _set_stage(fake, uid, stage="ready", finished_at=9.0)
    # Submission wrote stage id 1; add more events with terminal stage.
    for event_type, fields in (
        ("stage", {"stage": "generating"}),
        ("text_final", {"text": "answer"}),
        ("stage", {"stage": "ready", "finished_at": 9.0}),
    ):
        main._append_request_event_sync(uid, event_type, **fields)
    all_ids = [event["id"] for event in main._read_request_events_sync(uid)]
    assert all_ids == [1, 2, 3, 4]

    by_header = client.get(
        f"/api/requests/{uid}/events", headers={"Last-Event-ID": str(all_ids[0])}
    )
    events, _ = parse_sse(by_header.text)
    assert [int(event_id) for event_id, _, _ in events] == [2, 3, 4]

    by_query = client.get(f"/api/requests/{uid}/events?since={all_ids[2]}")
    events, _ = parse_sse(by_query.text)
    assert [int(event_id) for event_id, _, _ in events] == [4]
    assert events[-1][2]["stage"] == "ready"

    # We do not replay already seen events on reconnect.
    terminal = client.get(
        f"/api/requests/{uid}/events", headers={"Last-Event-ID": str(all_ids[-1])}
    )
    assert parse_sse(terminal.text)[0] == []


def test_sse_event_log_is_bounded_and_has_ttl(api, monkeypatch):
    client, fake = api
    uid = "bounded-events"
    _set_stage(fake, uid)
    monkeypatch.setattr(main, "_REQUEST_EVENT_MAX", 3)
    monkeypatch.setattr(main, "_REQUEST_EVENT_TTL_S", 45)
    for index in range(5):
        main._append_request_event_sync(uid, "stage", stage="queued", step=index)
    events = main._read_request_events_sync(uid)
    assert len(events) == 3
    assert [event["id"] for event in events] == [3, 4, 5]
    assert events[-1]["step"] == 4
    assert 0 < fake.ttl(f"request_event:{uid}") <= 45
    assert 0 < fake.ttl(f"request_event_seq:{uid}") <= 45


def test_sse_disconnect_stops_stream(api):
    client, fake = api
    uid = _submit(client, "disconnect")
    fake.delete(main.DESKTOP_RESPONSE_QUEUE)

    class RequestStub:
        def __init__(self, connected):
            self.connected = connected

        async def is_disconnected(self):
            return not self.connected

    async def scenario():
        disconnected = RequestStub(False)
        chunks = [
            chunk
            async for chunk in main._sse_event_stream(uid, disconnected, 0)
        ]
        assert chunks == []
        connected = RequestStub(True)
        stream = main._sse_event_stream(uid, connected, 0)
        first = await stream.__anext__()
        assert "event: stage" in first
        await stream.aclose()

    asyncio.run(scenario())
