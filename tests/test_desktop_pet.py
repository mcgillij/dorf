"""Run the real desktop scene against a temporary loopback pet API."""

import argparse
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from threading import Thread
import time
import wave


ROOT = Path(__file__).resolve().parents[1]
PREFIXES = ("/legacy", "/retry", "/small", "/badhealth", "/versiononly")


def wav():
    output = BytesIO()
    with wave.open(output, "wb") as writer:
        writer.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        writer.writeframes(bytes(16000))
    return output.getvalue()


CAPABILITIES = {
    "api_version": "test-1",
    "version": "test-1",
    "git_sha": "abcdef1234567890",
    "capabilities": {
        "request_cancel": True,
        "unified_stages": True,
        "stage_timestamps": True,
        "tts_on_demand": True,
        "links": True,
        "desktop_followup_context": True,
        "desktop_quick_checks": True,
    },
    "limits": {
        "max_prompt_chars": 4000,
        "followup_question_max_chars": 1000,
        "followup_answer_max_chars": 4000,
    },
    "pet_checks": [
        {"id": "service health", "label": "Service health"},
        {"id": "gpu load", "label": "GPU load"},
    ],
}


class PetApi(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _route(self):
        raw = self.path
        prefix = ""
        for candidate in PREFIXES:
            if raw == candidate or raw.startswith(candidate + "/"):
                prefix = candidate
                raw = raw[len(candidate):] or "/"
                break
        self.server.requests.append((self.command, prefix + raw))
        return prefix, raw

    def reply(self, body, status=200, state=None, headers=None):
        audio = isinstance(body, bytes)
        if not audio:
            body = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "audio/wav" if audio else "application/json")
        self.send_header("Content-Length", str(len(body)))
        if state:
            self.send_header("X-Dorf-TTS-State", state)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        prefix, path = self._route()
        length = int(self.headers.get("Content-Length", 0))
        data = json.loads(self.rfile.read(length) or b"{}")
        if path == "/api/process_query":
            key = self.headers["Idempotency-Key"]
            self.server.prompts.append((key, data["query"]))
            self.server.payloads.append(data)
            self.server.prefixes.append(prefix)
            self.server.sessions.append(data.get("session_id"))
            if prefix == "" and len(self.server.prompts) == 1:
                # Lose the first acknowledgement after accepting the prompt.
                self.close_connection = True
                return
            if data["query"] == "reject-422":
                self.reply({"detail": "Query exceeds 4000 characters"}, 422)
                return
            if data["query"] == "retry-503":
                self.reply({"detail": "Service temporarily unavailable"}, 503)
                return
            request_id = re.sub(r"\s+", "-", data["query"].strip().lower())
            self.server.query_by_id[request_id] = data["query"]
            self.reply({"unique_id": request_id})
        elif path == "/api/fetch_response":
            self.server.accepted_at = time.monotonic()
            unique_id = data["unique_id"]
            if prefix == "/legacy" and unique_id == "legacy-slow":
                time.sleep(0.8)
            if unique_id == "linked":
                self.reply({
                    "response": "See [docs](https://example.com/docs) and https://example.com/extra",
                    "links": ["https://example.com/source"],
                })
            elif unique_id == "recover-ok":
                self.reply({
                    "response": "Recovered https://example.com/recovered",
                    "links": [],
                })
            elif unique_id == "recover-gone":
                self.reply({"detail": "Request expired or unknown"}, 404)
            elif unique_id == "speech-429":
                self.reply({"response": "quiet cooldown", "speech_on_demand": True})
            elif prefix == "/legacy" and unique_id == "legacy-link":
                self.reply({"response": "Visit https://example.com/legacy for details"})
            elif unique_id == "quiet-new":
                self.reply({"response": "quiet answer", "speech_on_demand": True})
            else:
                self.reply({"response": "answer " + self.server.query_by_id.get(unique_id, unique_id)})
        elif path.startswith("/api/requests/") and path.endswith("/cancel"):
            request_id = path.split("/")[-2]
            self.server.cancels.append((prefix, request_id))
            if request_id == "cancel-404":
                self.reply({"detail": "Request expired or unknown"}, 404)
            elif request_id == "cancel-409":
                self.server.cancel_ready[request_id] = True
                self.reply({"detail": "Request already completed or not cancellable"}, 409)
            else:
                self.reply({"request_id": request_id, "status": "accepted", "stage": "cancelled"}, 202)
        elif path.startswith("/api/pet/requests/") and path.endswith("/speech"):
            request_id = path.split("/")[-2]
            self.server.speech_requests.append(request_id)
            if request_id == "speech-429":
                self.server.speech_cool[request_id] += 1
                if self.server.speech_cool[request_id] == 1:
                    self.reply(
                        {"detail": "Speech retry cooling down"}, 429,
                        headers={"Retry-After": "7"},
                    )
                    return
            self.reply({"status": "accepted"}, 202)
        else:
            self.send_error(404)

    def do_GET(self):
        prefix, path = self._route()
        if path == "/api/capabilities":
            if prefix in ("/legacy", "/retry", "/versiononly"):
                self.reply({"detail": "Not Found"}, 404)
            elif prefix == "/small":
                caps = json.loads(json.dumps(CAPABILITIES))
                caps["limits"]["max_prompt_chars"] = 250
                self.reply(caps)
            else:
                self.reply(CAPABILITIES)
        elif path == "/api/version":
            if prefix in ("/legacy", "/retry"):
                self.reply({"detail": "Not Found"}, 404)
            else:
                self.reply(CAPABILITIES)
        elif path == "/api/health":
            if prefix == "/badhealth":
                self.reply({"detail": "Redis unreachable"}, 503)
                return
            self.reply({
                "status": "ok",
                "redis": True,
                "version": "test-1",
                "git_sha": "abcdef1234567890",
                "components": {"workers": {"status": "ok"}},
            })
        elif path == "/api/latest-release":
            self.reply({"tag_name": "v9.9.9"})
        elif path == "/api/latest-release-same":
            self.reply({"tag_name": "v0.1.0"})
        elif path == "/api/latest-release-bad":
            self.reply({"tag_name": "banana"})
        elif path == "/api/avatar_state":
            if prefix == "/retry":
                self.server.retry_polls += 1
                if self.server.retry_polls == 1:
                    self.reply({"detail": "Busy"}, 503, headers={"Retry-After": "2"})
                else:
                    self.reply({"state": "idle"})
                return
            self.server.polls.append(time.monotonic())
            if len(self.server.polls) == 1:
                time.sleep(12)
                return
            if len(self.server.polls) == 3:
                self.reply({}, 503)
                return
            self.reply({"state": "drawing"})
        elif path.startswith("/api/requests/"):
            request_id = path.split("/")[-1]
            self.server.status_polls[request_id] += 1
            count = self.server.status_polls[request_id]
            if request_id == "cancel-me":
                state = {"stage": "working", "elapsed_seconds": 2.5, "queue_position": 1, "queue_depth": 2}
            elif request_id == "cancel-409":
                if self.server.cancel_ready.get(request_id):
                    state = {"stage": "ready", "result_ready": True, "result_available": True}
                else:
                    state = {"stage": "working", "elapsed_seconds": 1.1}
            elif request_id == "pause-me":
                state = {"stage": "ready", "result_ready": True, "result_available": True} if count >= 2 else {"stage": "working", "elapsed_seconds": 1.0}
            elif request_id == "stage-me":
                if count == 1:
                    state = {"stage": "queued", "queue_position": 2, "queue_depth": 3, "elapsed_seconds": 1.5}
                elif count == 2:
                    state = {"stage": "working", "elapsed_seconds": 2.2, "tts_status": "tts_queued"}
                else:
                    state = {"stage": "ready", "result_ready": True, "result_available": True, "elapsed_seconds": 3.0}
            else:
                state = {"stage": "ready", "result_ready": True, "result_available": True}
            self.reply(state)
        elif path.startswith("/api/tts/"):
            name = path.split("/")[-1]
            self.server.downloads[name] += 1
            if name == "late" and time.monotonic() - self.server.accepted_at < 31:
                self.reply({}, 404, "pending")
            elif name == "failed":
                self.reply({}, 404, "failed")
            else:
                if name in ("slow", "muted"):
                    time.sleep(0.4)
                self.reply(wav())
        else:
            self.send_error(404)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--godot", default="godot")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as state_dir:
        state_path = Path(state_dir) / "dorf_state.cfg"
        memory_path = Path(state_dir) / "dorf_memory.cfg"
        settings_path = Path(state_dir) / "dorf_settings.cfg"
        history_path = Path(state_dir) / "dorf_history.cfg"
        request_path = Path(state_dir) / "dorf_request.cfg"
        window_path = Path(state_dir) / "dorf_window.cfg"
        with ThreadingHTTPServer(("127.0.0.1", 0), PetApi) as server:
            server.prompts = []
            server.payloads = []
            server.prefixes = []
            server.sessions = []
            server.downloads = Counter()
            server.polls = []
            server.requests = []
            server.cancels = []
            server.speech_requests = []
            server.speech_cool = Counter()
            server.status_polls = Counter()
            server.cancel_ready = {}
            server.query_by_id = {}
            server.retry_polls = 0
            Thread(target=server.serve_forever, daemon=True).start()
            base_url = f"http://127.0.0.1:{server.server_port}"
            try:
                try:
                    result = subprocess.run(
                        [args.godot, "--headless", "--path", str(ROOT), "res://tests/desktop_pet.tscn"],
                        env=dict(
                            os.environ,
                            DORF_API_TOKEN="",
                            DORF_API_URL=base_url,
                            DORF_LEGACY_URL=base_url + "/legacy",
                            DORF_RETRY_URL=base_url + "/retry",
                            DORF_SMALL_URL=base_url + "/small",
                            DORF_STATE_FILE=str(state_path),
                            DORF_MEMORY_FILE=str(memory_path),
                            DORF_SETTINGS_FILE=str(settings_path),
                            DORF_HISTORY_FILE=str(history_path),
                            DORF_REQUEST_FILE=str(request_path),
                            DORF_WINDOW_FILE=str(window_path),
                            DORF_SUMMON_FILE=str(Path(state_dir) / "dorf_summon"),
                        ),
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=90,
                    )
                except subprocess.TimeoutExpired as exc:
                    print(exc.stdout.decode() if isinstance(exc.stdout, bytes) else exc.stdout)
                    raise
            finally:
                server.shutdown()
        print(result.stdout, end="")
        result.check_returncode()
        assert "Desktop pet checks passed" in result.stdout and "ERROR:" not in result.stdout
        queries = [p for _, p in server.prompts]
        assert queries[:5] == ["late", "late", "slow", "failed", "muted"]
        assert queries[5:] == [
            "stage-me", "linked", "more detail", "GPU load",
            "Service health", "legacy-slow", "legacy-link",
            "cancel-me", "cancel-404", "cancel-409", "quiet-new", "hidden-reply",
            "reject-422", "retry-503", "retry-503", "speech-429",
        ], queries
        assert server.prompts[0][0] and server.prompts[0] == server.prompts[1]
        assert len(server.sessions) == len(server.prompts)
        assert all(
            isinstance(session, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session)
            for session in server.sessions
        )
        assert len(set(server.sessions)) == 1
        assert server.downloads["failed"] == server.downloads["slow"] == server.downloads["muted"] == 1
        assert server.downloads["quiet-new"] == 1
        assert server.polls[1] - server.polls[0] >= 2.8
        assert server.polls[2] - server.polls[1] < 1.0
        assert ("POST", "/api/pet/requests/cancel-me/cancel") not in server.requests  # base cancel uses unified path
        assert ("POST", "/api/requests/cancel-me/cancel") in server.requests
        assert ("POST", "/api/requests/cancel-404/cancel") in server.requests
        assert ("POST", "/api/requests/cancel-409/cancel") in server.requests
        assert [rid for _, rid in server.cancels] == ["cancel-me", "cancel-404", "cancel-409"]
        assert "quiet-new" in server.speech_requests
        # Quick checks include canonical payload only when advertised.
        payload_by_query = {}
        for payload in server.payloads:
            payload_by_query.setdefault(payload["query"], []).append(payload)
        assert payload_by_query["GPU load"][0].get("quick_check") == "gpu load"
        assert "quick_check" not in payload_by_query["Service health"][0]
        assert payload_by_query["Service health"][-1]["query"] == "Service health"
        # Follow-up context is sent only when advertised.
        followup = payload_by_query["more detail"][0]
        assert followup["context"]["question"] == "linked"
        assert "https://example.com/extra" in followup["context"]["answer"]
        assert "context" not in payload_by_query["GPU load"][0]
        # Muted desktop submit asks the server to skip synthesis.
        assert payload_by_query["quiet-new"][0].get("speech") is False
        assert "speech" not in payload_by_query["hidden-reply"][0]
        # Unified stage polling happened for the advertised server and not legacy.
        assert server.status_polls["stage-me"] >= 3
        assert server.status_polls["cancel-me"] >= 1
        legacy_status = [path for method, path in server.requests if path.startswith("/legacy/api/requests/")]
        assert legacy_status == [], legacy_status
        # Health diagnostics and retry-after probe.
        assert any(method == "GET" and path == "/api/health" for method, path in server.requests)
        assert server.retry_polls >= 1
        assert any(path == "/small/api/capabilities" for _, path in server.requests)
        assert any(method == "GET" and path == "/api/latest-release" for method, path in server.requests)
        assert any(method == "GET" and path == "/api/latest-release-same" for method, path in server.requests)
        assert any(method == "GET" and path == "/api/latest-release-bad" for method, path in server.requests)
        assert state_path.is_file()
        assert memory_path.is_file()
        assert settings_path.is_file()
        assert history_path.is_file()
        assert request_path.is_file()
        assert window_path.is_file()


if __name__ == "__main__":
    main()
