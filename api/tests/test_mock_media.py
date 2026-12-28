import struct
import time
import zlib

import pytest
from fastapi.testclient import TestClient

import mock_app


@pytest.fixture
def client(monkeypatch):
    mock_app.reset_state()
    monkeypatch.setattr(mock_app, "STAGE_SECONDS", 0)
    monkeypatch.setattr(mock_app, "TTS_DELAY_SECONDS", 0)
    with TestClient(mock_app.app) as test_client:
        yield test_client
    mock_app.reset_state()


def _png(width=16, height=10):
    def chunk(kind, payload):
        body = kind + payload
        return (
            struct.pack(">I", len(payload))
            + body
            + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)
        )

    raw = b"".join(b"\x00" + bytes((24, 64, 120)) * width for _ in range(height))
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def test_mock_media_capabilities_upload_serve_delete_and_process_query(client):
    caps = client.get("/api/capabilities").json()
    assert caps["attachments"] is True
    assert caps["media_input"] is True
    assert caps["media_output"] is True
    assert caps["media"]["max_bytes"] == mock_app.MEDIA_MAX_BYTES
    assert caps["limits"]["media_max_request_attachments"] == 4
    assert client.get("/api/version").json()["media"]["vision"] is False

    upload = client.post(
        "/api/attachments",
        content=_png(),
        headers={"Content-Type": "image/png", "X-File-Name": "../photo.png"},
    )
    assert upload.status_code == 201, upload.text
    body = upload.json()
    media_id = body["attachment_id"]
    assert body["media_id"] == media_id
    assert body["url"] == f"/api/media/{media_id}"
    assert body["mime"] == "image/png"
    assert (body["width"], body["height"]) == (16, 10)
    assert mock_app._ATTACHMENTS[media_id]["name"] == "photo.png"

    served = client.get(f"/api/media/{media_id}")
    assert served.status_code == 200
    assert served.content == _png()
    assert served.headers["content-type"] == "image/png"
    assert served.headers["cache-control"].startswith("private")
    assert client.get("/api/media/missing").status_code == 404

    query = client.post(
        "/api/process_query",
        json={
            "query": "describe this",
            "client": "android",
            "attachments": [media_id],
        },
        headers={"Idempotency-Key": "mock-image-key"},
    )
    assert query.status_code == 200, query.text
    uid = query.json()["unique_id"]
    replay = client.post(
        "/api/process_query",
        json={
            "query": "describe this",
            "client": "android",
            "attachments": [media_id],
        },
        headers={"Idempotency-Key": "mock-image-key"},
    )
    assert replay.json()["unique_id"] == uid
    conflict = client.post(
        "/api/process_query",
        json={"query": "different", "client": "android", "attachments": [media_id]},
        headers={"Idempotency-Key": "mock-image-key"},
    )
    assert conflict.status_code == 409
    fetched = client.post("/api/fetch_response", json={"unique_id": uid}).json()
    assert "Attachments: photo.png" in fetched["response"]
    assert fetched["speech_on_demand"] is True

    # Ownership is by caller label; another caller cannot use or delete it.
    denied = client.post(
        "/api/process_query",
        json={"query": "hi", "attachments": [media_id]},
        headers={"X-Dorf-Token": "other"},
    )
    assert denied.status_code == 422
    assert denied.json()["code"] == "invalid_attachment"
    assert client.delete(
        f"/api/attachments/{media_id}", headers={"X-Dorf-Token": "other"}
    ).status_code == 404

    deleted = client.delete(f"/api/attachments/{media_id}")
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] is True
    assert client.get(f"/api/media/{media_id}").status_code == 404
    assert client.delete(f"/api/attachments/{media_id}").status_code == 404


def test_mock_media_validation_expiry_and_generated_reply(client, monkeypatch):
    assert client.post(
        "/api/attachments",
        content=_png(),
        headers={"Content-Type": "application/pdf"},
    ).status_code == 415
    empty = client.post(
        "/api/attachments", content=b"", headers={"Content-Type": "image/png"}
    )
    assert empty.status_code == 422
    assert empty.json()["code"] == "invalid_media"
    mismatch = client.post(
        "/api/attachments",
        content=_png(),
        headers={"Content-Type": "image/gif"},
    )
    assert mismatch.status_code == 422
    assert mismatch.json()["code"] == "invalid_media"

    monkeypatch.setattr(mock_app, "MEDIA_MAX_BYTES", len(_png()) - 1)
    too_big = client.post(
        "/api/attachments", content=_png(), headers={"Content-Type": "image/png"}
    )
    assert too_big.status_code == 413
    assert too_big.json()["code"] == "media_too_large"
    monkeypatch.setattr(mock_app, "MEDIA_MAX_BYTES", 5 * 1024 * 1024)

    upload = client.post(
        "/api/attachments", content=_png(), headers={"Content-Type": "image/png"}
    ).json()
    attachment_id = upload["attachment_id"]
    mock_app._ATTACHMENTS[attachment_id]["expires_at"] = int(time.time()) - 1
    expired = client.post(
        "/api/process_query",
        json={"query": "hi", "attachments": [attachment_id]},
    )
    assert expired.status_code == 422
    assert expired.json()["code"] == "invalid_attachment"

    assert client.post(
        "/api/process_query",
        json={"query": "hi", "attachments": ["a", "b", "c", "d", "e"]},
    ).status_code == 422

    generated = client.post(
        "/api/process_query",
        json={"query": "draw a dragon", "client": "android"},
    ).json()["unique_id"]
    result = client.post("/api/fetch_response", json={"unique_id": generated}).json()
    assert result["media"][0]["url"].startswith("/api/media/")
    media_id = result["media"][0]["id"]
    served = client.get(f"/api/media/{media_id}")
    assert served.status_code == 200
    assert served.headers["content-type"] == "image/png"
    assert client.delete(f"/api/requests/{generated}/purge").status_code == 200
    assert client.get(f"/api/media/{media_id}").status_code == 404
