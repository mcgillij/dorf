"""Load and validate the shared cross-component contract for the bot/client."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
CONTRACT_PATH = REPO_ROOT / "shared" / "contract.json"

_LANGUAGE_CODE_RE = re.compile(r"^(?:auto|[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})?)$")

_REQUIRED_PAYLOAD_KEYS = ("process_query", "queued_task", "idempotency_key", "request_id")
_REQUIRED_HEALTH_KEYS = (
    "required_workers",
    "worker_queues",
    "queues",
    "dead_letter_queues",
    "tts_providers",
    "discord_bots",
)
_REQUIRED_QUEUE_SOURCES = ("discord", "android", "desktop", "quick")


def _require_string_map(data: dict, name: str) -> dict[str, str]:
    value = data.get(name)
    if not isinstance(value, dict) or not value:
        raise ValueError(f"contract.{name} must be a non-empty object")
    for key, item in value.items():
        if not isinstance(key, str) or not isinstance(item, str) or not item:
            raise ValueError(f"contract.{name}.{key} must be a non-empty string")
    return value


def _require_int_map(data: dict, name: str) -> dict[str, int]:
    value = data.get(name)
    if not isinstance(value, dict) or not value:
        raise ValueError(f"contract.{name} must be a non-empty object")
    for key, item in value.items():
        if not isinstance(key, str) or not isinstance(item, int) or isinstance(item, bool):
            raise ValueError(f"contract.{name}.{key} must be an integer")
    return value


def _require_string_list(value: Any, name: str) -> list[str]:
    if not isinstance(value, list) or not value:
        raise ValueError(f"contract.{name} must be a non-empty list")
    if not all(isinstance(item, str) and item for item in value):
        raise ValueError(f"contract.{name} must contain non-empty strings")
    if len(set(value)) != len(value):
        raise ValueError(f"contract.{name} must not contain duplicates")
    return value


def validate_contract(data: Any) -> dict:
    """Validate the contract shape and the cross-references the loaders rely on."""
    if not isinstance(data, dict):
        raise ValueError("contract must be a JSON object")
    if data.get("schema_version") != 1:
        raise ValueError("unsupported contract schema_version")

    queues = _require_string_map(data, "queues")
    key_prefixes = _require_string_map(data, "key_prefixes")
    _require_string_map(data, "keys")
    patterns = _require_string_map(data, "patterns")
    limits = _require_int_map(data, "limits")
    queue_limits = _require_int_map(data, "queue_limits")
    for prefix in ("attachment", "media"):
        if prefix not in key_prefixes:
            raise ValueError(f"contract.key_prefixes.{prefix} is required")
    if "media_id" not in patterns:
        raise ValueError("contract.patterns.media_id is required")

    for name, value in limits.items():
        if value <= 0:
            raise ValueError(f"contract.limits.{name} must be a positive integer")
    for name, value in queue_limits.items():
        if value <= 0:
            raise ValueError(f"contract.queue_limits.{name} must be a positive integer")
        if name not in queues.values():
            raise ValueError(f"contract.queue_limits.{name} is not a declared queue")

    for name, pattern in patterns.items():
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ValueError(f"contract.patterns.{name} is not a valid regex") from exc

    languages = data.get("languages")
    if not isinstance(languages, dict):
        raise ValueError("contract.languages must be an object")
    catalog = languages.get("catalog")
    if not isinstance(catalog, list) or not catalog:
        raise ValueError("contract.languages.catalog must be a non-empty list")
    seen_codes = set()
    for index, entry in enumerate(catalog):
        if not isinstance(entry, dict):
            raise ValueError(f"contract.languages.catalog[{index}] must be an object")
        code = entry.get("code")
        label = entry.get("label")
        if not isinstance(code, str) or not _LANGUAGE_CODE_RE.fullmatch(code):
            raise ValueError(f"contract.languages.catalog[{index}].code is invalid")
        if not isinstance(label, str) or not label.strip():
            raise ValueError(f"contract.languages.catalog[{index}].label is required")
        if code.casefold() in seen_codes:
            raise ValueError("contract.languages.catalog codes must be unique")
        seen_codes.add(code.casefold())
    default_language = languages.get("default")
    if not isinstance(default_language, str) or default_language.casefold() not in seen_codes:
        raise ValueError("contract.languages.default must be in the catalog")

    pet_checks = data.get("pet_checks")
    if not isinstance(pet_checks, list) or not pet_checks:
        raise ValueError("contract.pet_checks must be a non-empty list")
    seen_ids, seen_stages = set(), set()
    for index, check in enumerate(pet_checks):
        if not isinstance(check, dict):
            raise ValueError(f"contract.pet_checks[{index}] must be an object")
        for field in ("id", "label", "stage"):
            if not isinstance(check.get(field), str) or not check[field]:
                raise ValueError(f"contract.pet_checks[{index}].{field} must be a non-empty string")
        if check["id"].casefold() != check["id"]:
            raise ValueError(f"contract.pet_checks[{index}].id must be lowercase")
        if check["id"] in seen_ids or check["stage"] in seen_stages:
            raise ValueError("contract.pet_checks ids and stages must be unique")
        seen_ids.add(check["id"])
        seen_stages.add(check["stage"])

    payloads = data.get("payloads")
    if not isinstance(payloads, dict):
        raise ValueError("contract.payloads must be an object")
    for name in _REQUIRED_PAYLOAD_KEYS:
        if not isinstance(payloads.get(name), dict):
            raise ValueError(f"contract.payloads.{name} must be an object")
    process_query = payloads["process_query"]
    prompt = process_query.get("prompt", {})
    if prompt.get("max_chars") != limits["prompt_max_chars"]:
        raise ValueError("contract prompt_max_chars does not match process_query prompt limit")
    if prompt.get("min_chars") != 1 or prompt.get("not_blank") is not True:
        raise ValueError("contract process_query.prompt must require non-blank text")
    process_context = process_query.get("context", {})
    context = process_context.get("fields", {})
    if context.get("question", {}).get("max_chars") != limits["followup_question_max_chars"]:
        raise ValueError("contract follow-up question limit mismatch")
    if context.get("answer", {}).get("max_chars") != limits["followup_answer_max_chars"]:
        raise ValueError("contract follow-up answer limit mismatch")
    supported_clients = _require_string_list(
        process_context.get("supported_clients"), "payloads.process_query.context.supported_clients"
    )
    if "android" not in supported_clients:
        raise ValueError("contract follow-up context must support android")
    if process_query.get("session_id", {}).get("pattern") != "id":
        raise ValueError("contract session_id must use the shared id pattern")
    language_spec = process_query.get("language")
    if not isinstance(language_spec, dict) or language_spec.get("catalog") != "languages":
        raise ValueError("contract process_query.language must reference the language catalog")
    if language_spec.get("default") != default_language:
        raise ValueError("contract process_query.language default mismatch")
    attachments_spec = process_query.get("attachments")
    if not isinstance(attachments_spec, dict):
        raise ValueError("contract.payloads.process_query.attachments must be an object")
    if attachments_spec.get("max_count") != limits["media_max_request_attachments"]:
        raise ValueError("contract media_max_request_attachments mismatch")
    if attachments_spec.get("pattern") != "media_id":
        raise ValueError("contract process_query.attachments must use the media_id pattern")
    if attachments_spec.get("unique") is not True:
        raise ValueError("contract process_query.attachments must be unique")
    queued_task = payloads["queued_task"]
    task_attachments = queued_task.get("attachments")
    if not isinstance(task_attachments, dict):
        raise ValueError("contract.payloads.queued_task.attachments must be an object")
    if task_attachments.get("max_count") != limits["media_max_request_attachments"]:
        raise ValueError("contract queued_task attachments limit mismatch")
    if task_attachments.get("pattern") != "media_id":
        raise ValueError("contract queued_task.attachments must use the media_id pattern")
    _require_string_list(
        task_attachments.get("descriptor_fields"),
        "payloads.queued_task.attachments.descriptor_fields",
    )
    if queued_task.get("message_max_chars") != limits["prompt_max_chars"]:
        raise ValueError("contract queued_task message limit mismatch")
    if queued_task.get("deadline_seconds") != limits["response_job_deadline_s"]:
        raise ValueError("contract queued_task deadline mismatch")
    if queued_task.get("context_fields") != {
        "question": limits["followup_question_max_chars"],
        "answer": limits["followup_answer_max_chars"],
    }:
        raise ValueError("contract queued_task context limits mismatch")
    if queued_task.get("id_pattern") != "id":
        raise ValueError("contract queued_task must use the shared id pattern")
    if queued_task.get("language", {}).get("catalog") != "languages":
        raise ValueError("contract queued_task.language must reference the language catalog")
    for name in ("idempotency_key", "request_id"):
        pattern_name = payloads[name].get("pattern")
        if pattern_name not in patterns:
            raise ValueError(f"contract.payloads.{name}.pattern is unknown")

    media = data.get("media")
    if not isinstance(media, dict):
        raise ValueError("contract.media must be an object")
    mime_types = _require_string_list(media.get("mime_types"), "media.mime_types")
    if any(not re.fullmatch(r"image/[a-z0-9.+-]+", item) for item in mime_types):
        raise ValueError("contract.media.mime_types must be image/* MIME types")
    kinds = _require_string_list(media.get("kinds"), "media.kinds")
    if "image" not in kinds:
        raise ValueError("contract.media.kinds must include image")
    if not isinstance(media.get("vision"), bool):
        raise ValueError("contract.media.vision must be a boolean")
    endpoints = media.get("endpoints")
    if not isinstance(endpoints, dict):
        raise ValueError("contract.media.endpoints must be an object")
    for name in ("upload", "delete", "serve"):
        endpoint = endpoints.get(name)
        if not isinstance(endpoint, str) or not endpoint.startswith("/api/"):
            raise ValueError(f"contract.media.endpoints.{name} must be an /api/ path")
    required_media_limits = (
        "media_max_bytes",
        "media_max_dimension",
        "media_max_request_attachments",
        "media_attachment_ttl_s",
        "media_attachment_max_per_caller",
        "media_output_ttl_s",
    )
    for limit_name in required_media_limits:
        if limit_name not in limits:
            raise ValueError(f"contract.limits.{limit_name} is required")

    health = data.get("health")
    if not isinstance(health, dict):
        raise ValueError("contract.health must be an object")
    for name in _REQUIRED_HEALTH_KEYS:
        if name not in health:
            raise ValueError(f"contract.health.{name} is required")
    known_queues = set(queues.values())
    queue_sources = _require_string_map(data, "queue_sources")
    for source in _REQUIRED_QUEUE_SOURCES:
        if source not in queue_sources:
            raise ValueError(f"contract.queue_sources.{source} is required")
    source_queues = list(queue_sources.values())
    if len(set(source_queues)) != len(source_queues):
        raise ValueError("contract.queue_sources queues must be unique")
    for source, queue_name in queue_sources.items():
        if queue_name not in known_queues:
            raise ValueError(
                f"contract.queue_sources.{source} references unknown queue: {queue_name}"
            )
        if queue_name not in queue_limits:
            raise ValueError(
                f"contract.queue_sources.{source} has no queue_limits entry: {queue_name}"
            )
    for name in ("required_workers", "worker_queues", "queues", "dead_letter_queues"):
        values = _require_string_list(health[name], f"health.{name}")
        unknown = [value for value in values if value not in known_queues]
        if unknown:
            raise ValueError(f"contract.health.{name} references unknown queues: {unknown}")
    if not set(health["required_workers"]) <= set(health["worker_queues"]):
        raise ValueError("contract.health.required_workers must be a subset of worker_queues")
    missing_required = [queue for queue in source_queues if queue not in health["required_workers"]]
    if missing_required:
        raise ValueError(
            f"contract.health.required_workers must include source queues: {missing_required}"
        )
    _require_string_list(health["tts_providers"], "health.tts_providers")
    _require_string_list(health["discord_bots"], "health.discord_bots")

    return data


def load_contract(path: Path = CONTRACT_PATH) -> dict:
    with Path(path).open(encoding="utf-8") as handle:
        return validate_contract(json.load(handle))


CONTRACT = load_contract()

QUEUES = CONTRACT["queues"]
KEY_PREFIXES = CONTRACT["key_prefixes"]
KEYS = CONTRACT["keys"]
PATTERNS = CONTRACT["patterns"]
LIMITS = CONTRACT["limits"]
QUEUE_LIMITS = CONTRACT["queue_limits"]
QUEUE_SOURCES = CONTRACT["queue_sources"]
PET_CHECKS = CONTRACT["pet_checks"]
PET_CHECK_IDS = tuple(check["id"] for check in PET_CHECKS)

LANGUAGE_CATALOG = tuple(CONTRACT["languages"]["catalog"])
LANGUAGE_CODES = tuple(entry["code"] for entry in LANGUAGE_CATALOG)
LANGUAGE_LABELS = {entry["code"]: entry["label"] for entry in LANGUAGE_CATALOG}
DEFAULT_LANGUAGE = CONTRACT["languages"]["default"]
_LANGUAGE_ALIASES = {
    entry["code"].casefold(): entry["code"] for entry in LANGUAGE_CATALOG
}
_LANGUAGE_ALIASES.update({
    "detect": "auto",
    "automatic": "auto",
    "english": "en",
    "american": "en-US",
    "british": "en-GB",
    "marathi": "mr",
    "hindi": "hi",
    "spanish": "es",
    "french": "fr",
    "german": "de",
    "portuguese": "pt",
    "italian": "it",
    "japanese": "ja",
    "chinese": "zh",
    "korean": "ko",
    "arabic": "ar",
    "russian": "ru",
})

REQUEST_ID_RE = re.compile(PATTERNS["request_id"])
ID_RE = re.compile(PATTERNS["id"])
SESSION_ID_RE = re.compile(PATTERNS["session_id"])
IDEMPOTENCY_KEY_RE = re.compile(PATTERNS["idempotency_key"])
MEDIA_ID_RE = re.compile(PATTERNS["media_id"])


def is_valid_request_id(value: Any) -> bool:
    return isinstance(value, str) and bool(REQUEST_ID_RE.fullmatch(value))


def is_valid_id(value: Any) -> bool:
    return isinstance(value, str) and bool(ID_RE.fullmatch(value))


def is_valid_session_id(value: Any) -> bool:
    return isinstance(value, str) and bool(SESSION_ID_RE.fullmatch(value))


def is_valid_idempotency_key(value: Any) -> bool:
    return isinstance(value, str) and bool(IDEMPOTENCY_KEY_RE.fullmatch(value))


def is_valid_media_id(value: Any) -> bool:
    return isinstance(value, str) and bool(MEDIA_ID_RE.fullmatch(value))


def is_valid_attachment_id(value: Any) -> bool:
    return isinstance(value, str) and bool(MEDIA_ID_RE.fullmatch(value))


def is_valid_prompt(value: Any) -> bool:
    prompt = CONTRACT["payloads"]["process_query"]["prompt"]
    return (
        isinstance(value, str)
        and len(value) >= prompt["min_chars"]
        and len(value) <= prompt["max_chars"]
        and bool(value.strip())
    )


def normalize_language(value: Any, *, allow_none: bool = False) -> str | None:
    """Validate and canonicalize a language code from the shared catalog."""
    if value is None:
        if allow_none:
            return None
        raise ValueError("Language is required")
    if not isinstance(value, str):
        raise ValueError("Language must be a string")
    text = value.strip()
    if not text:
        raise ValueError("Language must not be empty")
    if len(text) > 32:
        raise ValueError("Language code is too long")
    normalized = text.replace("_", "-")
    key = normalized.casefold()
    canonical = _LANGUAGE_ALIASES.get(key)
    if canonical is None:
        supported = ", ".join(LANGUAGE_CODES[:8])
        raise ValueError(
            f"Unsupported language '{normalized[:32]}'. Supported: {supported}, ..."
        )
    return canonical


def is_valid_language(value: Any, *, allow_auto: bool = True) -> bool:
    try:
        language = normalize_language(value)
    except ValueError:
        return False
    return allow_auto or language != DEFAULT_LANGUAGE
