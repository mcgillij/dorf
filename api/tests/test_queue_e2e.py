"""End-to-end queue flow against disposable Redis, FastAPI ASGI, and stub workers.

The API runs in this process through FastAPI's TestClient (ASGI) while the
real client worker loops run in the client virtualenv via
``scripts/e2e_worker.py`` with a stub model, GPU check, and TTS backend. No
live services, network, or LM Studio are used.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
import wave
from pathlib import Path

import pytest
import redis
from fastapi.testclient import TestClient

import main

REPO_ROOT = Path(__file__).resolve().parents[2]
PORT = os.getenv("DORF_TEST_REDIS_PORT")
CLIENT_PYTHON = os.getenv(
    "DORF_CLIENT_PYTHON",
    str(REPO_ROOT / "client" / ".venv" / "bin" / "python"),
)
TOKEN = "e2e-token"
DEAD_QUEUE = "voice_response_dead_queue"

pytestmark = pytest.mark.skipif(
    not PORT or not Path(CLIENT_PYTHON).is_file(),
    reason="run via scripts/run-e2e-redis-tests.sh",
)


def valid_wav(data: bytes) -> bool:
    from io import BytesIO

    try:
        with wave.open(BytesIO(data)) as audio:
            return audio.getnframes() > 0
    except (wave.Error, EOFError):
        return False


def parse_sse(text: str) -> list[dict]:
    events = []
    for block in text.replace("\r\n", "\n").strip().split("\n\n"):
        block = block.strip()
        if not block or block.startswith(":"):
            continue
        data = None
        for line in block.splitlines():
            if line.startswith("data:"):
                data = json.loads(line.split(":", 1)[1].strip())
        if isinstance(data, dict):
            events.append(data)
    return events


def wait_until(predicate, timeout: float = 12.0, interval: float = 0.05):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(interval)
    raise AssertionError(f"Timed out waiting for condition; last={last!r}")


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    if not PORT:
        pytest.skip("DORF_TEST_REDIS_PORT is not set")
    client_python = Path(CLIENT_PYTHON)
    if not client_python.is_file():
        pytest.skip(f"client python not found: {client_python}")

    audio_root = tmp_path_factory.mktemp("e2e-audio")
    log_path = tmp_path_factory.mktemp("e2e-worker") / "worker.log"
    mp = pytest.MonkeyPatch()
    db = redis.Redis(
        host="127.0.0.1", port=int(PORT), decode_responses=True
    )
    try:
        db.flushdb()
        mp.setenv("AUDIO_OUTPUT_DIR", str(audio_root))
        mp.setattr(main, "redis_client", db)
        mp.setattr(main, "DORF_API_TOKEN", TOKEN)
        mp.setattr(main, "DORF_TAILSCALE_LOGIN", "")
        mp.setattr(main, "CLIENT_TOKENS", {})
        mp.setattr(main, "_CLIENT_RATE_LIMIT_PER_MINUTE", 0)
        mp.setattr(main, "_CLIENT_QUEUE_LIMIT", 0)
        mp.setattr(main, "RESPONSE_MAX_WAIT_S", 5.0)
        mp.setattr(main, "_STREAM_MAX_WAIT_S", 12.0)
        mp.setattr(main, "_STREAM_POLL_S", 0.02)
        mp.setattr(main, "_STREAM_HEARTBEAT_S", 0.5)

        worker_env = dict(os.environ)
        worker_env.update({
            "REDIS_HOST": "127.0.0.1",
            "REDIS_PORT": str(PORT),
            "REDIS_PASSWORD": "",
            "REDIS_DB": "0",
            "AUDIO_OUTPUT_DIR": str(audio_root),
        })
        log_handle = log_path.open("w+", encoding="utf-8")
        process = subprocess.Popen(
            [str(client_python), str(REPO_ROOT / "scripts" / "e2e_worker.py")],
            cwd=log_path.parent,
            env=worker_env,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            text=True,
        )

        def worker_log() -> str:
            log_handle.flush()
            log_handle.seek(0)
            return log_handle.read()

        try:
            def ready():
                if process.poll() is not None:
                    raise AssertionError(
                        f"stub worker exited with {process.returncode}:\n{worker_log()}"
                    )
                return db.exists(
                    f"worker_ready:{main.RESPONSE_QUEUE}",
                    f"worker_ready:{main.ANDROID_RESPONSE_QUEUE}",
                    f"worker_ready:{main.DESKTOP_RESPONSE_QUEUE}",
                    f"worker_ready:{main.PET_CHECK_QUEUE}",
                ) == 4

            wait_until(ready, timeout=30.0, interval=0.1)
            with TestClient(main.app, headers={"X-Dorf-Token": TOKEN}) as client:
                yield {
                    "client": client,
                    "db": db,
                    "audio_root": audio_root,
                    "worker_log": worker_log,
                }
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
            log_handle.close()
            db.flushdb()
            db.close()
    finally:
        mp.undo()


def wait_ready(live, request_id: str, *, tts: bool | None = None, timeout: float = 12.0):
    client = live["client"]

    def check():
        response = client.get(f"/api/requests/{request_id}")
        if response.status_code != 200:
            return False
        state = response.json()
        if state.get("stage") not in ("ready", "failed", "cancelled"):
            return False
        # A result can appear just before the worker writes the final stage
        # metadata (including card/finished_at); wait for that final write.
        if state.get("finished_at") is None:
            return False
        if tts is True and state.get("tts_status") != "tts_ready":
            return False
        if tts is False and state.get("tts_status"):
            return False
        return state

    return wait_until(check, timeout=timeout)


def test_desktop_stage_sse_fetch_and_speech(live):
    client, db = live["client"], live["db"]
    request = client.post("/api/process_query", json={"query": "stage-check"})
    assert request.status_code == 200, request.text
    request_id = request.json()["unique_id"]

    state = client.get(f"/api/requests/{request_id}").json()
    assert state["source"] == "godot"
    assert state["queue"] == main.DESKTOP_RESPONSE_QUEUE
    assert state["stage"] in ("queued", "working", "generating", "ready")
    assert state["request_id"] == request_id
    assert state["queued_at"] and state["updated_at"]
    assert json.loads(db.get(f"request_stage:{request_id}"))["request_id"] == request_id

    ready = wait_ready(live, request_id, tts=True)
    assert ready["result_ready"] is True
    assert ready["tts_status"] == "tts_ready"
    assert ready["finished_at"] is not None

    fetched = client.post("/api/fetch_response", json={"unique_id": request_id})
    assert fetched.status_code == 200
    assert fetched.json()["response"] == "Stub answer: stage-check"

    audio = client.get(f"/api/tts/{request_id}")
    assert audio.status_code == 200
    assert audio.headers["content-type"].startswith("audio/wav")
    assert audio.content.startswith(b"RIFF") and valid_wav(audio.content)

    # Run the real SSE endpoint while the worker streams a second request.
    stream_request = client.post("/api/process_query", json={"query": "stream-me"})
    assert stream_request.status_code == 200
    stream_id = stream_request.json()["unique_id"]
    stream = client.get(f"/api/requests/{stream_id}/events")
    assert stream.status_code == 200
    assert stream.headers["content-type"].startswith("text/event-stream")
    events = parse_sse(stream.text)
    types = [event["type"] for event in events]
    assert "stage" in types
    assert "text_delta" in types and "text_final" in types
    assert "tts_ready" in types
    final = events[-1]
    assert final["type"] == "stage"
    assert final["stage"] == "ready" and final["tts_status"] == "tts_ready"
    final_text = [event for event in events if event["type"] == "text_final"][-1]
    assert final_text["text"] == "Stub answer: stream-me"


def test_android_idempotency_retry_conflict_and_quick_check(live):
    client = live["client"]
    headers = {"Idempotency-Key": "android-e2e-key"}
    payload = {"query": "Android hello", "client": "android"}

    first = client.post("/api/process_query", json=payload, headers=headers)
    assert first.status_code == 200, first.text
    request_id = first.json()["unique_id"]

    retried = client.post("/api/process_query", json=payload, headers=headers)
    assert retried.status_code == 200 and retried.json()["unique_id"] == request_id

    conflict = client.post(
        "/api/process_query",
        json={"query": "different payload", "client": "android"},
        headers=headers,
    )
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "conflict" or "Idempotency" in conflict.json()["detail"]

    assert wait_ready(live, request_id)["stage"] == "ready"
    latest = client.post("/api/fetch_response", json={"unique_id": request_id})
    assert latest.status_code == 200, latest.text
    latest_body = latest.json()
    assert latest_body["response"] == "Stub answer: Android hello"
    assert latest_body["speech_on_demand"] is True
    assert latest_body.get("links") is None

    # Retrying the acknowledged submission after completion stays idempotent.
    after = client.post("/api/process_query", json=payload, headers=headers)
    assert after.status_code == 200 and after.json()["unique_id"] == request_id
    assert live["db"].llen(main.ANDROID_RESPONSE_QUEUE) == 0

    speech = client.post(f"/api/pet/requests/{request_id}/speech")
    assert speech.status_code == 202, speech.text
    assert wait_ready(live, request_id, tts=True)["tts_status"] == "tts_ready"
    audio = client.get(f"/api/tts/{request_id}")
    assert audio.status_code == 200 and valid_wav(audio.content)

    # Android quick check is admitted directly to the check queue and produces a card.
    check = client.post(
        "/api/process_query",
        json={"query": "GPU load", "client": "android"},
        headers={"Idempotency-Key": "android-quick-key"},
    )
    assert check.status_code == 200, check.text
    check_id = check.json()["unique_id"]
    check_state = wait_ready(live, check_id)
    assert check_state["stage"] == "ready"
    assert check_state["queue"] == main.PET_CHECK_QUEUE
    assert check_state["card"]["kind"] == "gpu"
    assert check_state["card"]["rows"][0]["label"] == "stub-host"
    assert check_state["tts_status"] is None

    checked = client.post("/api/fetch_response", json={"unique_id": check_id})
    assert checked.status_code == 200
    checked_body = checked.json()
    assert checked_body["response"] == "Reading from one stub GPU."
    assert checked_body["card"]["kind"] == "gpu"
    assert checked_body["speech_on_demand"] is True

    events = parse_sse(client.get(f"/api/requests/{check_id}/events").text)
    stages = [event["stage"] for event in events if event["type"] == "stage"]
    assert "checking_gpu" in stages


def test_desktop_speech_false_and_lazy_speech_request(live):
    client, db = live["client"], live["db"]
    submitted = client.post(
        "/api/process_query",
        json={"query": "quiet desktop", "speech": False},
    )
    assert submitted.status_code == 200, submitted.text
    request_id = submitted.json()["unique_id"]

    state = wait_ready(live, request_id, tts=False)
    assert state["stage"] == "ready"
    assert state.get("tts_status") is None
    assert not db.exists(f"pet_tts:{request_id}")
    assert db.llen(main.PET_TTS_QUEUE) == 0

    pending = client.get(f"/api/tts/{request_id}")
    assert pending.status_code == 404
    assert pending.headers["x-dorf-tts-state"] == "pending"

    lazy = client.post(f"/api/pet/requests/{request_id}/speech")
    assert lazy.status_code == 202, lazy.text
    assert wait_ready(live, request_id, tts=True)["tts_status"] == "tts_ready"

    audio = client.get(f"/api/tts/{request_id}")
    assert audio.status_code == 200
    assert audio.headers["content-type"].startswith("audio/wav")
    assert valid_wav(audio.content)
    assert db.get(f"pet_tts_requested:{request_id}")


def test_malformed_jobs_are_dead_lettered_and_do_not_block_valid_work(live):
    client, db = live["client"], live["db"]
    malformed = [json.dumps({"raw": f"broken-{i}"}) for i in range(205)]
    db.lpush(main.RESPONSE_QUEUE, *malformed)

    def drained():
        if db.llen(main.RESPONSE_QUEUE) or db.llen(f"{main.RESPONSE_QUEUE}:inflight"):
            return False
        return db.llen(DEAD_QUEUE) == 200

    wait_until(drained, timeout=20.0, interval=0.05)
    assert db.llen(DEAD_QUEUE) == 200
    sample = json.loads(db.lindex(DEAD_QUEUE, 0))
    assert sample["dead_reason"] == "invalid_job"
    assert sample["queue"] == main.RESPONSE_QUEUE

    # A malformed speech job is dead-lettered too and the bound still holds.
    db.lpush(main.PET_TTS_QUEUE, json.dumps({"unique_id": "bad tts"}))
    wait_until(
        lambda: not db.llen(main.PET_TTS_QUEUE)
        and not db.llen(f"{main.PET_TTS_QUEUE}:inflight")
        and json.loads(db.lindex(DEAD_QUEUE, 0))["queue"] == main.PET_TTS_QUEUE,
        timeout=10.0,
    )
    assert db.llen(DEAD_QUEUE) == 200

    # A malformed mobile job fails its own request without poisoning later work.
    malformed_id = "malformed-mobile"
    db.set(f"pet_stage:{malformed_id}", "queued", ex=3600)
    db.set(
        f"request_stage:{malformed_id}",
        json.dumps({
            "request_id": malformed_id,
            "stage": "queued",
            "source": "android",
            "client": "android",
            "queued_at": time.time(),
        }),
        ex=3600,
    )
    db.lpush(
        main.ANDROID_RESPONSE_QUEUE,
        json.dumps({
            "unique_id": malformed_id,
            "source": "android",
            "message": "   ",
            "queued_at": time.time(),
        }),
    )
    wait_until(
        lambda: (state := json.loads(db.get(f"request_stage:{malformed_id}") or "{}"))
        and state.get("stage") == "failed",
        timeout=10.0,
    )
    failed = json.loads(db.get(f"pet_result:{malformed_id}"))
    assert failed == {"response": "", "speech_on_demand": True}
    stage = json.loads(db.get(f"request_stage:{malformed_id}"))
    assert stage["error"] == "invalid_job"

    # The next valid request still gets processed normally.
    valid = client.post("/api/process_query", json={"query": "after malformed"})
    assert valid.status_code == 200, valid.text
    valid_id = valid.json()["unique_id"]
    assert wait_ready(live, valid_id)["stage"] == "ready"
    fetched = client.post("/api/fetch_response", json={"unique_id": valid_id})
    assert fetched.json()["response"] == "Stub answer: after malformed"


def test_cancel_inflight_and_purge_removes_wav_and_state(live):
    client, db = live["client"], live["db"]

    submitted = client.post("/api/process_query", json={"query": "cancel-me"})
    assert submitted.status_code == 200, submitted.text
    cancel_id = submitted.json()["unique_id"]
    wait_until(
        lambda: (state := json.loads(db.get(f"request_stage:{cancel_id}") or "{}"))
        and state.get("stage") == "generating",
        timeout=8.0,
    )
    cancelled = client.post(f"/api/requests/{cancel_id}/cancel")
    assert cancelled.status_code == 202, cancelled.text
    assert cancelled.json()["status"] == "accepted"
    assert cancelled.json()["stage"] == "cancelled"

    state = client.get(f"/api/requests/{cancel_id}").json()
    assert state["stage"] == "cancelled"
    assert state["cancelled"] is True
    # The worker finishes its stub model wait after cancellation and must not overwrite state.
    time.sleep(1.5)
    after = client.get(f"/api/requests/{cancel_id}").json()
    assert after["stage"] == "cancelled"
    assert after["cancelled"] is True
    assert db.get(f"pet_response:{cancel_id}") == ""
    events = parse_sse(client.get(f"/api/requests/{cancel_id}/events").text)
    assert any(
        event["type"] == "error" and event.get("code") == "cancelled"
        for event in events
    )

    purged_request = client.post("/api/process_query", json={"query": "purge-me"})
    assert purged_request.status_code == 200
    purge_id = purged_request.json()["unique_id"]
    assert wait_ready(live, purge_id, tts=True)["tts_status"] == "tts_ready"
    wav_path = live["audio_root"] / "pet-speech" / f"pet_{purge_id}.wav"
    assert wav_path.is_file()

    purged = client.delete(f"/api/requests/{purge_id}/purge")
    assert purged.status_code == 200, purged.text
    body = purged.json()
    assert body["status"] == "purged"
    assert body["removed_files"] >= 1
    assert not wav_path.exists()
    assert client.get(f"/api/requests/{purge_id}").status_code == 404
    assert db.get(f"request_stage:{purge_id}") is None
    assert db.get(f"pet_response:{purge_id}") is None
    assert db.get(f"pet_tts:{purge_id}") is None
    assert db.zscore(main.REQUEST_HISTORY_INDEX_KEY, purge_id) is None

    # Cleanup sanity: no orphaned worker test failure should remain hidden.
    log = live["worker_log"]()
    assert "Traceback" not in log, log[-2000:]
