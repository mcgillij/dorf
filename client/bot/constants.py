import os

from bot.contract import CONTRACT

_QUEUES = CONTRACT["queues"]
_KEY_PREFIXES = CONTRACT["key_prefixes"]
_KEYS = CONTRACT["keys"]
_LIMITS = CONTRACT["limits"]


def env_positive_int(name: str, default: int, *, minimum: int = 1) -> int:
    """Read an integer override from the environment, falling back safely."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        return default
    if value < minimum:
        return minimum
    return value

# Define constants for queue names. Values come from shared/contract.json so
# the API and client cannot drift.
DERF_RESPONSE_QUEUE = _QUEUES["voice_response"]
DERF_RESPONSE_KEY_PREFIX = _QUEUES["derf_response"]
DERF_SUMMARIZER_QUEUE = _QUEUES["summarizer"]
DERF_RESPONSE_KEY = _KEY_PREFIXES["response"]
DERF_AUDIO_QUEUE = _QUEUES["audio"]
DERF_PLAYBACK_QUEUE = _QUEUES["playback"]

SUMMARIZER_RESPONSE_KEY = _KEY_PREFIXES["summarizer"]

NIC_RESPONSE_QUEUE = _QUEUES["voice_nic_response"]
NIC_RESPONSE_KEY_PREFIX = _QUEUES["nic_response"]
NIC_SUMMARIZER_QUEUE = _QUEUES["nic_summarizer"]
NIC_RESPONSE_KEY = _KEY_PREFIXES["response_nic"]
NIC_AUDIO_QUEUE = _QUEUES["nic_audio"]
NIC_PLAYBACK_QUEUE = _QUEUES["nic_playback"]

# Redis queue names as constants
WHISPER_QUEUE = _QUEUES["whisper"]
WHISPER_INFLIGHT_QUEUE = _QUEUES["whisper_inflight"]
WHISPER_DEAD_QUEUE = _QUEUES["whisper_dead"]
VOICE_RESPONSE_QUEUE = _QUEUES["voice_response"]
VOICE_NIC_RESPONSE_QUEUE = _QUEUES["voice_nic_response"]
# Items that keep failing after retries go here for postmortem instead of
# vanishing.
VOICE_RESPONSE_DEAD_QUEUE = _QUEUES["voice_response_dead"]
VOICE_SPEECH_DEAD_QUEUE = _QUEUES["voice_speech_dead"]
# Per-bot control queues: a shared control queue plus competing BLPOP consumers
# meant a "stop" could be consumed by the wrong bot and leave the other talking.
VOICE_CONTROL_DERF_QUEUE = _QUEUES["voice_control_derf"]
VOICE_CONTROL_NIC_QUEUE = _QUEUES["voice_control_nic"]

# Per-room and persona watermark for cancelling older speech jobs.
VOICE_STOP_KEY_PREFIX = _KEY_PREFIXES["voice_stop_before"]

# Shared pet/API queue and Redis key contract values. Worker code can import
# these instead of maintaining local copies.
RESPONSE_QUEUE = _QUEUES["response"]
ANDROID_RESPONSE_QUEUE = _QUEUES["android_response"]
DESKTOP_RESPONSE_QUEUE = _QUEUES["desktop_response"]
PET_CHECK_QUEUE = _QUEUES["pet_check"]
PET_TTS_QUEUE = _QUEUES["pet_tts"]
QUEUE_SOURCES = CONTRACT["queue_sources"]
PET_RESPONSE_KEY_PREFIX = _KEY_PREFIXES["pet_response"]
PET_RESULT_KEY_PREFIX = _KEY_PREFIXES["pet_result"]
PET_STAGE_KEY_PREFIX = _KEY_PREFIXES["pet_stage"]
PET_TTS_KEY_PREFIX = _KEY_PREFIXES["pet_tts"]
PET_SUBMISSION_KEY_PREFIX = _KEY_PREFIXES["pet_submission"]
PET_TTS_REQUESTED_KEY_PREFIX = _KEY_PREFIXES["pet_tts_requested"]
PET_TTS_ERROR_KEY_PREFIX = _KEY_PREFIXES["pet_tts_error"]
MENTION_MAP_KEY_PREFIX = _KEY_PREFIXES["mention_map"]
WORKER_READY_KEY_PREFIX = _KEY_PREFIXES["worker_ready"]
TTS_READY_KEY_PREFIX = _KEY_PREFIXES["tts_ready"]
TTS_ERROR_KEY_PREFIX = _KEY_PREFIXES["tts_error"]
DISCORD_HEARTBEAT_KEY_PREFIX = _KEY_PREFIXES["discord_heartbeat"]
REQUEST_STAGE_KEY_PREFIX = _KEY_PREFIXES["request_stage"]
REQUEST_CANCEL_KEY_PREFIX = _KEY_PREFIXES["request_cancel"]
REQUEST_HISTORY_KEY_PREFIX = _KEY_PREFIXES["request_history"]
REQUEST_HISTORY_INDEX_KEY_PREFIX = _KEY_PREFIXES["request_history_index"]
REQUEST_CALLER_KEY_PREFIX = _KEY_PREFIXES["request_caller"]
REQUEST_EVENT_KEY_PREFIX = _KEY_PREFIXES["request_event"]
REQUEST_EVENT_SEQ_KEY_PREFIX = _KEY_PREFIXES["request_event_seq"]
CLIENT_RATE_KEY_PREFIX = _KEY_PREFIXES["client_rate"]
IMAGE_JOB_KEY_PREFIX = _KEY_PREFIXES["image_job"]
IMAGE_JOB_QUEUE_KEY = _KEY_PREFIXES["image_job_queue"]
IMAGE_JOB_SEQ_KEY = _KEY_PREFIXES["image_job_seq"]
IMAGE_JOB_QUOTA_PREFIX = _KEY_PREFIXES["image_job_quota"]
IMAGE_JOB_HISTORY_PREFIX = _KEY_PREFIXES["image_job_history"]
IMAGE_JOB_DURATION_KEY = _KEY_PREFIXES["image_job_duration"]
ATTACHMENT_KEY_PREFIX = _KEY_PREFIXES["attachment"]
MEDIA_KEY_PREFIX = _KEY_PREFIXES["media"]
AVATAR_STATE_KEY = _KEYS["avatar_state"]

# Effective retention values: environment override > shared contract default.
RESPONSE_TTL_S = env_positive_int("RESPONSE_TTL_S", _LIMITS["response_ttl_s"])
PET_TTS_TTL_S = env_positive_int("PET_TTS_TTL_S", _LIMITS["pet_tts_ttl_s"])
PET_TTS_ERROR_TTL_S = env_positive_int(
    "PET_TTS_ERROR_TTL_S", _LIMITS["pet_tts_error_ttl_s"]
)
REQUEST_STAGE_TTL_S = env_positive_int(
    "REQUEST_STAGE_TTL_S", _LIMITS["request_stage_ttl_s"]
)
REQUEST_CANCEL_TTL_S = env_positive_int(
    "REQUEST_CANCEL_TTL_S", _LIMITS["request_cancel_ttl_s"]
)
REQUEST_HISTORY_TTL_S = env_positive_int(
    "REQUEST_HISTORY_TTL_S", _LIMITS["request_history_ttl_s"]
)
REQUEST_HISTORY_MAX = env_positive_int(
    "REQUEST_HISTORY_MAX", _LIMITS["request_history_max"]
)
MEDIA_MAX_BYTES = env_positive_int("MEDIA_MAX_BYTES", _LIMITS["media_max_bytes"])
MEDIA_MAX_DIMENSION = env_positive_int(
    "MEDIA_MAX_DIMENSION", _LIMITS["media_max_dimension"]
)
MEDIA_MAX_REQUEST_ATTACHMENTS = env_positive_int(
    "MEDIA_MAX_REQUEST_ATTACHMENTS", _LIMITS["media_max_request_attachments"]
)
MEDIA_ATTACHMENT_TTL_S = env_positive_int(
    "MEDIA_ATTACHMENT_TTL_S", _LIMITS["media_attachment_ttl_s"]
)
MEDIA_ATTACHMENT_MAX_PER_CALLER = env_positive_int(
    "MEDIA_ATTACHMENT_MAX_PER_CALLER",
    _LIMITS["media_attachment_max_per_caller"],
)
MEDIA_OUTPUT_TTL_S = env_positive_int(
    "MEDIA_OUTPUT_TTL_S", _LIMITS["media_output_ttl_s"]
)
_MEDIA_CONFIG = CONTRACT.get("media") or {}
MEDIA_MIME_TYPES = tuple(str(item) for item in (_MEDIA_CONFIG.get("mime_types") or ()))
MEDIA_KINDS = tuple(str(item) for item in (_MEDIA_CONFIG.get("kinds") or ("image",)))
MEDIA_VISION = bool(_MEDIA_CONFIG.get("vision", False))
MEDIA_ENDPOINTS = dict(_MEDIA_CONFIG.get("endpoints") or {})
REQUEST_EVENT_MAX = env_positive_int(
    "REQUEST_EVENT_MAX", _LIMITS["request_event_max"]
)
REQUEST_EVENT_TTL_S = env_positive_int(
    "REQUEST_EVENT_TTL_S", _LIMITS["request_event_ttl_s"]
)
TTS_READY_TTL_S = _LIMITS["tts_ready_ttl_s"]
TTS_ERROR_TTL_S = _LIMITS["tts_error_ttl_s"]
WORKER_READY_TTL_S = _LIMITS["worker_ready_ttl_s"]
QUEUE_LIMIT = _LIMITS["queue_limit"]
QUEUE_LIMITS = CONTRACT["queue_limits"]
PROMPT_MAX_CHARS = _LIMITS["prompt_max_chars"]
RESPONSE_JOB_DEADLINE_S = _LIMITS["response_job_deadline_s"]
CLIENT_RESPONSE_WAIT_MAX_S = _LIMITS["client_response_wait_max_s"]

# TTS Voice Settings
# Backend selection: registry key in bot/tts (PROVIDER_CLASSES). Unknown names
# fail loudly with the available list when the first consumer calls
# get_provider().
TTS_PROVIDER = os.getenv("TTS_PROVIDER", "kokoro")
TTS_VOICE = os.getenv("TTS_VOICE", "am_adam")
TTS_VOICE_NICOLE = os.getenv("TTS_VOICE_NICOLE", "af_nicole")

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
