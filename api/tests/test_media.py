import json
import struct
import time
import zlib
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from redis.exceptions import ConnectionError

import main
import media as media_utils
from main import app
from request_harness import make_fake


@pytest.fixture
def api(monkeypatch):
    fake = make_fake(
        monkeypatch,
        tokens={"phone": "phone-token"},
        legacy_token="desktop-token",
    )
    with TestClient(app) as client:
        yield client, fake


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


def _jpeg_header(width=16, height=10):
    return (
        b"\xff\xd8"
        + b"\xff\xc0"
        + struct.pack(">H", 11)
        + b"\x08"
        + struct.pack(">HH", height, width)
        + b"\x01\x01\x11\x00"
        + b"\xff\xd9"
    )


def _gif(width=16, height=10):
    return b"GIF89a" + struct.pack("<HH", width, height) + b"\x00\x00\x00;"


def _webp(width=16, height=10):
    payload = b"\x00\x00\x00\x00" + (width - 1).to_bytes(3, "little") + (
        height - 1
    ).to_bytes(3, "little")
    chunk = b"VP8X" + struct.pack("<I", len(payload)) + payload
    return b"RIFF" + struct.pack("<I", 4 + len(chunk)) + b"WEBP" + chunk


def _auth(token="desktop-token"):
    return {"X-Dorf-Token": token}


def _upload(client, data=None, *, token="desktop-token", content_type="image/png", name="photo.png"):
    headers = {**_auth(token), "Content-Type": content_type}
    if name is not None:
        headers["X-File-Name"] = name
    return client.post("/api/attachments", content=data if data is not None else _png(), headers=headers)


def test_attachment_upload_serves_media_and_keeps_metadata_private(api):
    client, fake = api
    response = _upload(client, name="../../private/photo.png")
    assert response.status_code == 201, response.text
    body = response.json()
    assert set(body) == {
        "attachment_id", "media_id", "kind", "mime", "bytes",
        "width", "height", "expires_at", "url",
    }
    media_id = body["attachment_id"]
    assert body["media_id"] == media_id
    assert body["kind"] == "image"
    assert body["mime"] == "image/png"
    assert body["bytes"] == len(_png())
    assert (body["width"], body["height"]) == (16, 10)
    assert body["url"] == f"/api/media/{media_id}"
    assert body["expires_at"] > int(time.time())

    raw_meta = fake.get(f"api_attachment:{media_id}")
    assert raw_meta is not None
    assert 0 < fake.ttl(f"api_attachment:{media_id}") <= main._MEDIA_ATTACHMENT_TTL_S
    meta = json.loads(raw_meta)
    assert meta["name"] == "photo.png"
    assert "private" not in raw_meta
    assert str(main._media_directory()) not in raw_meta
    assert "data" not in meta
    stored = Path(main._media_directory()) / f"{media_id}.png"
    assert stored.is_file()
    assert stored.read_bytes() == _png()

    served = client.get(body["url"], headers=_auth())
    assert served.status_code == 200
    assert served.content == _png()
    assert served.headers["content-type"] == "image/png"
    assert served.headers["cache-control"].startswith("private")
    assert served.headers["x-content-type-options"] == "nosniff"
    disposition = served.headers["content-disposition"]
    assert disposition == f'inline; filename="{media_id}.png"'
    assert "photo" not in disposition
    assert str(main._media_directory()) not in json.dumps(dict(served.headers))

    # Authentication is required when tokens are configured.
    assert client.get(body["url"]).status_code == 401
    assert client.post(
        "/api/attachments", content=_png(), headers={"Content-Type": "image/png"}
    ).status_code == 401


@pytest.mark.parametrize(
    "mime,ext,data",
    [
        ("image/png", "png", _png()),
        ("image/jpeg", "jpg", _jpeg_header()),
        ("image/gif", "gif", _gif()),
        ("image/webp", "webp", _webp()),
    ],
)
def test_media_parser_accepts_common_image_formats(mime, ext, data):
    parsed_mime, parsed_ext, width, height = media_utils.parse_image(
        data, mime, max_bytes=main._MEDIA_MAX_BYTES, max_dimension=main._MEDIA_MAX_DIMENSION
    )
    assert (parsed_mime, parsed_ext, width, height) == (mime, ext, 16, 10)


