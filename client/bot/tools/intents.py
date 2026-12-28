"""Cheap regex routing for the pet response worker: which user messages should
bypass the normal chat path and run through the LM Studio tool path instead.
Deliberately conservative — a missed match just falls back to the normal chat
flow, while a false positive yanks a normal conversation onto the tool model."""

import re

# Service / host status
_SERVICE_PATTERNS = [
    r"\bdocker\b",
    r"\bcontainers?\b",
    r"\bryzen\b",
    r"\bymir\b",
    r"\buptime\b",
    r"how (are|is) (my|the) (services?|containers?|stack|servers?|hosts?)\b",
    r"(services?|containers?|stack) (doing|status|health)",
    r"what('s| is) (running|up) on\b",
    r"^is (my |the )?(services?|servers?|host|stack|container) .*(up|running)",
]

# Date / time questions (get_current_datetime tool)
_DATETIME_PATTERNS = [
    r"what (day|month|year|date) (is it|is today|do we have)",
    r"what time is it",
    r"what('s| is) the (date|time|day)\b",
    r"today'?s date",
    r"current (date|time|month)",
    r"\bwhat month (is it|are we)\b",
]

# Weather (get_current_weather / get_weather_forecast tools)
_WEATHER_PATTERNS = [
    r"\bweather\b",
    r"\bforecast\b",
    r"how (cold|hot|warm) is it",
    r"temperature (outside|today|right now)",
    r"raining",
    r"(will it|is it going to) (rain|snow)",
    r"(rain|snow) (tomorrow|this week|next \w+)",
    r"next \d+ days?",
]

# Disk space (get_disk_usage tool)
_DISK_PATTERNS = [
    r"\bdisk (usage|space|health)\b",
    r"how much (free|disk|storage) space",
    r"\bstorage\b",
]

# Tailscale peers (get_tailscale_status tool)
_TAILSCALE_PATTERNS = [
    r"\btailscale\b",
    r"\btailnet\b",
]

# Certificates (get_ssl_expiry tool)
_SSL_PATTERNS = [
    r"\bssl\b",
    r"\btls\b",
    r"certificates?.*(expir|renew|valid|days)",
    r"how (many|long).*(days|until).*cert",
    r"days left on\b.*cert",
]

# Container logs (get_container_logs tool)
_LOGS_PATTERNS = [
    r"\blogs?\b",
    r"why did .* (crash|die|stop|fail)",
    r"what happened to .*",
]

# Memory / load (get_memory_and_load tool)
_MEMORY_PATTERNS = [
    r"\b(ram|memory usage|load average|load)\b",
    r"how much (ram|memory)",
]

# GPU (get_gpu_status tool)
_GPU_PATTERNS = [
    r"\bgpu\b",
    r"graphics card",
    r"\bvram\b",
]

# Failed units (get_failed_services tool)
_FAILED_PATTERNS = [
    r"failed (services|units)",
    r"failing (services|units)",
    r"systemd.*(failed|failing)",
    r"which (services|units) (are )?failing",
]

# Service health probe (get_service_health tool)
_HEALTH_PATTERNS = [
    r"is .*(up|down|online|reachable)\?",
    r"health (check|of) ",
    r"check (the )?(url|link|website|site|endpoint|service)",
]

# Reminders (create_reminder / list_reminders / cancel_reminder tools)
_REMINDER_PATTERNS = [
    r"\bremind me\b",
    r"\b(?:set|create|add|make)\s+(?:me\s+)?(?:a\s+|an\s+|my\s+)?reminder\b",
    r"\b(?:cancel|delete|remove)\s+(?:a\s+|an\s+|my\s+)?reminder\b",
    r"\breminders?\b",
]

# Personal notes (add_note / list_notes / search_notes / delete_note tools)
_NOTE_PATTERNS = [
    r"^\s*(?:note|notes)\b(?!\s+that\b)",
    r"\b(?:add|save|create|write|make|new|update|edit|delete|remove|show|list"
    r"|search|find|view|open|read|get)\b.*\bnotes?\b",
    r"\b(?:my|the|a|an|new)\s+notes?\b",
    r"\bnotes?\s+(?:list|add|show|search|delete|remove|about|on|for)\b",
]

