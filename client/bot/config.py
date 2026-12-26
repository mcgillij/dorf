import math
import os
from enum import Enum
from pathlib import Path
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[1] / ".env")

NIC_DISCORD_BOT_TOKEN = os.getenv("NIC_DISCORD_BOT_TOKEN", "")
if not NIC_DISCORD_BOT_TOKEN:
    raise ValueError(
        "NIC_DISCORD_BOT_TOKEN is missing. Please set it in the environment variables."
    )
DISCORD_BOT_TOKEN = os.getenv("DISCORD_BOT_TOKEN", "")
if not DISCORD_BOT_TOKEN:
    raise ValueError(
        "DISCORD_BOT_TOKEN is missing. Please set it in the environment variables."
    )
# Configure Redis
REDIS_HOST = os.getenv("REDIS_HOST", "localhost")
REDIS_PORT = int(os.getenv("REDIS_PORT", 6379))
REDIS_DB = int(os.getenv("REDIS_DB", 0))
REDIS_PASSWORD = os.getenv("REDIS_PASSWORD") or None

# Discord guild id
GUILD_ID = os.getenv("GUILD_ID", "")


def _require_int(name: str) -> int:
    """Read an integer env var with a clear error instead of int('') crashing."""
    raw = os.getenv(name, "")
    try:
        return int(raw)
    except ValueError:
        raise ValueError(
            f"{name} is missing or not an integer. "
            "Set it to the Discord channel id in .env."
        ) from None


def _env_int_min(name: str, default: int, minimum: int) -> int:
    raw = os.getenv(name, str(default))
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from None
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}")
    return value


def _env_float_min(name: str, default: float, minimum: float) -> float:
    raw = os.getenv(name, str(default))
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"{name} must be a number, got {raw!r}") from None
    if not math.isfinite(value):
        raise ValueError(f"{name} must be finite, got {raw!r}")
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}")
    return value


# Voice Channel id
VOICE_CHANNEL_ID = _require_int("VOICE_CHANNEL_ID")
CAPTURE_PERSONA = os.getenv("CAPTURE_PERSONA", "derf").strip().lower()
# Chat channel id
CHAT_CHANNEL_ID = _require_int("CHAT_CHANNEL_ID")

# Tunable SQLite chat history.
CLIENT_DIR = Path(__file__).resolve().parents[1]
CHAT_HISTORY_DB = os.getenv("CHAT_HISTORY_DB") or str(CLIENT_DIR / "chat_history.db")
CHAT_HISTORY_MAX_MESSAGES = _env_int_min("CHAT_HISTORY_MAX_MESSAGES", 40, 1)
CHAT_HISTORY_MAX_AGE_DAYS = _env_float_min("CHAT_HISTORY_MAX_AGE_DAYS", 14.0, 0.0)
CHAT_HISTORY_MAX_CHARS = _env_int_min("CHAT_HISTORY_MAX_CHARS", 8000, 1)
CHAT_HISTORY_RETENTION_DAYS = _env_float_min("CHAT_HISTORY_RETENTION_DAYS", 90.0, 0.0)
CHAT_HISTORY_SESSION_TTL_HOURS = _env_float_min("CHAT_HISTORY_SESSION_TTL_HOURS", 24.0, 0.0)

# Direct LM Studio calls.
LLM_TIMEOUT_S = _env_float_min("LLM_TIMEOUT_S", 120.0, 1.0)
LLM_MAX_CONCURRENCY = _env_int_min("LLM_MAX_CONCURRENCY", 2, 1)

# Tool-call framework
# Remote hosts queried over SSH by the status tools (comma separated). The
# host the bot runs on is always included as "local", and a configured host
# whose name matches this machine's hostname is skipped, so a box never
# reports on itself twice under two names.
SSH_HOSTS = [
    host.strip() for host in os.getenv("SSH_HOSTS", "").split(",") if host.strip()
]
# How long a docker status report is reused before re-querying the hosts.
DOCKER_STATUS_CACHE_TTL = int(os.getenv("DOCKER_STATUS_CACHE_TTL", "60"))
# Cache lifetimes for the other status tools.
DISK_CACHE_TTL = int(os.getenv("DISK_CACHE_TTL", "30"))
TAILSCALE_CACHE_TTL = int(os.getenv("TAILSCALE_CACHE_TTL", "60"))
# Weather lookup: default location for wttr.in (empty = IP auto-detect).
WEATHER_LOCATION = os.getenv("WEATHER_LOCATION", "")
WEATHER_CACHE_TTL = int(os.getenv("WEATHER_CACHE_TTL", "900"))
# TLS expiry check: hosts to inspect, "host" or "host:port", comma separated.
# Unprivileged: each check is just a TLS handshake.
SSL_HOSTS = [
    target.strip()
    for target in os.getenv("SSL_HOSTS", "").split(",")
    if target.strip()
]
SSL_CACHE_TTL = int(os.getenv("SSL_CACHE_TTL", "3600"))
# HTTP probes for service health checks (full URLs, comma separated).
SERVICE_URLS = [
    url.strip() for url in os.getenv("SERVICE_URLS", "").split(",") if url.strip()
]
SERVICE_HEALTH_CACHE_TTL = int(os.getenv("SERVICE_HEALTH_CACHE_TTL", "30"))
# Cache lifetimes for the other status tools.
MEMORY_CACHE_TTL = int(os.getenv("MEMORY_CACHE_TTL", "30"))
GPU_CACHE_TTL = int(os.getenv("GPU_CACHE_TTL", "15"))
FAILED_SERVICES_CACHE_TTL = int(os.getenv("FAILED_SERVICES_CACHE_TTL", "60"))
# Discord user id allowed to run privileged commands (e.g. !services).
# Empty disables the restriction.
OWNER_DISCORD_ID = os.getenv("OWNER_DISCORD_ID", "").strip()


def discord_diagnostics_allowed(author_id: int) -> bool:
    """Apply the same owner setting to direct and queued Discord commands."""
    return bool(OWNER_DISCORD_ID) and str(author_id) == OWNER_DISCORD_ID


class AvatarState(Enum):
    IDLE = "idle"
    TALKING = "talking"
    THINKING = "thinking"
    DRAWING = "drawing"