@pytest.mark.parametrize(
    "mime,data",
    [
        ("image/png", _jpeg_header()),
        ("image/jpeg", _png()),
        ("image/gif", b"GIF89a" + b"\x00" * 12),
        ("image/webp", b"RIFF\x10\x00\x00\x00WEBPVP8X" + b"\x00" * 10),
        ("image/png", b"\x89PNG\r\n\x1a\n"),
    ],
)
def test_media_parser_rejects_tainted_or_truncated_images(mime, data):
    with pytest.raises(media_utils.MediaValidationError) as exc:
        media_utils.parse_image(
            data, mime, max_bytes=main._MEDIA_MAX_BYTES, max_dimension=main._MEDIA_MAX_DIMENSION
        )
    assert exc.value.code == "invalid_media"
    assert exc.value.status_code == 422


def test_attachment_upload_validation_size_type_flags_and_limits(api, monkeypatch):
    client, fake = api
    unsupported = _upload(client, content_type="application/pdf", name="doc.pdf")
    assert unsupported.status_code == 415
    assert unsupported.json()["code"] == "unsupported_media_type"

    empty = _upload(client, data=b"")
    assert empty.status_code == 422
    assert empty.json()["code"] == "invalid_media"

    mismatch = _upload(client, data=_jpeg_header(), content_type="image/png")
    assert mismatch.status_code == 422
    assert mismatch.json()["code"] == "invalid_media"

    monkeypatch.setattr(main, "_MEDIA_MAX_BYTES", len(_png()) - 1)
    too_big = _upload(client)
    assert too_big.status_code == 413
    assert too_big.json()["code"] == "media_too_large"
    assert list(Path(main._media_directory()).glob("*")) == [] if Path(main._media_directory()).exists() else True

    monkeypatch.setattr(main, "_MEDIA_MAX_BYTES", len(_png()) + 100)
    monkeypatch.setattr(main, "_MEDIA_MAX_DIMENSION", 8)
    too_wide = _upload(client)
    assert too_wide.status_code == 422
    assert too_wide.json()["code"] == "invalid_media"

    monkeypatch.setattr(main, "_MEDIA_MAX_DIMENSION", 8192)
    monkeypatch.setattr(main, "_MEDIA_ATTACHMENT_MAX_PER_CALLER", 1)
    assert _upload(client).status_code == 201
    limited = _upload(client)
    assert limited.status_code == 429
    assert limited.json()["code"] == "attachment_limit"
    assert "Retry-After" in limited.headers
    # Another caller label has its own attachment count.
    assert _upload(client, token="phone-token").status_code == 201
    assert all(
        "api_attachment:" in key for key in fake.scan_iter(match="api_attachment:*")
    )


def test_attachment_storage_rejects_symlinked_media_directory(api, tmp_path):
    client, _fake = api
    directory = Path(main._media_directory())
    if directory.exists():
        directory.rmdir()
    target = tmp_path / "outside"
    target.mkdir()
    directory.parent.mkdir(parents=True, exist_ok=True)
    directory.symlink_to(target, target_is_directory=True)
    response = _upload(client)
    assert response.status_code == 503
    assert response.json()["code"] == "media_unavailable"
    assert list(target.iterdir()) == []


def test_attachment_upload_redis_failure_removes_file(api, monkeypatch):
    client, fake = api
    original_set = fake.set

    def fail_attachment_set(key, *args, **kwargs):
        if str(key).startswith("api_attachment:"):
            raise ConnectionError("down")
        return original_set(key, *args, **kwargs)

    monkeypatch.setattr(fake, "set", fail_attachment_set)
    response = _upload(client)
    assert response.status_code == 503
    assert response.json()["code"] == "media_unavailable"
    directory = Path(main._media_directory())
    assert not directory.exists() or list(directory.glob("*.png")) == []


