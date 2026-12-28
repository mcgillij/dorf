"""Image parsing and safe on-disk storage helpers for the media contract.

Only the standard library is used so the API can validate PNG, JPEG, WebP and
GIF uploads without adding runtime dependencies. Parsing reads magic bytes and
header dimensions; it never decodes pixel data or logs attachment bytes.
"""

from __future__ import annotations

import os
import re
import stat
import tempfile
from pathlib import Path

from contract import CONTRACT

REPO_ROOT = Path(__file__).resolve().parent.parent
MEDIA_CONFIG = CONTRACT.get("media") or {}
ALLOWED_MIME_TYPES: tuple[str, ...] = tuple(MEDIA_CONFIG.get("mime_types") or ())
MIME_EXTENSIONS = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
}
ALLOWED_EXTENSIONS = frozenset(MIME_EXTENSIONS.values())
_MEDIA_ID_RE = re.compile(CONTRACT["patterns"]["media_id"])
_MEDIA_FILE_RE = re.compile(r"^([A-Za-z0-9_-]{1,128})\.(png|jpg|webp|gif)$")


class MediaValidationError(ValueError):
    """Typed validation failure mapped to the API's uniform error payload."""

    def __init__(self, detail: str, *, code: str, status_code: int) -> None:
        super().__init__(detail)
        self.detail = detail
        self.code = code
        self.status_code = status_code


def normalize_mime(content_type: str | None) -> str:
    """Return the canonical lowercase MIME type (ignoring parameters)."""
    raw = (content_type or "").split(";", 1)[0].strip().lower()
    if raw not in ALLOWED_MIME_TYPES or raw not in MIME_EXTENSIONS:
        raise MediaValidationError(
            "Unsupported media type",
            code="unsupported_media_type",
            status_code=415,
        )
    return raw


def sanitize_filename(raw: str | None, mime: str) -> str:
    """Return a bounded display name that can never be used as a path."""
    if not isinstance(raw, str):
        return f"image.{MIME_EXTENSIONS.get(mime, 'png')}"
    # Keep only the final path component and remove control characters.
    name = raw.replace("\\", "/").rsplit("/", 1)[-1].strip()
    name = "".join(ch for ch in name if ord(ch) >= 32 and ord(ch) != 127)
    name = name[:128].strip(" .")
    if not name:
        return f"image.{MIME_EXTENSIONS.get(mime, 'png')}"
    return name


def _png_size(data: bytes) -> tuple[int, int]:
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError
    if data[12:16] != b"IHDR":
        raise ValueError
    width = int.from_bytes(data[16:20], "big")
    height = int.from_bytes(data[20:24], "big")
    return width, height


def _gif_size(data: bytes) -> tuple[int, int]:
    if len(data) < 10 or data[:6] not in (b"GIF87a", b"GIF89a"):
        raise ValueError
    width = int.from_bytes(data[6:8], "little")
    height = int.from_bytes(data[8:10], "little")
    return width, height


def _jpeg_size(data: bytes) -> tuple[int, int]:
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        raise ValueError
    index = 2
    length = len(data)
    sof_markers = {
        0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
        0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
    }
    while index < length:
        if data[index] != 0xFF:
            index += 1
            continue
        while index < length and data[index] == 0xFF:
            index += 1
        if index >= length:
            break
        marker = data[index]
        index += 1
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
            continue
        if marker == 0xDA:  # SOS: scan data follows; SOF must have been seen.
            break
        if index + 2 > length:
            raise ValueError
        segment_length = int.from_bytes(data[index:index + 2], "big")
        if segment_length < 2 or index + segment_length > length:
            raise ValueError
        if marker in sof_markers:
            if segment_length < 7:
                raise ValueError
            height = int.from_bytes(data[index + 3:index + 5], "big")
            width = int.from_bytes(data[index + 5:index + 7], "big")
            return width, height
        index += segment_length
    raise ValueError


def _webp_size(data: bytes) -> tuple[int, int]:
    if len(data) < 20 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        raise ValueError
    chunk = data[12:16]
    chunk_size = int.from_bytes(data[16:20], "little")
    payload = data[20:]
    if len(payload) < min(chunk_size, 10) or chunk_size < 10:
        raise ValueError
    if chunk == b"VP8X":
        if len(payload) < 10:
            raise ValueError
        width = int.from_bytes(payload[4:7], "little") + 1
        height = int.from_bytes(payload[7:10], "little") + 1
        return width, height
    if chunk == b"VP8L":
        if len(payload) < 5 or payload[0] != 0x2F:
            raise ValueError
        bits = int.from_bytes(payload[1:5], "little")
        width = (bits & 0x3FFF) + 1
        height = ((bits >> 14) & 0x3FFF) + 1
        return width, height
    if chunk == b"VP8 ":
        if len(payload) < 10 or payload[3:6] != b"\x9d\x01\x2a":
            raise ValueError
        width = int.from_bytes(payload[6:8], "little") & 0x3FFF
        height = int.from_bytes(payload[8:10], "little") & 0x3FFF
        return width, height
    raise ValueError


_SIZE_PARSERS = {
    "image/png": _png_size,
    "image/jpeg": _jpeg_size,
    "image/webp": _webp_size,
    "image/gif": _gif_size,
}