# Checklists / to-do lists (create_checklist / add_checklist_item / ... tools)
_CHECKLIST_PATTERNS = [
    r"\bchecklists?\b",
    r"^\s*lists?\s*$",
    r"\bto-?do\s+list\b",
    r"\btask\s+list\b",
    r"\b(?:shopping|grocery)\s+list\b",
    r"\b(?:my|the)\s+(?:shopping|grocery|to-?do|task)\s+list\b",
]

# Web search (web_search tool) -- explicit online search requests only.
_WEB_SEARCH_PATTERNS = [
    r"^\s*(?:web\s+)?search\b",
    r"\b(?:search|look\s+up|find|check)\b.{0,40}\b(?:online|on\s+the\s+web|the\s+web|internet|google)\b",
    r"\bsearch\s+(?:for\s+)?(?:news|information|info)\b",
]

# Knowledge base / RAG (knowledge_search tool) -- conservative explicit cues.
_RAG_PATTERNS = [
    r"\b(?:knowledge\s*base|knowledgebase|vector\s*(?:db|database|store)|chroma(?:db)?|\brag\b)\b",
    r"\b(?:search|query|check)\s+(?:the\s+|your\s+)?(?:knowledge\s+base|docs|documents|documentation|archive)\b",
    r"\bwhat\s+do\s+(?:we|you)\s+know\s+about\b",
    r"\baccording\s+to\s+(?:the\s+)?(?:knowledge\s+base|docs|documents)\b",
]

# Translation (translate_text tool).
_TRANSLATE_PATTERNS = [
    r"\btranslate\b",
    r"\btranslation\s+(?:of|from|to)\b",
    r"\b(?:english|marathi)\s+(?:to|into)\s+(?:english|marathi)\b",
]

# Image generation (generate_image tool) -- explicit image creation requests.
_IMAGE_PATTERNS = [
    r"\b(?:generate|create|draw|make|paint|render|produce)\b.{0,30}\b(?:an?\s+)?(?:image|picture|photo|drawing|illustration|artwork)\b",
    r"\bdraw\s+me\b",
    r"\bimage\s+generation\b",
    r"\bgenerate\s+(?:me\s+)?(?:an?\s+)?(?:image|picture|photo)\b",
]

_COMPILED = (
    [re.compile(p, re.IGNORECASE) for p in _SERVICE_PATTERNS]
    + [re.compile(p, re.IGNORECASE) for p in _DATETIME_PATTERNS]
    + [re.compile(p, re.IGNORECASE) for p in _WEATHER_PATTERNS]
    + [re.compile(p, re.IGNORECASE) for p in _DISK_PATTERNS]
    + [re.compile(p, re.IGNORECASE) for p in _TAILSCALE_PATTERNS]
    + [re.compile(p, re.IGNORECASE) for p in _SSL_PATTERNS]
    + [re.compile(p, re.IGNORECASE) for p in _LOGS_PATTERNS]
    + [re.compile(p, re.IGNORECASE) for p in _MEMORY_PATTERNS]
    + [re.compile(p, re.IGNORECASE) for p in _GPU_PATTERNS]
    + [re.compile(p, re.IGNORECASE) for p in _FAILED_PATTERNS]
    + [re.compile(p, re.IGNORECASE) for p in _HEALTH_PATTERNS]
    + [re.compile(p, re.IGNORECASE) for p in _REMINDER_PATTERNS]
    + [re.compile(p, re.IGNORECASE) for p in _NOTE_PATTERNS]
    + [re.compile(p, re.IGNORECASE) for p in _CHECKLIST_PATTERNS]
    + [re.compile(p, re.IGNORECASE) for p in _WEB_SEARCH_PATTERNS]
    + [re.compile(p, re.IGNORECASE) for p in _RAG_PATTERNS]
    + [re.compile(p, re.IGNORECASE) for p in _TRANSLATE_PATTERNS]
    + [re.compile(p, re.IGNORECASE) for p in _IMAGE_PATTERNS]
)


def uses_tools(message: str) -> bool:
    """True when a message looks like a tool question (services, date/time)."""
    return any(p.search(message) for p in _COMPILED)