def test_process_query_attachment_validation_task_payload_and_idempotency(api):
    client, fake = api
    first = _upload(client, name="cat.png").json()["attachment_id"]
    second = _upload(client, token="phone-token", name="dog.png").json()["attachment_id"]
    other_desktop = _upload(client, name="bird.png").json()["attachment_id"]

    headers = {**_auth(), "Idempotency-Key": "with-image"}
    response = client.post(
        "/api/process_query",
        json={"query": "describe this", "client": "android", "attachments": [first]},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    uid = response.json()["unique_id"]
    queued = json.loads(fake.rpop(main.ANDROID_RESPONSE_QUEUE))
    assert queued["unique_id"] == uid
    assert queued["attachments"] == [
        {
            "attachment_id": first,
            "media_id": first,
            "kind": "image",
            "mime": "image/png",
            "bytes": len(_png()),
            "width": 16,
            "height": 10,
            "name": "cat.png",
            "expires_at": queued["attachments"][0]["expires_at"],
        }
    ]
    raw_task = json.dumps(queued)
    assert str(main._media_directory()) not in raw_task
    assert "data" not in queued["attachments"][0]
    assert "path" not in queued["attachments"][0]

    replay = client.post(
        "/api/process_query",
        json={"query": "describe this", "client": "android", "attachments": [first]},
        headers=headers,
    )
    assert replay.status_code == 200
    assert replay.json()["unique_id"] == uid
    assert fake.llen(main.ANDROID_RESPONSE_QUEUE) == 0

    conflict = client.post(
        "/api/process_query",
        json={"query": "describe this", "client": "android", "attachments": [other_desktop]},
        headers=headers,
    )
    assert conflict.status_code == 409

    # Unknown, expired, unowned and too-many attachments are rejected.
    missing = client.post(
        "/api/process_query",
        json={"query": "hi", "attachments": ["missing123"]},
        headers=_auth(),
    )
    assert missing.status_code == 422
    assert missing.json()["code"] == "invalid_attachment"

    unowned = client.post(
        "/api/process_query",
        json={"query": "hi", "attachments": [second]},
        headers=_auth(),
    )
    assert unowned.status_code == 422
    assert unowned.json()["code"] == "invalid_attachment"

    for bad in (
        ["a", "b", "c", "d", "e"],
        [first, first],
        ["bad/id"],
        "not-a-list",
    ):
        rejected = client.post(
            "/api/process_query",
            json={"query": "hi", "attachments": bad},
            headers=_auth(),
        )
        assert rejected.status_code == 422
        assert rejected.json()["code"] == "unprocessable_entity"

    raw_meta = fake.get(f"api_attachment:{first}")
    meta = json.loads(raw_meta)
    meta["expires_at"] = int(time.time()) - 1
    fake.set(f"api_attachment:{first}", json.dumps(meta), ex=60)
    expired = client.post(
        "/api/process_query",
        json={"query": "hi", "attachments": [first]},
        headers=_auth(),
    )
    assert expired.status_code == 422
    assert expired.json()["code"] == "invalid_attachment"
    assert fake.get(f"api_attachment:{first}") is None


def test_process_query_with_attachment_skips_quick_check(api):
    client, fake = api
    attachment_id = _upload(client).json()["attachment_id"]
    response = client.post(
        "/api/process_query",
        json={"query": "GPU load", "attachments": [attachment_id]},
        headers=_auth(),
    )
    assert response.status_code == 200
    assert fake.llen(main.PET_CHECK_QUEUE) == 0
    assert fake.llen(main.DESKTOP_RESPONSE_QUEUE) == 1


def test_delete_attachment_owner_cleanup(api):
    client, fake = api
    media_id = _upload(client).json()["attachment_id"]
    file_path = Path(main._media_directory()) / f"{media_id}.png"
    assert file_path.is_file()

    # Another caller cannot delete or use it.
    other_delete = client.delete(f"/api/attachments/{media_id}", headers=_auth("phone-token"))
    assert other_delete.status_code == 404

    deleted = client.delete(f"/api/attachments/{media_id}", headers=_auth())
    assert deleted.status_code == 200
    assert deleted.json() == {
        "attachment_id": media_id,
        "status": "deleted",
        "deleted": True,
    }
    assert fake.get(f"api_attachment:{media_id}") is None
    assert not file_path.exists()
    assert client.get(f"/api/media/{media_id}", headers=_auth()).status_code == 404
    assert client.delete(f"/api/attachments/{media_id}", headers=_auth()).status_code == 404
    assert client.delete("/api/attachments/bad.id", headers=_auth()).status_code == 422


def _register_media(fake, data=None, *, media_id="generated123", expires_at=None, request_id=None):
    data = data if data is not None else _png()
    meta = {
        "id": media_id,
        "media_id": media_id,
        "kind": "image",
        "mime": "image/png",
        "bytes": len(data),
        "width": 16,
        "height": 10,
        "ext": "png",
        "created_at": time.time(),
        "expires_at": expires_at if expires_at is not None else int(time.time()) + 600,
    }
    if request_id:
        meta["request_id"] = request_id
    directory = main._media_directory()
    media_utils.write_media_atomic(directory, media_id, "png", data)
    fake.set(f"api_media:{media_id}", json.dumps(meta), ex=600)
    return meta


def test_media_serving_success_unknown_expired_and_unsafe_paths(api, tmp_path):
    client, fake = api
    data = _png()
    _register_media(fake, data)
    served = client.get("/api/media/generated123", headers=_auth())
    assert served.status_code == 200
    assert served.content == data
    assert served.headers["content-type"] == "image/png"
    assert served.headers["cache-control"].startswith("private")
    assert served.headers["content-disposition"].startswith('inline; filename="generated123.png"')

    unknown = client.get("/api/media/unknown123", headers=_auth())
    assert unknown.status_code == 404
    assert unknown.json()["code"] == "not_found"
    assert client.get("/api/media/bad.id", headers=_auth()).status_code == 422
    assert client.get("/api/media/generated123").status_code == 401

    # Expired metadata is removed along with its file.
    expired_id = "expired123"
    _register_media(fake, data, media_id=expired_id, expires_at=int(time.time()) - 1)
    expired = client.get(f"/api/media/{expired_id}", headers=_auth())
    assert expired.status_code == 404
    assert fake.get(f"api_media:{expired_id}") is None
    assert not (Path(main._media_directory()) / f"{expired_id}.png").exists()

    # A symlink inside media storage pointing outside must never be served.
    outside = tmp_path / "outside.png"
    outside.write_bytes(data)
    symlink_id = "symlink123"
    meta = _register_media(fake, data, media_id=symlink_id)
    (Path(main._media_directory()) / f"{symlink_id}.png").unlink()
    (Path(main._media_directory()) / f"{symlink_id}.png").symlink_to(outside)
    unsafe = client.get(f"/api/media/{symlink_id}", headers=_auth())
    assert unsafe.status_code == 404
    assert outside.read_bytes() == data
    assert meta["media_id"] == symlink_id

    # Tampered metadata with a traversal extension is rejected, not served.
    tampered_id = "tampered123"
    meta = _register_media(fake, data, media_id=tampered_id)
    meta["ext"] = "../../outside"
    fake.set(f"api_media:{tampered_id}", json.dumps(meta), ex=600)
    assert client.get(f"/api/media/{tampered_id}", headers=_auth()).status_code == 404

    # Dangling metadata (missing file) is cleaned up.
    dangling_id = "dangling123"
    _register_media(fake, data, media_id=dangling_id)
    (Path(main._media_directory()) / f"{dangling_id}.png").unlink()
    assert client.get(f"/api/media/{dangling_id}", headers=_auth()).status_code == 404
    assert fake.get(f"api_media:{dangling_id}") is None


def test_purge_removes_request_media_keys_and_files(api):
    client, fake = api
    response = client.post(
        "/api/process_query",
        json={"query": "make an image", "client": "android"},
        headers=_auth(),
    )
    uid = response.json()["unique_id"]
    first_data = _png()
    second_data = _png()
    _register_media(fake, first_data, media_id="mediaone", request_id=uid)
    _register_media(fake, second_data, media_id="mediatwo")
    fake.set(
        f"pet_result:{uid}",
        json.dumps(
            {
                "response": "done",
                "speech_on_demand": True,
                "media": [
                    {
                        "id": "mediatwo",
                        "url": "/api/media/mediatwo",
                        "kind": "image",
                        "mime": "image/png",
                        "bytes": len(second_data),
                        "width": 16,
                        "height": 10,
                    }
                ],
            }
        ),
        ex=600,
    )
    directory = Path(main._media_directory())
    assert (directory / "mediaone.png").is_file()
    assert (directory / "mediatwo.png").is_file()

    purged = client.delete(f"/api/requests/{uid}/purge", headers=_auth())
    assert purged.status_code == 200, purged.text
    body = purged.json()
    assert body["status"] == "purged"
    assert body["removed_files"] >= 2
    assert fake.get("api_media:mediaone") is None
    assert fake.get("api_media:mediatwo") is None
    assert not (directory / "mediaone.png").exists()
    assert not (directory / "mediatwo.png").exists()
    assert client.get("/api/media/mediaone", headers=_auth()).status_code == 404


def test_media_capabilities_version_openapi_and_contract(api):
    client, _fake = api
    caps = client.get("/api/capabilities", headers=_auth()).json()
    assert caps["attachments"] is True
    assert caps["media_input"] is True
    assert caps["media_output"] is True
    assert caps["capabilities"]["media"] is True
    media = caps["media"]
    assert media["vision"] is False
    assert media["max_bytes"] == main._MEDIA_MAX_BYTES
    assert media["max_dimension"] == main._MEDIA_MAX_DIMENSION
    assert media["max_request_attachments"] == 4
    assert media["attachment_ttl_s"] == main._MEDIA_ATTACHMENT_TTL_S
    assert media["output_ttl_s"] == main._MEDIA_OUTPUT_TTL_S
    assert media["mime_types"] == ["image/png", "image/jpeg", "image/webp", "image/gif"]
    assert media["endpoints"]["upload"] == "/api/attachments"
    assert media["endpoints"]["serve"] == "/api/media/{media_id}"
    assert caps["limits"]["media_max_bytes"] == main._MEDIA_MAX_BYTES
    assert caps["ttls"]["media_attachment_ttl_s"] == main._MEDIA_ATTACHMENT_TTL_S

    version = client.get("/api/version", headers=_auth()).json()
    assert version["media"]["max_request_attachments"] == 4
    assert version["limits"]["media_output_ttl_s"] == main._MEDIA_OUTPUT_TTL_S

    spec = client.get("/openapi.json").json()
    assert {
        "/api/attachments",
        "/api/attachments/{attachment_id}",
        "/api/media/{media_id}",
    } <= set(spec["paths"])
    schemas = spec["components"]["schemas"]
    for name in ("AttachmentResponse", "AttachmentDeleteResponse", "MediaDescriptor"):
        assert name in schemas


def test_media_redis_failure_returns_unavailable(api, monkeypatch):
    client, fake = api
    media_id = _upload(client).json()["attachment_id"]
    original_get = fake.get

    def failing_get(key):
        if str(key).startswith(("api_media:", "api_attachment:")):
            raise ConnectionError("down")
        return original_get(key)

    monkeypatch.setattr(fake, "get", failing_get)
    response = client.get(f"/api/media/{media_id}", headers=_auth())
    assert response.status_code == 503
    assert response.json()["code"] == "media_unavailable"
    upload = _upload(client)
    assert upload.status_code == 503
    assert upload.json()["code"] == "media_unavailable"
