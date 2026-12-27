"""Bounded, metadata-only digest of recent ERROR/CRITICAL log lines."""

import json
import re
from collections import Counter
from pathlib import Path

from bot import log_config

_TEXT_ERROR = re.compile(
    r"^(?P<ts>[^ ]+ [^ ]+) - (?P<logger>\S+) - (?P<level>ERROR|CRITICAL) - (?P<message>.*)$"
)
_SAFE_EVENT = re.compile(r"^[A-Za-z0-9_.:-]{1,120}$")
_DEFAULT_MAX_BYTES = 256 * 1024
_DEFAULT_MAX_LINES = 4000
_DEFAULT_MAX_GROUPS = 20


def _log_files(base_dir: Path | None = None) -> list[Path]:
    """Return bot.log and its rotated backups, oldest to newest."""
    directory = base_dir or log_config._BASE_DIR
    main = Path(directory) / "bot.log"
    files = []
    if main.is_file():
        files.append(main)
    backups = []
    for candidate in Path(directory).glob("bot.log.*"):
        try:
            index = int(candidate.name.rsplit(".", 1)[-1])
        except ValueError:
            continue
        backups.append((index, candidate))
    backups.sort(reverse=True)  # bot.log.5 (oldest) ... bot.log.1 (newest)
    files = [path for _, path in backups if path.is_file()] + files
    return files


def _read_tail(files: list[Path], max_bytes: int) -> list[str]:
    remaining = max_bytes
    chunks = []
    for path in reversed(files):
        if remaining <= 0:
            break
        try:
            size = path.stat().st_size
            with path.open("rb") as handle:
                if size > remaining:
                    handle.seek(size - remaining)
                data = handle.read()
        except OSError:
            continue
        remaining -= len(data)
        chunks.append(data.decode("utf-8", errors="replace"))
    text = "".join(reversed(chunks))
    return text.splitlines()[-_DEFAULT_MAX_LINES:]


def _parse_line(line: str) -> tuple[str, str, str, str] | None:
    line = line.strip()
    if not line:
        return None
    if line.startswith("{"):
        try:
            record = json.loads(line)
        except ValueError:
            record = None
        if isinstance(record, dict) and record.get("level") in ("ERROR", "CRITICAL"):
            ts = str(record.get("ts", ""))
            logger = str(record.get("logger", "?"))
            level = str(record.get("level"))
            message = str(record.get("message", ""))
            return ts, logger, level, message
        return None
    match = _TEXT_ERROR.match(line)
    if not match:
        return None
    return (
        match.group("ts"),
        match.group("logger"),
        match.group("level"),
        match.group("message"),
    )


def _event_name(message: str) -> str:
    """Keep the structured event token, never its values or free text."""
    token = message.split(None, 1)[0].strip() if message else "unknown"
    return token if _SAFE_EVENT.fullmatch(token) else "unknown"


def recent_error_digest(
    *,
    base_dir: Path | None = None,
    max_bytes: int = _DEFAULT_MAX_BYTES,
    max_groups: int = _DEFAULT_MAX_GROUPS,
) -> dict:
    """Return aggregated recent error events without message payloads."""
    files = _log_files(base_dir)
    counts: Counter[tuple[str, str, str]] = Counter()
    last_seen: dict[tuple[str, str, str], str] = {}
    total = 0
    for line in _read_tail(files, max(0, int(max_bytes))):
        parsed = _parse_line(line)
        if parsed is None:
            continue
        ts, logger, level, message = parsed
        key = (logger, level, _event_name(message))
        counts[key] += 1
        last_seen[key] = ts
        total += 1
    groups = [
        {
            "logger": logger,
            "level": level,
            "event": event,
            "count": count,
            "last_seen": last_seen[(logger, level, event)],
        }
        for (logger, level, event), count in counts.most_common(max(1, int(max_groups)))
    ]
    return {"total_lines": total, "groups": groups, "files_scanned": [p.name for p in files]}
