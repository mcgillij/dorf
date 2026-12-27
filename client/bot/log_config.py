import json
import logging
import os
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

from bot.log_context import get_request_id

# Anchor to the repo root so the log is found regardless of CWD.
_BASE_DIR = Path(__file__).resolve().parent.parent

_TEXT_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"


class _RequestIdFilter(logging.Filter):
    """Attach the current task's request ID when the caller did not supply one."""

    def filter(self, record):
        if not hasattr(record, "request_id"):
            record.request_id = get_request_id()
        return True


class _TextFormatter(logging.Formatter):
    """Keep the existing log line format; append request_id only when present."""

    def __init__(self):
        super().__init__(_TEXT_FORMAT)

    def format(self, record):
        line = super().format(record)
        request_id = getattr(record, "request_id", None)
        if request_id:
            line = f"{line} request_id={request_id}"
        return line


class _JsonFormatter(logging.Formatter):
    """One JSON object per line for machine-readable logs.

    Keep payloads deliberately small: correlation fields and the already
    safe message string, never arbitrary record attributes that might carry
    prompt or attachment data.
    """

    def format(self, record):
        document = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        request_id = getattr(record, "request_id", None)
        if request_id:
            document["request_id"] = request_id
        if record.exc_info:
            document["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(document, ensure_ascii=False)


def _formatter():
    if os.getenv("LOG_FORMAT", "text").strip().lower() == "json":
        return _JsonFormatter()
    return _TextFormatter()


def setup_logging():
    level_name = os.getenv("LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    formatter = _formatter()
    handler = RotatingFileHandler(
        _BASE_DIR / "bot.log",
        maxBytes=50 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    handler.setFormatter(formatter)
    handler.addFilter(_RequestIdFilter())
    handlers = [handler]
    if os.getenv("DORF_BACKGROUND_BOT") != "1":
        stream = logging.StreamHandler()
        stream.setFormatter(formatter)
        stream.addFilter(_RequestIdFilter())
        handlers.append(stream)
    logging.basicConfig(level=level, handlers=handlers)
