"""Safe generated-media registration shared with the API media endpoint.

Generated images are copied atomically into ``API_MEDIA_DIR`` and registered
under ``api_media:<id>`` with bounded metadata and a TTL. Binary bytes and
filesystem paths never enter Redis metadata or logs.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
import uuid
from pathlib import Path

from bot import constants
from bot.contract import REPO_ROOT
from bot.redis_client import redis_client

_MEDIA_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_MIME_EXTENSIONS = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
}
_ALLOWED_EXTENSIONS = frozenset(_MIME_EXTENSIONS.values())


def media_dir() -> Path:
    """Resolve API_MEDIA_DIR the same way as the API process."""
    raw = (os.getenv("API_MEDIA_DIR") or "").strip()
    base = REPO_ROOT / "client"
    if not raw:
        return base / "output" / "api-media"
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = base / path
    return path


def _safe_directory(directory: Path) -> Path:
    path = Path(directory)
    if path.is_symlink():
        raise OSError("media directory must not be a symlink")
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    if path.is_symlink() or not path.is_dir():
        raise OSError("media directory is unavailable")
    return path.resolve(strict=True)


def _write_atomic(directory: Path, media_id: str, ext: str, data: bytes) -> None:
    if not _MEDIA_ID_RE.fullmatch(media_id) or ext not in _ALLOWED_EXTENSIONS:
        raise ValueError("invalid media path")
    base = _safe_directory(directory)
    destination = base / f"{media_id}.{ext}"
    if destination.is_symlink() or destination.resolve(strict=False).parent != base:
        raise OSError("unsafe media path")
    fd = -1
    temp_path: Path | None = None
    try:
        fd, temp_name = tempfile.mkstemp(prefix=".tmp-", dir=base)
        temp_path = Path(temp_name)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, destination)
        temp_path = None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass


def register_media_bytes(
    data: bytes,
    *,
    mime: str = "image/png",
    width: int,
    height: int,
    ext: str | None = None,
    request_id: str | None = None,
    source: str | None = None,
    owner: str | None = None,
    ttl_s: int | None = None,
) -> dict:
    """Store image bytes under API_MEDIA_DIR and register a bounded media key."""
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise ValueError("empty media")
    if len(data) > constants.MEDIA_MAX_BYTES:
        raise ValueError("media exceeds size limit")
    if mime not in constants.MEDIA_MIME_TYPES or mime not in _MIME_EXTENSIONS:
        raise ValueError("unsupported media type")
    if (
        not isinstance(width, int)
        or not isinstance(height, int)
        or width <= 0
        or height <= 0
        or width > constants.MEDIA_MAX_DIMENSION
        or height > constants.MEDIA_MAX_DIMENSION
    ):
        raise ValueError("invalid media dimensions")
    extension = ext or _MIME_EXTENSIONS[mime]
    if extension not in _ALLOWED_EXTENSIONS:
        raise ValueError("invalid media extension")
    ttl = max(1, int(ttl_s or constants.MEDIA_OUTPUT_TTL_S))
    media_id = uuid.uuid4().hex
    now = time.time()
    expires_at = int(now) + ttl
    meta = {
        "id": media_id,
        "media_id": media_id,
        "kind": "image",
        "mime": mime,
        "bytes": len(data),
        "width": width,
        "height": height,
        "ext": extension,
        "created_at": now,
        "expires_at": expires_at,
    }
    if isinstance(request_id, str) and _MEDIA_ID_RE.fullmatch(request_id):
        meta["request_id"] = request_id
    if isinstance(source, str) and source.strip():
        meta["source"] = source.strip()[:32]
    if isinstance(owner, str) and owner.strip():
        meta["owner"] = owner.strip()[:64]
    _write_atomic(media_dir(), media_id, extension, bytes(data))
    try:
        redis_client.set(
            f"{constants.MEDIA_KEY_PREFIX}:{media_id}",
            json.dumps(meta),
            ex=ttl,
        )
    except Exception:
        try:
            (media_dir() / f"{media_id}.{extension}").unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return {
        "id": media_id,
        "url": f"/api/media/{media_id}",
        "kind": "image",
        "mime": mime,
        "bytes": len(data),
        "width": width,
        "height": height,
    }
