import copy
import importlib.util
import json
import os
from pathlib import Path

import pytest

import contract as shared_contract
import main

REPO_ROOT = Path(__file__).resolve().parents[2]
SHARED_PATH = REPO_ROOT / "shared" / "contract.json"


def _load_client_contract():
    path = REPO_ROOT / "client" / "bot" / "contract.py"
    spec = importlib.util.spec_from_file_location("client_contract_for_api_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_both_stacks_load_the_same_shared_contract():
    client_contract = _load_client_contract()
    raw = json.loads(SHARED_PATH.read_text(encoding="utf-8"))
    assert shared_contract.CONTRACT_PATH == client_contract.CONTRACT_PATH == SHARED_PATH
    assert shared_contract.CONTRACT == client_contract.CONTRACT == raw
    assert shared_contract.validate_contract(copy.deepcopy(raw)) == raw


def test_api_constants_come_from_the_contract():
    data = shared_contract.CONTRACT
    assert main.RESPONSE_QUEUE == data["queues"]["response"] == "response_queue"
    assert main.ANDROID_RESPONSE_QUEUE == data["queues"]["android_response"]
    assert main.ANDROID_RESPONSE_QUEUE == "response_android_queue"
    assert main.DESKTOP_RESPONSE_QUEUE == data["queues"]["desktop_response"]
    assert main.DESKTOP_RESPONSE_QUEUE == "response_desktop_queue"
    assert main.PET_CHECK_QUEUE == data["queues"]["pet_check"] == "pet_check_queue"
    assert main.PET_TTS_QUEUE == data["queues"]["pet_tts"] == "pet_tts_queue"
    assert main._QUEUE_SOURCES == data["queue_sources"]
    assert main.PET_CHECKS == set(shared_contract.PET_CHECK_IDS)
    assert main.PET_CHECKS == {"gpu load", "service health"}
    assert main.RESPONSE_KEY_PREFIX == data["key_prefixes"]["response"]
    assert main.PET_RESPONSE_KEY_PREFIX == data["key_prefixes"]["pet_response"]
    assert main.PET_RESULT_KEY_PREFIX == data["key_prefixes"]["pet_result"]
    assert main.PET_STAGE_KEY_PREFIX == data["key_prefixes"]["pet_stage"]
    assert main.PET_TTS_KEY_PREFIX == data["key_prefixes"]["pet_tts"]
    assert main.PET_SUBMISSION_KEY_PREFIX == data["key_prefixes"]["pet_submission"]
    assert main.PET_TTS_REQUESTED_KEY_PREFIX == data["key_prefixes"]["pet_tts_requested"]
    assert main.PET_TTS_ERROR_KEY_PREFIX == data["key_prefixes"]["pet_tts_error"]
    assert main.WORKER_READY_KEY_PREFIX == data["key_prefixes"]["worker_ready"]
    assert main.REQUEST_HISTORY_KEY_PREFIX == data["key_prefixes"]["request_history"]
    assert main.REQUEST_HISTORY_INDEX_KEY == (
        f"{data['key_prefixes']['request_history_index']}:recent"
    )
    assert main.REQUEST_CALLER_KEY_PREFIX == data["key_prefixes"]["request_caller"]
    assert main.CLIENT_RATE_KEY_PREFIX == data["key_prefixes"]["client_rate"]
    assert main.ATTACHMENT_KEY_PREFIX == data["key_prefixes"]["attachment"]
    assert main.MEDIA_KEY_PREFIX == data["key_prefixes"]["media"]
    assert main.AVATAR_STATE_KEY == data["keys"]["avatar_state"]
    assert main._SUBMISSION_TTL_S == data["limits"]["submission_ttl_s"]
    assert main._QUEUE_LIMIT == data["limits"]["queue_limit"]
    assert main._MAX_PROMPT_CHARS == data["limits"]["prompt_max_chars"]
    assert main._MAX_QUERY_BODY_BYTES == data["limits"]["query_body_max_bytes"]
    assert main._MAX_FOLLOWUP_QUESTION_CHARS == data["limits"]["followup_question_max_chars"]
    assert main._MAX_FOLLOWUP_ANSWER_CHARS == data["limits"]["followup_answer_max_chars"]
    assert main._PET_TTS_RETRY_COOLDOWN_S == data["limits"]["pet_tts_retry_cooldown_s"]
    assert main._RESPONSE_JOB_DEADLINE_S == data["limits"]["response_job_deadline_s"]
    assert main._WORKER_READY_TTL_S == data["limits"]["worker_ready_ttl_s"]
    assert main._RESPONSE_TTL_S == int(
        os.getenv("RESPONSE_TTL_S", str(data["limits"]["response_ttl_s"]))
    )
    assert main._REQUEST_STAGE_TTL_S == int(
        os.getenv("REQUEST_STAGE_TTL_S", str(data["limits"]["request_stage_ttl_s"]))
    )
    assert main._REQUEST_CANCEL_TTL_S == int(
        os.getenv("REQUEST_CANCEL_TTL_S", str(data["limits"]["request_cancel_ttl_s"]))
    )
    assert main._PET_TTS_TTL_S == int(
        os.getenv("PET_TTS_TTL_S", str(data["limits"]["pet_tts_ttl_s"]))
    )
    assert main._REQUEST_HISTORY_TTL_S == int(
        os.getenv(
            "REQUEST_HISTORY_TTL_S", str(data["limits"]["request_history_ttl_s"])
        )
    )
    assert main._REQUEST_HISTORY_MAX == int(
        os.getenv("REQUEST_HISTORY_MAX", str(data["limits"]["request_history_max"]))
    )
    assert main._REQUEST_HISTORY_LIST_LIMIT_MAX == data["limits"][
        "request_history_list_limit_max"
    ]
    assert main._CLIENT_RATE_LIMIT_PER_MINUTE == int(
        os.getenv(
            "CLIENT_RATE_LIMIT_PER_MINUTE",
            str(data["limits"]["client_rate_limit_per_minute"]),
        )
    )
    assert main._CLIENT_QUEUE_LIMIT == int(
        os.getenv(
            "CLIENT_QUEUE_LIMIT", str(data["limits"]["client_queue_limit"])
        )
    )
    assert main._ADMISSION_RETRY_AFTER_MIN_S == int(
        os.getenv(
            "ADMISSION_RETRY_AFTER_MIN_S",
            str(data["limits"]["admission_retry_after_min_s"]),
        )
    )
    assert main._ADMISSION_RETRY_AFTER_MAX_S == max(
        main._ADMISSION_RETRY_AFTER_MIN_S,
        int(
            os.getenv(
                "ADMISSION_RETRY_AFTER_MAX_S",
                str(data["limits"]["admission_retry_after_max_s"]),
            )
        ),
    )
    assert main._REQUEST_ID.pattern == data["patterns"]["request_id"]
    assert main._IDEMPOTENCY_KEY.pattern == data["patterns"]["idempotency_key"]
    assert main._ID_PATTERN == f"^{data['patterns']['id']}$"
    assert main._MEDIA_ID_PATTERN == f"^{data['patterns']['media_id']}$"
    assert main._MEDIA_MAX_BYTES == int(
        os.getenv("MEDIA_MAX_BYTES", str(data["limits"]["media_max_bytes"]))
    )
    assert main._MEDIA_MAX_DIMENSION == int(
        os.getenv("MEDIA_MAX_DIMENSION", str(data["limits"]["media_max_dimension"]))
    )
    assert main._MEDIA_MAX_REQUEST_ATTACHMENTS == int(
        os.getenv(
            "MEDIA_MAX_REQUEST_ATTACHMENTS",
            str(data["limits"]["media_max_request_attachments"]),
        )
    )
    assert main._MEDIA_ATTACHMENT_TTL_S == int(
        os.getenv(
            "MEDIA_ATTACHMENT_TTL_S", str(data["limits"]["media_attachment_ttl_s"])
        )
    )
    assert main._MEDIA_ATTACHMENT_MAX_PER_CALLER == int(
        os.getenv(
            "MEDIA_ATTACHMENT_MAX_PER_CALLER",
            str(data["limits"]["media_attachment_max_per_caller"]),
        )
    )
    assert main._MEDIA_OUTPUT_TTL_S == int(
        os.getenv("MEDIA_OUTPUT_TTL_S", str(data["limits"]["media_output_ttl_s"]))
    )
    assert main._MEDIA_MIME_TYPES == tuple(data["media"]["mime_types"])
    assert data["media"]["vision"] is False
    assert f"'{data['key_prefixes']['pet_stage']}:'" in main._QUEUE_IDEMPOTENT_QUERY
    assert f"'{data['key_prefixes']['pet_result']}:'" in main._QUEUE_IDEMPOTENT_QUERY
    pet_tts_ttl = main._PET_TTS_TTL_S
    assert f"{pet_tts_ttl} - {data['limits']['pet_tts_retry_cooldown_s']}" in main._REQUEST_SPEECH
    assert main._HEALTH_CONFIG == data["health"]


def test_api_has_no_stale_literal_contract_duplicates():
    source = (REPO_ROOT / "api" / "main.py").read_text(encoding="utf-8")
    for stale in (
        'RESPONSE_QUEUE = "response_queue"',
        'PET_CHECK_QUEUE = "pet_check_queue"',
        'RESPONSE_KEY_PREFIX = "response"',
        'PET_RESPONSE_KEY_PREFIX = "pet_response"',
        'PET_CHECKS = {"gpu load", "service health"}',
        '_QUEUE_LIMIT = 8',
        '_MAX_PROMPT_CHARS = 4000',
        '_MAX_QUERY_BODY_BYTES = 128 * 1024',
    ):
        assert stale not in source, stale


@pytest.mark.parametrize(
    "value",
    ["a", "A_b-9", "x" * 128, "client-request_7"],
)
def test_request_id_validator_accepts_contract_values(value):
    assert shared_contract.is_valid_request_id(value)


@pytest.mark.parametrize(
    "value",
    ["", " ", "bad/value", "bad char", "x" * 129, "line\nbreak", 42, None],
)
def test_request_id_validator_rejects_invalid_values(value):
    assert not shared_contract.is_valid_request_id(value)


@pytest.mark.parametrize("validator", [
    shared_contract.is_valid_id,
    shared_contract.is_valid_session_id,
    shared_contract.is_valid_idempotency_key,
    shared_contract.is_valid_media_id,
    shared_contract.is_valid_attachment_id,
])
def test_shared_id_validators_match_contract_pattern(validator):
    for value in ("a", "A_b-9", "x" * 128):
        assert validator(value)
    for value in ("", "bad char", "bad/slash", "a.b", "x" * 129, 42, None):
        assert not validator(value)


def test_shared_prompt_validator_enforces_limits():
    data = shared_contract.CONTRACT
    limit = data["limits"]["prompt_max_chars"]
    assert shared_contract.is_valid_prompt("hi")
    assert shared_contract.is_valid_prompt("x" * limit)
    for value in ("", "   ", "x" * (limit + 1), 42, None):
        assert not shared_contract.is_valid_prompt(value)


def test_contract_validation_rejects_inconsistent_limits():
    bad = copy.deepcopy(shared_contract.CONTRACT)
    bad["payloads"]["process_query"]["prompt"]["max_chars"] = 1
    with pytest.raises(ValueError, match="prompt_max_chars"):
        shared_contract.validate_contract(bad)

    bad = copy.deepcopy(shared_contract.CONTRACT)
    bad["health"]["required_workers"] = ["missing_queue"]
    with pytest.raises(ValueError, match="unknown queues"):
        shared_contract.validate_contract(bad)

    bad = copy.deepcopy(shared_contract.CONTRACT)
    bad["queue_sources"]["desktop"] = "missing_queue"
    with pytest.raises(ValueError, match="queue_sources.desktop"):
        shared_contract.validate_contract(bad)

    bad = copy.deepcopy(shared_contract.CONTRACT)
    bad["media"]["mime_types"] = []
    with pytest.raises(ValueError, match="media.mime_types"):
        shared_contract.validate_contract(bad)

    bad = copy.deepcopy(shared_contract.CONTRACT)
    bad["payloads"]["process_query"]["attachments"]["max_count"] = 99
    with pytest.raises(ValueError, match="media_max_request_attachments"):
        shared_contract.validate_contract(bad)

    bad = copy.deepcopy(shared_contract.CONTRACT)
    bad["health"]["required_workers"] = [
        queue for queue in bad["health"]["required_workers"]
        if queue != bad["queue_sources"]["quick"]
    ]
    with pytest.raises(ValueError, match="source queues"):
        shared_contract.validate_contract(bad)
