"""Load and validate the shared cross-component contract for the bot/client."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
CONTRACT_PATH = REPO_ROOT / "shared" / "contract.json"

_REQUIRED_PAYLOAD_KEYS = ("process_query", "queued_task", "idempotency_key", "request_id")
_REQUIRED_HEALTH_KEYS = (
    "required_workers",
    "worker_queues",
    "queues",
    "dead_letter_queues",
    "tts_providers",
    "discord_bots",
)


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
    _require_string_map(data, "key_prefixes")
    _require_string_map(data, "keys")
    patterns = _require_string_map(data, "patterns")
    limits = _require_int_map(data, "limits")
    queue_limits = _require_int_map(data, "queue_limits")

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
    context = process_query.get("context", {}).get("fields", {})
    if context.get("question", {}).get("max_chars") != limits["followup_question_max_chars"]:
        raise ValueError("contract follow-up question limit mismatch")
    if context.get("answer", {}).get("max_chars") != limits["followup_answer_max_chars"]:
        raise ValueError("contract follow-up answer limit mismatch")
    if process_query.get("session_id", {}).get("pattern") != "id":
        raise ValueError("contract session_id must use the shared id pattern")
    queued_task = payloads["queued_task"]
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
    for name in ("idempotency_key", "request_id"):
        pattern_name = payloads[name].get("pattern")
        if pattern_name not in patterns:
            raise ValueError(f"contract.payloads.{name}.pattern is unknown")

    health = data.get("health")
    if not isinstance(health, dict):
        raise ValueError("contract.health must be an object")
    for name in _REQUIRED_HEALTH_KEYS:
        if name not in health:
            raise ValueError(f"contract.health.{name} is required")
    known_queues = set(queues.values())
    for name in ("required_workers", "worker_queues", "queues", "dead_letter_queues"):
        values = _require_string_list(health[name], f"health.{name}")
        unknown = [value for value in values if value not in known_queues]
        if unknown:
            raise ValueError(f"contract.health.{name} references unknown queues: {unknown}")
    if not set(health["required_workers"]) <= set(health["worker_queues"]):
        raise ValueError("contract.health.required_workers must be a subset of worker_queues")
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
PET_CHECKS = CONTRACT["pet_checks"]
PET_CHECK_IDS = tuple(check["id"] for check in PET_CHECKS)

REQUEST_ID_RE = re.compile(PATTERNS["request_id"])
ID_RE = re.compile(PATTERNS["id"])
SESSION_ID_RE = re.compile(PATTERNS["session_id"])
IDEMPOTENCY_KEY_RE = re.compile(PATTERNS["idempotency_key"])


def is_valid_request_id(value: Any) -> bool:
    return isinstance(value, str) and bool(REQUEST_ID_RE.fullmatch(value))


def is_valid_id(value: Any) -> bool:
    return isinstance(value, str) and bool(ID_RE.fullmatch(value))


def is_valid_session_id(value: Any) -> bool:
    return isinstance(value, str) and bool(SESSION_ID_RE.fullmatch(value))


def is_valid_idempotency_key(value: Any) -> bool:
    return isinstance(value, str) and bool(IDEMPOTENCY_KEY_RE.fullmatch(value))


def is_valid_prompt(value: Any) -> bool:
    prompt = CONTRACT["payloads"]["process_query"]["prompt"]
    return (
        isinstance(value, str)
        and len(value) >= prompt["min_chars"]
        and len(value) <= prompt["max_chars"]
        and bool(value.strip())
    )
