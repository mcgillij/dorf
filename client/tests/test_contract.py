import copy
import importlib.util
import json
import os
from pathlib import Path

import pytest

from bot import constants, memory, processing
from bot import contract as client_contract
from bot.tools import pet_cards
from bot.workers import process_response_worker as worker

REPO_ROOT = Path(__file__).resolve().parents[2]
SHARED_PATH = REPO_ROOT / "shared" / "contract.json"


def _load_api_contract():
    path = REPO_ROOT / "api" / "contract.py"
    spec = importlib.util.spec_from_file_location("api_contract_for_client_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_both_stacks_load_the_same_shared_contract():
    api_contract = _load_api_contract()
    raw = json.loads(SHARED_PATH.read_text(encoding="utf-8"))
    assert client_contract.CONTRACT_PATH == api_contract.CONTRACT_PATH == SHARED_PATH
    assert client_contract.CONTRACT == api_contract.CONTRACT == raw
    assert client_contract.validate_contract(copy.deepcopy(raw)) == raw


def test_client_constants_come_from_the_contract():
    data = client_contract.CONTRACT
    queues = data["queues"]
    prefixes = data["key_prefixes"]
    assert constants.DERF_RESPONSE_QUEUE == queues["voice_response"]
    assert constants.DERF_RESPONSE_KEY_PREFIX == queues["derf_response"] == "response_queue"
    assert constants.DERF_SUMMARIZER_QUEUE == queues["summarizer"]
    assert constants.DERF_RESPONSE_KEY == prefixes["response"] == "response"
    assert constants.DERF_AUDIO_QUEUE == queues["audio"]
    assert constants.DERF_PLAYBACK_QUEUE == queues["playback"]
    assert constants.SUMMARIZER_RESPONSE_KEY == prefixes["summarizer"]
    assert constants.NIC_RESPONSE_QUEUE == queues["voice_nic_response"]
    assert constants.NIC_RESPONSE_KEY_PREFIX == queues["nic_response"]
    assert constants.NIC_SUMMARIZER_QUEUE == queues["nic_summarizer"]
    assert constants.NIC_RESPONSE_KEY == prefixes["response_nic"]
    assert constants.NIC_AUDIO_QUEUE == queues["nic_audio"]
    assert constants.NIC_PLAYBACK_QUEUE == queues["nic_playback"]
    assert constants.WHISPER_QUEUE == queues["whisper"]
    assert constants.WHISPER_INFLIGHT_QUEUE == queues["whisper_inflight"]
    assert constants.WHISPER_DEAD_QUEUE == queues["whisper_dead"]
    assert constants.VOICE_RESPONSE_QUEUE == queues["voice_response"]
    assert constants.VOICE_NIC_RESPONSE_QUEUE == queues["voice_nic_response"]
    assert constants.VOICE_RESPONSE_DEAD_QUEUE == queues["voice_response_dead"]
    assert constants.VOICE_SPEECH_DEAD_QUEUE == queues["voice_speech_dead"]
    assert constants.VOICE_CONTROL_DERF_QUEUE == queues["voice_control_derf"]
    assert constants.VOICE_CONTROL_NIC_QUEUE == queues["voice_control_nic"]
    assert constants.VOICE_STOP_KEY_PREFIX == prefixes["voice_stop_before"]
    assert constants.RESPONSE_QUEUE == queues["response"]
    assert constants.ANDROID_RESPONSE_QUEUE == queues["android_response"]
    assert constants.DESKTOP_RESPONSE_QUEUE == queues["desktop_response"]
    assert constants.PET_CHECK_QUEUE == queues["pet_check"]
    assert constants.PET_TTS_QUEUE == queues["pet_tts"]
    assert constants.QUEUE_SOURCES == data["queue_sources"]
    assert constants.PET_RESPONSE_KEY_PREFIX == prefixes["pet_response"]
    assert constants.PET_RESULT_KEY_PREFIX == prefixes["pet_result"]
    assert constants.PET_STAGE_KEY_PREFIX == prefixes["pet_stage"]
    assert constants.PET_TTS_KEY_PREFIX == prefixes["pet_tts"]
    assert constants.PET_SUBMISSION_KEY_PREFIX == prefixes["pet_submission"]
    assert constants.PET_TTS_REQUESTED_KEY_PREFIX == prefixes["pet_tts_requested"]
    assert constants.PET_TTS_ERROR_KEY_PREFIX == prefixes["pet_tts_error"]
    assert constants.REQUEST_STAGE_KEY_PREFIX == prefixes["request_stage"]
    assert constants.REQUEST_CANCEL_KEY_PREFIX == prefixes["request_cancel"]
    assert constants.REQUEST_HISTORY_KEY_PREFIX == prefixes["request_history"]
    assert constants.REQUEST_HISTORY_INDEX_KEY_PREFIX == prefixes["request_history_index"]
    assert constants.REQUEST_CALLER_KEY_PREFIX == prefixes["request_caller"]
    assert constants.CLIENT_RATE_KEY_PREFIX == prefixes["client_rate"]
    assert constants.ATTACHMENT_KEY_PREFIX == prefixes["attachment"]
    assert constants.MEDIA_KEY_PREFIX == prefixes["media"]
    assert constants.MENTION_MAP_KEY_PREFIX == prefixes["mention_map"]
    assert constants.WORKER_READY_KEY_PREFIX == prefixes["worker_ready"]
    assert constants.AVATAR_STATE_KEY == data["keys"]["avatar_state"]
    assert constants.RESPONSE_TTL_S == int(
        os.getenv("RESPONSE_TTL_S", str(data["limits"]["response_ttl_s"]))
    )
    assert constants.PET_TTS_TTL_S == int(
        os.getenv("PET_TTS_TTL_S", str(data["limits"]["pet_tts_ttl_s"]))
    )
    assert constants.REQUEST_STAGE_TTL_S == int(
        os.getenv("REQUEST_STAGE_TTL_S", str(data["limits"]["request_stage_ttl_s"]))
    )
    assert constants.REQUEST_CANCEL_TTL_S == int(
        os.getenv("REQUEST_CANCEL_TTL_S", str(data["limits"]["request_cancel_ttl_s"]))
    )
    assert constants.REQUEST_HISTORY_TTL_S == int(
        os.getenv(
            "REQUEST_HISTORY_TTL_S", str(data["limits"]["request_history_ttl_s"])
        )
    )
    assert constants.REQUEST_HISTORY_MAX == int(
        os.getenv("REQUEST_HISTORY_MAX", str(data["limits"]["request_history_max"]))
    )
    assert constants.WORKER_READY_TTL_S == data["limits"]["worker_ready_ttl_s"]
    assert constants.QUEUE_LIMIT == data["limits"]["queue_limit"]
    assert constants.QUEUE_LIMITS == data["queue_limits"]
    assert constants.PROMPT_MAX_CHARS == data["limits"]["prompt_max_chars"]
    assert constants.CLIENT_RESPONSE_WAIT_MAX_S == data["limits"]["client_response_wait_max_s"]
    assert constants.MEDIA_MAX_BYTES == int(
        os.getenv("MEDIA_MAX_BYTES", str(data["limits"]["media_max_bytes"]))
    )
    assert constants.MEDIA_MAX_DIMENSION == int(
        os.getenv("MEDIA_MAX_DIMENSION", str(data["limits"]["media_max_dimension"]))
    )
    assert constants.MEDIA_MAX_REQUEST_ATTACHMENTS == int(
        os.getenv(
            "MEDIA_MAX_REQUEST_ATTACHMENTS",
            str(data["limits"]["media_max_request_attachments"]),
        )
    )
    assert constants.MEDIA_ATTACHMENT_TTL_S == int(
        os.getenv(
            "MEDIA_ATTACHMENT_TTL_S", str(data["limits"]["media_attachment_ttl_s"])
        )
    )
    assert constants.MEDIA_ATTACHMENT_MAX_PER_CALLER == int(
        os.getenv(
            "MEDIA_ATTACHMENT_MAX_PER_CALLER",
            str(data["limits"]["media_attachment_max_per_caller"]),
        )
    )
    assert constants.MEDIA_OUTPUT_TTL_S == int(
        os.getenv("MEDIA_OUTPUT_TTL_S", str(data["limits"]["media_output_ttl_s"]))
    )
    assert constants.MEDIA_MIME_TYPES == tuple(data["media"]["mime_types"])
    assert constants.MEDIA_VISION is False


def test_processing_uses_contract_queue_limit_and_wait_default():
    limits = client_contract.CONTRACT["limits"]
    assert processing._QUEUE_LIMIT == limits["queue_limit"] == 8
    assert processing.QUEUE_LIMITS == client_contract.CONTRACT["queue_limits"]
    expected_wait = float(
        os.getenv("RESPONSE_WAIT_MAX_S", str(limits["client_response_wait_max_s"]))
    )
    assert processing.RESPONSE_WAIT_MAX_S == expected_wait
    assert str(limits["response_ttl_s"]) in processing._ENQUEUE_RESPONSE


def test_pet_card_checks_are_built_from_contract_registry():
    checks = client_contract.CONTRACT["pet_checks"]
    assert set(pet_cards.CHECKS) == {check["id"] for check in checks}
    assert set(pet_cards.CHECKS) == {"gpu load", "service health"}
    for check in checks:
        stage, function = pet_cards.CHECKS[check["id"]]
        assert stage == check["stage"]
        assert callable(function)
    assert pet_cards.CHECKS["service health"][1] is pet_cards.service_health
    assert pet_cards.CHECKS["gpu load"][1] is pet_cards.gpu_load


def test_worker_defines_the_same_pet_contract_values_for_now():
    data = client_contract.CONTRACT
    assert worker.PET_RESPONSE_KEY_PREFIX == data["key_prefixes"]["pet_response"]
    assert worker.PET_TTS_KEY_PREFIX == data["key_prefixes"]["pet_tts"]
    assert worker.PET_TTS_QUEUE == data["queues"]["pet_tts"]
    assert worker.PET_CHECK_QUEUE == data["queues"]["pet_check"]
    assert worker.ANDROID_RESPONSE_QUEUE == data["queues"]["android_response"]
    assert worker.DESKTOP_RESPONSE_QUEUE == data["queues"]["desktop_response"]
    assert worker.PET_TTS_TTL_S == constants.PET_TTS_TTL_S
    assert worker._RESPONSE_TTL_S == constants.RESPONSE_TTL_S
    assert worker.REQUEST_STAGE_TTL_S == constants.REQUEST_STAGE_TTL_S
    assert worker.REQUEST_CANCEL_TTL_S == constants.REQUEST_CANCEL_TTL_S
    assert worker._WORKER_READY_TTL_S == data["limits"]["worker_ready_ttl_s"]
    assert worker._JOB_ID.pattern == data["patterns"]["id"]


def test_memory_session_pattern_matches_contract():
    pattern = client_contract.CONTRACT["patterns"]["session_id"]
    assert memory.SESSION_ID_PATTERN == f"^{pattern}$"
    for value in ("a", "A_b-9", "x" * 128):
        assert memory.is_valid_session_id(value) == client_contract.is_valid_session_id(value)
    for value in ("", "bad char", "bad/slash", "a.b", "x" * 129, 42, None):
        assert memory.is_valid_session_id(value) == client_contract.is_valid_session_id(value)


@pytest.mark.parametrize("validator, valid, invalid", [
    (
        client_contract.is_valid_request_id,
        ["a", "A_b-9", "client-request_7.1", "x" * 128],
        ["", "bad/value", "bad char", "x" * 129, "line\nbreak", 42, None],
    ),
    (
        client_contract.is_valid_id,
        ["a", "A_b-9", "x" * 128],
        ["", "bad char", "bad/slash", "a.b", "x" * 129, 42, None],
    ),
    (
        client_contract.is_valid_session_id,
        ["a", "A_b-9", "x" * 128],
        ["", "bad char", "bad/slash", "a.b", "x" * 129, 42, None],
    ),
    (
        client_contract.is_valid_idempotency_key,
        ["a", "A_b-9", "x" * 128],
        ["", "bad char", "bad/slash", "a.b", "x" * 129, 42, None],
    ),
    (
        client_contract.is_valid_media_id,
        ["a", "A_b-9", "x" * 128],
        ["", "bad char", "bad/slash", "a.b", "x" * 129, 42, None],
    ),
    (
        client_contract.is_valid_attachment_id,
        ["a", "A_b-9", "x" * 128],
        ["", "bad char", "bad/slash", "a.b", "x" * 129, 42, None],
    ),
])
def test_client_validators_match_contract_patterns(validator, valid, invalid):
    for value in valid:
        assert validator(value), value
    for value in invalid:
        assert not validator(value), value


def test_client_prompt_validator_enforces_limits():
    limit = client_contract.CONTRACT["limits"]["prompt_max_chars"]
    assert client_contract.is_valid_prompt("hi")
    assert client_contract.is_valid_prompt("x" * limit)
    for value in ("", "   ", "x" * (limit + 1), 42, None):
        assert not client_contract.is_valid_prompt(value)


def test_contract_validation_rejects_inconsistent_limits():
    bad = copy.deepcopy(client_contract.CONTRACT)
    bad["queues"]["whisper_dead"] = "wrong_dead_queue"
    with pytest.raises(ValueError, match="unknown queues"):
        client_contract.validate_contract(bad)

    bad = copy.deepcopy(client_contract.CONTRACT)
    bad["media"]["mime_types"] = ["text/plain"]
    with pytest.raises(ValueError, match="media.mime_types"):
        client_contract.validate_contract(bad)

    bad = copy.deepcopy(client_contract.CONTRACT)
    bad["payloads"]["queued_task"]["attachments"]["max_count"] = 99
    with pytest.raises(ValueError, match="queued_task attachments limit"):
        client_contract.validate_contract(bad)

    bad = copy.deepcopy(client_contract.CONTRACT)
    bad["limits"]["queue_limit"] = "eight"
    with pytest.raises(ValueError, match="queue_limit"):
        client_contract.validate_contract(bad)

    bad = copy.deepcopy(client_contract.CONTRACT)
    bad["queue_sources"]["android"] = "missing_queue"
    with pytest.raises(ValueError, match="queue_sources.android"):
        client_contract.validate_contract(bad)

    bad = copy.deepcopy(client_contract.CONTRACT)
    bad["queue_sources"]["quick"] = bad["queue_sources"]["discord"]
    with pytest.raises(ValueError, match="queue_sources queues must be unique"):
        client_contract.validate_contract(bad)


def test_client_has_no_stale_literal_queue_duplicates():
    source = (REPO_ROOT / "client" / "bot" / "constants.py").read_text(encoding="utf-8")
    assert 'DERF_RESPONSE_KEY_PREFIX = "response_queue"' not in source
    assert 'WHISPER_DEAD_QUEUE = "whisper_dead_queue"' not in source
    processing_source = (REPO_ROOT / "client" / "bot" / "processing.py").read_text(encoding="utf-8")
    assert "_QUEUE_LIMIT = 8" not in processing_source
    assert 'f"mention_map:' not in processing_source
    pet_cards_source = (REPO_ROOT / "client" / "bot" / "tools" / "pet_cards.py").read_text(encoding="utf-8")
    assert 'CHECKS = {\n    "service health"' not in pet_cards_source
