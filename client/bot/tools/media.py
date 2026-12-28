"""Request-scoped collection of structured generated-media descriptors."""

from __future__ import annotations

import contextvars
import re
from contextlib import contextmanager

from bot import constants

_MAX_COLLECTED_MEDIA = max(1, min(8, int(constants.MEDIA_MAX_REQUEST_ATTACHMENTS)))
_MEDIA_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")

_TOOL_MEDIA: contextvars.ContextVar[list[dict] | None] = contextvars.ContextVar(
    "dorf_tool_media", default=None
)


def _clean_media(value) -> dict | None:
    if not isinstance(value, dict):
        return None
    media_id = value.get("id")
    if not isinstance(media_id, str) or not _MEDIA_ID_RE.fullmatch(media_id):
        return None
    if value.get("kind") != "image":
        return None
    mime = value.get("mime")
    if mime not in constants.MEDIA_MIME_TYPES:
        return None
    byte_count = value.get("bytes")
    width = value.get("width")
    height = value.get("height")
    if (
        not isinstance(byte_count, int)
        or isinstance(byte_count, bool)
        or not (0 < byte_count <= constants.MEDIA_MAX_BYTES)
    ):
        return None
    for dimension in (width, height):
        if (
            not isinstance(dimension, int)
            or isinstance(dimension, bool)
            or not (0 < dimension <= constants.MEDIA_MAX_DIMENSION)
        ):
            return None
    url = value.get("url")
    expected_url = f"/api/media/{media_id}"
    if url is not None and url != expected_url:
        return None
    return {
        "id": media_id,
        "url": expected_url,
        "kind": "image",
        "mime": mime,
        "bytes": byte_count,
        "width": width,
        "height": height,
    }


@contextmanager
def collect_tool_media():
    """Collect generated-media descriptors recorded during one request."""
    media: list[dict] = []
    token = _TOOL_MEDIA.set(media)
    try:
        yield media
    finally:
        _TOOL_MEDIA.reset(token)


def record_tool_media(value) -> None:
    """Record one generated-media descriptor for the active request, if any."""
    media = _TOOL_MEDIA.get()
    if media is None or len(media) >= _MAX_COLLECTED_MEDIA:
        return
    cleaned = _clean_media(value)
    if cleaned is None:
        return
    if any(existing.get("id") == cleaned["id"] for existing in media):
        return
    media.append(cleaned)


def normalize_tool_media(values) -> list[dict]:
    """Deduplicate and bound already-recorded media descriptors."""
    result: list[dict] = []
    if not isinstance(values, (list, tuple)):
        return result
    for value in values:
        if len(result) >= _MAX_COLLECTED_MEDIA:
            break
        cleaned = _clean_media(value)
        if cleaned is None:
            continue
        if any(existing.get("id") == cleaned["id"] for existing in result):
            continue
        result.append(cleaned)
    return result