def parse_image(
    data: bytes,
    content_type: str | None,
    *,
    max_bytes: int,
    max_dimension: int,
) -> tuple[str, str, int, int]:
    """Validate an image upload and return (mime, extension, width, height)."""
    mime = normalize_mime(content_type)
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise MediaValidationError(
            "Image attachment is empty",
            code="invalid_media",
            status_code=422,
        )
    if len(data) > max_bytes:
        raise MediaValidationError(
            "Image attachment exceeds the size limit",
            code="media_too_large",
            status_code=413,
        )
    try:
        width, height = _SIZE_PARSERS[mime](bytes(data))
    except (ValueError, IndexError, KeyError):
        raise MediaValidationError(
            "Invalid or corrupt image attachment",
            code="invalid_media",
            status_code=422,
        ) from None
    if (
        width <= 0
        or height <= 0
        or width > max_dimension
        or height > max_dimension
    ):
        raise MediaValidationError(
            "Invalid image dimensions",
            code="invalid_media",
            status_code=422,
        )
    return mime, MIME_EXTENSIONS[mime], width, height


def resolve_media_dir(repo_root: Path | None = None) -> Path:
    """Resolve API_MEDIA_DIR consistently in the API and bot processes.

    The default is ``<repo>/client/output/api-media``. Relative overrides are
    resolved against ``<repo>/client`` so both processes share one directory.
    """
    root = Path(repo_root) if repo_root is not None else REPO_ROOT
    base = root / "client"
    raw = (os.getenv("API_MEDIA_DIR") or "").strip()
    if not raw:
        return base / "output" / "api-media"
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = base / path
    return path


def safe_directory(directory: Path, *, create: bool = False) -> Path | None:
    """Return a verified non-symlink media directory, or None when unusable."""
    try:
        path = Path(directory)
        if path.is_symlink():
            return None
        if create:
            path.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(path, 0o700)
            except OSError:
                pass
        if not path.is_dir():
            return None
        resolved = path.resolve(strict=True)
        if resolved.is_symlink():
            return None
        return resolved
    except OSError:
        return None


def _safe_media_path(
    directory: Path, media_id: str, ext: str, *, create_dir: bool = False
) -> Path | None:
    if not isinstance(media_id, str) or not _MEDIA_ID_RE.fullmatch(media_id):
        return None
    if ext not in ALLOWED_EXTENSIONS:
        return None
    base = safe_directory(directory, create=create_dir)
    if base is None:
        return None
    path = base / f"{media_id}.{ext}"
    try:
        if path.is_symlink():
            return None
        if path.resolve(strict=False).parent != base:
            return None
    except OSError:
        return None
    return path


def write_media_atomic(directory: Path, media_id: str, ext: str, data: bytes) -> None:
    """Atomically write an image under the media directory with mode 0600."""
    path = _safe_media_path(directory, media_id, ext, create_dir=True)
    if path is None:
        raise MediaValidationError(
            "Media storage is unavailable", code="media_unavailable", status_code=503
        )
    fd = -1
    temp_path: Path | None = None
    try:
        fd, temp_name = tempfile.mkstemp(prefix=".tmp-", dir=path.parent)
        temp_path = Path(temp_name)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
        temp_path = None
    except OSError as exc:
        raise MediaValidationError(
            "Media storage is unavailable", code="media_unavailable", status_code=503
        ) from exc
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


def read_media_file(
    directory: Path, media_id: str, ext: str, *, max_bytes: int
) -> bytes | None:
    """Read a regular, non-symlink media file without following links."""
    path = _safe_media_path(directory, media_id, ext)
    if path is None:
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        info = os.stat(path, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
            return None
        fd = os.open(path, flags)
        try:
            with os.fdopen(fd, "rb") as handle:
                data = handle.read(max_bytes + 1)
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
    except OSError:
        return None
    if len(data) > max_bytes:
        return None
    return data


def media_file_exists(
    directory: Path, media_id: str, ext: str, *, max_bytes: int
) -> bool:
    path = _safe_media_path(directory, media_id, ext)
    if path is None:
        return False
    try:
        info = os.stat(path, follow_symlinks=False)
        return (
            stat.S_ISREG(info.st_mode)
            and 0 < info.st_size <= max_bytes
            and path.resolve(strict=True).parent == path.parent.resolve(strict=True)
        )
    except OSError:
        return False


def delete_media_file(directory: Path, media_id: str, ext: str) -> int:
    path = _safe_media_path(directory, media_id, ext)
    if path is None:
        return 0
    try:
        if not path.exists():
            return 0
        path.unlink()
        return 1
    except OSError:
        return 0


def iter_media_files(directory: Path, *, limit: int = 200) -> list[tuple[Path, str, str]]:
    """List bounded recognized media files (path, media_id, ext)."""
    base = safe_directory(directory)
    if base is None:
        return []
    found: list[tuple[Path, str, str]] = []
    try:
        for entry in os.scandir(base):
            if len(found) >= limit:
                break
            match = _MEDIA_FILE_RE.fullmatch(entry.name)
            if not match or entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                continue
            found.append((Path(entry.path), match.group(1), match.group(2)))
    except OSError:
        return found
    return found
