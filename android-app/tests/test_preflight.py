import http.server
import os
from pathlib import Path
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "preflight.py"
TOKEN = "preflight-fixture-token"


class ReadinessHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.requests.append((self.path, self.headers.get("X-Dorf-Token")))
        status, body = self.server.reply
        self.send_response(status)
        if status == 307:
            self.send_header("Location", "/redirected")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


class PreflightTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls.cert = folder / "cert.pem"
        key = folder / "key.pem"
        subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-days", "1", "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
                "-keyout", str(key), "-out", str(cls.cert),
            ],
            check=True,
            capture_output=True,
            timeout=10,
        )
        cls.server = cls.enterClassContext(http.server.HTTPServer(("127.0.0.1", 0), ReadinessHandler))
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cls.cert, key)
        cls.server.socket = context.wrap_socket(cls.server.socket, server_side=True)
        cls.url = f"https://127.0.0.1:{cls.server.server_port}"
        thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(thread.join, 5)
        cls.addClassCleanup(cls.server.shutdown)

    def setUp(self):
        self.server.requests = []
        self.server.reply = (200, b'{"status":"ok"}')

    def run_check(self, url=None, *, trust_cert=True, token=TOKEN):
        env = os.environ.copy()
        env.pop("SSL_CERT_FILE", None)
        env.pop("DORF_API_TOKEN", None)
        if trust_cert:
            env["SSL_CERT_FILE"] = str(self.cert)
        if token is not None:
            env["DORF_API_TOKEN"] = token
        result = subprocess.run(
            [sys.executable, str(SCRIPT), url or self.url],
            stdin=subprocess.DEVNULL,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertNotIn(TOKEN, result.stdout + result.stderr)
        return result

    def test_success_checks_only_the_readiness_endpoint(self):
        result = self.run_check(self.url + "/pet/")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Redis reachable", result.stdout)
        self.assertEqual(self.server.requests, [("/pet/api/pet/status", TOKEN)])

    def test_auth_and_queue_failures_have_distinct_messages(self):
        for status, body, message in (
            (401, b'{}', "Access denied"),
            (503, b'{"detail":"The request queue is unavailable"}', "could not reach Redis"),
            (503, b'{"detail":"Pet authentication is not configured"}', "Configure the allowed Tailscale login"),
            (503, b'{"detail":"Some other 503 detail"}', "HTTP 503"),
            (502, b'{}', "Serve can reach the pet API"),
            (404, b'{}', "readiness endpoint is missing"),
            (200, b'<html>Wrong target</html>', "unexpected readiness response"),
        ):
            with self.subTest(status=status, message=message):
                self.server.reply = (status, body)
                result = self.run_check()
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn(message, result.stderr)

    def test_redirect_is_never_followed(self):
        self.server.reply = (307, b'{}')
        result = self.run_check()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("redirected", result.stderr)
        self.assertEqual(self.server.requests, [("/api/pet/status", TOKEN)])

    def test_untrusted_certificate_is_rejected_before_sending_token(self):
        result = self.run_check(trust_cert=False)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("certificate verification failed", result.stderr)
        self.assertEqual(self.server.requests, [])

    def test_invalid_url_makes_no_requests(self):
        for url in ("http://127.0.0.1", "https://username@127.0.0.1", self.url + "?option"):
            with self.subTest(url=url):
                result = self.run_check(url)
                self.assertEqual(result.returncode, 2, result.stdout)
                self.assertIn("full HTTPS server URL", result.stderr)
        self.assertEqual(self.server.requests, [])

    def test_no_token_uses_serve_identity(self):
        result = self.run_check(token=None)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.server.requests, [("/api/pet/status", None)])

    def test_503_details_match_the_real_api_contract(self):
        """Every readiness detail preflight maps must exist in api/main.py."""
        import re

        api_main = Path(__file__).resolve().parents[2] / "api" / "main.py"
        preflight_details = set(
            re.findall(r'detail == "([^"]+)"', SCRIPT.read_text(encoding="utf-8"))
        )
        api_source = api_main.read_text(encoding="utf-8")
        self.assertEqual(
            preflight_details,
            {
                "Pet authentication is not configured",
                "The request queue is unavailable",
            },
        )
        for detail in preflight_details:
            self.assertIn(f'detail="{detail}"', api_source)
        self.assertNotIn("The server has no pet API token configured", api_source)
        self.assertNotIn(
            "The server has no pet API token configured",
            SCRIPT.read_text(encoding="utf-8"),
        )

    def test_unknown_503_falls_back_to_generic_message(self):
        self.server.reply = (503, b'{"detail":"Unexpected readiness detail"}')
        result = self.run_check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("readiness endpoint returned HTTP 503", result.stderr)
