import os

from bot.config import WHEREAMI

# Define constants for queue names
DERF_RESPONSE_QUEUE = "voice_response_queue"
DERF_RESPONSE_KEY_PREFIX = "response_queue"
DERF_SUMMARIZER_QUEUE = "summarizer_queue"
DERF_RESPONSE_KEY = "response"
DERF_AUDIO_QUEUE = "audio_queue"
DERF_PLAYBACK_QUEUE = "playback_queue"

SUMMARIZER_RESPONSE_KEY = "summarizer"

NIC_RESPONSE_QUEUE = "voice_nic_response_queue"
NIC_RESPONSE_KEY_PREFIX = "response_nic_queue"
NIC_SUMMARIZER_QUEUE = "nic_summarizer_queue"
NIC_RESPONSE_KEY = "response_nic"
NIC_AUDIO_QUEUE = "audio_nic_queue"
NIC_PLAYBACK_QUEUE = "playback_nic_queue"

# Redis queue names as constants
WHISPER_QUEUE = "whisper_queue"
WHISPER_INFLIGHT_QUEUE = "whisper_inflight_queue"
WHISPER_DEAD_QUEUE = "whisper_dead_queue"
VOICE_RESPONSE_QUEUE = "voice_response_queue"
VOICE_NIC_RESPONSE_QUEUE = "voice_nic_response_queue"
# Items that keep failing after retries go here for postmortem instead of
# vanishing.
VOICE_RESPONSE_DEAD_QUEUE = "voice_response_dead_queue"
VOICE_SPEECH_DEAD_QUEUE = "voice_speech_dead_queue"
# Per-bot control queues: a shared control queue plus competing BLPOP consumers
# meant a "stop" could be consumed by the wrong bot and leave the other talking.
VOICE_CONTROL_DERF_QUEUE = "voice_control_derf_queue"
VOICE_CONTROL_NIC_QUEUE = "voice_control_nic_queue"

# Per-room and persona watermark for cancelling older speech jobs.
VOICE_STOP_KEY_PREFIX = "voice_stop_before"

# TTS Voice Settings
# Backend selection: registry key in bot/tts (PROVIDER_CLASSES). Unknown names
# fail loudly with the available list when the first consumer calls
# get_provider().
TTS_PROVIDER = os.getenv("TTS_PROVIDER", "kokoro")
TTS_VOICE = "am_adam"
TTS_VOICE_NICOLE = "af_nicole"

# LLM Search assist
MAX_PREDICTION_ROUNDS = 10

# LLM Responses
LONG_RESPONSE_THRESHOLD = 1000
# llm search
RELEVANT_THRESHOLD = 0.5
# Commands
EMOJI_DB = "emojis.db"
MACRO_DB = "macros.db"
FACTION_DB = "faction_data.db"
METRICS_DB = "metrics.db"
NEWS_DB = "news_agent.db"
INSULT_DB = "insult.db"
AVATAR_STATE_DB_PATH = "avatar_state.db"

# factions
DEFAULT_FACTIONS = [
    {"name": "Atiyas", "symbol": "🐺", "color": "#FFA500"},
    {"name": "Rosies", "symbol": "🐕", "color": "#87CEFA"},
    {"name": "Booms", "symbol": "🐩", "color": "#8A2BE2"},
]

# temporary conditional based on my local env
WORKSPACE = ""
if WHEREAMI == "server":
    WORKSPACE = "birthright"
else:
    WORKSPACE = "a-new-workspace"  # used on my desktop

NIC_WORKSPACE = "nic"
SESSION_ID = "my-session-id"
NIC_SESSION_ID = "my-session-id"

SPACK_DIR = "spack/"
FRIEREN_DIR = "frieren/"

# Leveling
XP_DB = "xp_users.db"
# Cooldown between XP gains per user (seconds). Note: the value is 10s —
# the old "# 1 minute" comment was stale.
XP_COOLDOWN_SECONDS = 10

def level_threshold(lvl: int) -> int:
    return 5 * (lvl**2) + 50 * lvl + 100


LEVEL_THRESHOLDS = level_threshold

LEVEL_ROLE_MAPPING = {
    0: 1364048765727801344,  # Wanderer
    5: 1364042278930219120,  # Noob
    10: 1364042608757837965,  # Scrub
    15: 1364045146521600041,  # Squire
    20: 1364042802643865621,  # Knight
    25: 1364043033036722276,  # Spellblade
    30: 1364045512659046410,  # Berzerker
    35: 1364045794180726825,  # Paladin
    40: 1364043151475605655,  # Archmage
    45: 1364043083590795397,  # Dragonlord
    50: 1364043193003544690,  # Einherjar
}

PRESTIGE_ROLE_ID = 1370154641098149929

# filtered words from bot responses
FILTERED_KEYWORDS = {
    "behavior driven development",
    "QA",
    "BDD",
    "pytest",
    "testing",
    "gherkin",
    "test",
    "specflow",
    "cypress",
    "playwrite",
}  # Add the keywords to filter

FILTERED_RESPONSES = [
    "Nice try nerd!",
    "Nice try, but you're still a noob.",
    "Almost there, but not close enough.",
    "You missed by a mile!",
    "Not quite, keep trying harder!",
    "Close, but you need to step it up.",
    "You were almost there, but not quite.",
    "Good effort, now go learn more.",
    "Almost had it, but not quite enough.",
    "Nice shot, just a little off.",
    "Almost got it, but still missing the mark.",
    "You're close, but need to practice more.",
    "Almost there, but you’re slipping.",
    "Good try, now go study up.",
    "Not exactly right, but keep trying!",
    "Close enough for a joke, but not real.",
    "Nice effort, just need a bit more focus.",
    "You were almost there, but still off.",
    "Good start, now go get it right.",
    "Almost had it, but missed by a long shot.",
    "Nice attempt, but you're not there yet.",
    "Close, but you need to work harder.",
    "You were almost there, but still off-base.",
    "Good effort, now go get it right.",
    "Almost got it, just a little more.",
    "Nice try, but the answer eludes you.",
    "Close enough for a laugh, not real.",
    "You were almost there, but still off.",
    "Good effort, now go get it right!",
    "Almost had it, just need to focus more.",
    "Nice try, but the answer is eluding you.",
    "Close enough for a joke, not real.",
    "You were almost there, but still off.",
    "Good effort, now go get it right!",
    "Almost got it, just need to focus more.",
    "Nice attempt, but the answer is elusive.",
    "Close enough for a laugh, not real.",
    "You were almost there, but still off.",
    "Good effort, now go get it right!",
    "Almost had it, just need to focus more.",
    "Nice try, but the answer is elusive.",
]
