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


def wav():
    output = BytesIO()
    with wave.open(output, "wb") as writer:
        writer.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        writer.writeframes(bytes(16000))
    return output.getvalue()


class PetApi(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, body, status=200, state=None):
        audio = isinstance(body, bytes)
        if not audio:
            body = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "audio/wav" if audio else "application/json")
        self.send_header("Content-Length", str(len(body)))
        if state:
            self.send_header("X-Dorf-TTS-State", state)
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/api/process_query":
            key = self.headers["Idempotency-Key"]
            self.server.prompts.append((key, data["query"]))
            self.server.sessions.append(data.get("session_id"))
            if len(self.server.prompts) == 1:
                # Lose the first acknowledgement after accepting the prompt.
                self.close_connection = True
                return
            self.reply({"unique_id": data["query"]})
        elif self.path == "/api/fetch_response":
            self.server.accepted_at = time.monotonic()
            self.reply({"response": "answer " + data["unique_id"]})
        else:
            self.send_error(404)

    def do_GET(self):
        if self.path == "/api/avatar_state":
            self.server.polls.append(time.monotonic())
            if len(self.server.polls) == 1:
                time.sleep(12)
                return
            if len(self.server.polls) == 3:
                self.reply({}, 503)
                return
            self.reply({"state": "drawing"})
        elif self.path.startswith("/api/tts/"):
            name = self.path.split("/")[-1]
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
        with ThreadingHTTPServer(("127.0.0.1", 0), PetApi) as server:
            server.prompts = []
            server.sessions = []
            server.downloads = Counter()
            server.polls = []
            Thread(target=server.serve_forever, daemon=True).start()
            try:
                result = subprocess.run(
                    [args.godot, "--headless", "--path", str(ROOT), "res://tests/desktop_pet.tscn"],
                    env=dict(
                        os.environ,
                        DORF_API_TOKEN="",
                        DORF_API_URL=f"http://127.0.0.1:{server.server_port}",
                        DORF_STATE_FILE=str(state_path),
                        DORF_MEMORY_FILE=str(memory_path),
                    ),
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=50,
                )
            finally:
                server.shutdown()
        print(result.stdout, end="")
        result.check_returncode()
        assert "Desktop pet checks passed" in result.stdout and "ERROR:" not in result.stdout
        assert [p for _, p in server.prompts] == ["late", "late", "slow", "failed", "muted"]
        assert server.prompts[0][0] and server.prompts[0] == server.prompts[1]
        assert len(server.sessions) == len(server.prompts)
        assert all(
            isinstance(session, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session)
            for session in server.sessions
        )
        assert len(set(server.sessions)) == 1
        assert server.downloads["failed"] == server.downloads["slow"] == server.downloads["muted"] == 1
        assert server.polls[1] - server.polls[0] >= 2.8
        assert server.polls[2] - server.polls[1] < 1.0
        assert state_path.is_file()
        assert memory_path.is_file()


if __name__ == "__main__":
    main()
