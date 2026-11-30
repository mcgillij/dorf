import os
from enum import Enum
from pathlib import Path
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[1] / ".env")

AUTH_TOKEN = os.getenv("AUTH_TOKEN", "")  # To LLM
if not AUTH_TOKEN:
    raise ValueError(
        "AUTH_TOKEN is missing. Please set it in the environment variables."
    )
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

# Constants for LLM API interaction
LLM_HOST = os.getenv("LLM_HOST", "")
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


# Voice Channel id
VOICE_CHANNEL_ID = _require_int("VOICE_CHANNEL_ID")
CAPTURE_PERSONA = os.getenv("CAPTURE_PERSONA", "derf").strip().lower()
# Chat channel id
CHAT_CHANNEL_ID = _require_int("CHAT_CHANNEL_ID")
WHEREAMI = os.getenv("WHEREAMI", "")


class AvatarState(Enum):
    IDLE = "idle"
    TALKING = "talking"
    THINKING = "thinking"
    DRAWING = "drawing"
