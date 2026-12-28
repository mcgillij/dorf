import io
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import env_config  # noqa: E402
import preflight  # noqa: E402


def make_env_root(tmp: Path) -> Path:
    root = tmp / "repo"
    for rel in (".env.example", "client/.env.example", "api/.env.example"):
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / rel, target)
    preflight.init_env(root)
    preflight.write_env_updates(
        root / "client" / ".env",
        {
            "DISCORD_BOT_TOKEN": "fake-discord-token",
            "NIC_DISCORD_BOT_TOKEN": "fake-nic-token",
            "VOICE_CHANNEL_ID": "123456789",
            "CHAT_CHANNEL_ID": "987654321",
            "GUILD_ID": "555555555",
        },
    )
    os.chmod(root / "client" / ".env", 0o600)
    return root


class EnvConfigValidationTest(unittest.TestCase):
    def test_parse_valid_and_invalid_values(self):
        self.assertEqual(env_config.parse_value(env_config.SPECS_BY_NAME["REDIS_PORT"], "6380"), 6380)
        self.assertEqual(
            env_config.parse_value(env_config.SPECS_BY_NAME["VOICE_BARGE_IN_MODE"], "barge_in"),
            "barge_in",
        )
        self.assertIs(env_config.parse_value(env_config.SPECS_BY_NAME["VOICE_MUTED"], "1"), True)
        self.assertEqual(
            env_config.parse_value(env_config.SPECS_BY_NAME["LEVEL_ROLE_MAPPING_JSON"], '{"5": 1}'),
            {"5": 1},
        )
        invalid = [
            ("REDIS_PORT", "abc"),
            ("REDIS_PORT", "70000"),
            ("VOICE_MUTED", "maybe"),
            ("LOG_FORMAT", "xml"),
            ("DORF_API_URL", "ftp://example.invalid"),
            ("LEVEL_ROLE_MAPPING_JSON", "[1, 2]"),
            ("PIPER_TIMEOUT_S", "nan"),
        ]
        for name, value in invalid:
            errors = env_config.validate_values({name: value}, "client/.env")
            self.assertTrue(errors, (name, value))
            self.assertIn(name, errors[0])

    def test_preflight_validate_reports_invalid_typed_setting(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        root = make_env_root(tmp)
        self.assertEqual(preflight.validate(root), [])
        preflight.write_env_updates(root / "api" / ".env", {"RESPONSE_MAX_WAIT_S": "soon"})
        errors = preflight.validate(root)
        self.assertTrue(any("RESPONSE_MAX_WAIT_S" in error for error in errors))
        # A falsey/zero value remains valid.
        preflight.write_env_updates(root / "api" / ".env", {"RESPONSE_MAX_WAIT_S": ""})
        self.assertEqual(preflight.validate(root), [])
        preflight.write_env_updates(root / "api" / ".env", {"CLIENT_QUEUE_LIMIT": "0"})
        self.assertEqual(preflight.validate(root), [])

    def test_check_includes_configuration_summary(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        root = make_env_root(tmp)
        completed = mock.Mock(returncode=0, stdout="Docker Compose version v2\n", stderr="")
        with mock.patch.object(
            preflight.shutil, "which", return_value="/usr/bin/tool"
        ), mock.patch.object(preflight.subprocess, "run", return_value=completed):
            results = preflight.check(root, include_tts=False)
        self.assertTrue(
            any(
                level == "PASS" and "Configuration:" in message and "typed setting" in message
                for level, message in results
            )
        )
        preflight.write_env_updates(root / "client" / ".env", {"REDIS_PORT": "not-a-port"})
        with mock.patch.object(
            preflight.shutil, "which", return_value="/usr/bin/tool"
        ), mock.patch.object(preflight.subprocess, "run", return_value=completed):
            results = preflight.check(root, include_tts=False)
        self.assertTrue(
            any(
                level == "FAIL" and "Configuration:" in message
                for level, message in results
            )
        )

    def test_kokoro_check_is_graceful_when_missing_or_failing(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        root = make_env_root(tmp)
        (root / "client" / "pyproject.toml").write_text("[tool.poetry]\n", encoding="utf-8")
        docker = mock.Mock(returncode=0, stdout="", stderr="")
        ko_ok = mock.Mock(returncode=0, stdout="", stderr="")
        ko_fail = mock.Mock(returncode=1, stdout="", stderr="No module named kokoro")

        with mock.patch.object(preflight.shutil, "which", return_value="/usr/bin/tool"):
            with mock.patch.object(
                preflight.subprocess, "run", side_effect=[docker, ko_ok]
            ):
                results = preflight.check(root, include_tts=True)
            self.assertTrue(
                any(level == "PASS" and "Kokoro TTS is importable" in msg for level, msg in results)
            )
            with mock.patch.object(
                preflight.subprocess, "run", side_effect=[docker, ko_fail]
            ):
                results = preflight.check(root, include_tts=True)
            self.assertTrue(
                any(level == "WARN" and "tts-deps" in msg for level, msg in results)
            )
        with mock.patch.object(
            preflight.shutil, "which",
            side_effect=lambda name: None if name == "poetry" else "/usr/bin/tool",
        ), mock.patch.object(preflight.subprocess, "run", return_value=docker):
            results = preflight.check(root, include_tts=True)
        self.assertTrue(
            any(level == "WARN" and "poetry not found" in msg for level, msg in results)
        )

    def test_cli_validate_rejects_invalid_typed_value(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        root = make_env_root(tmp)
        preflight.write_env_updates(root / "client" / ".env", {"VOICE_BARGE_IN_MODE": "loud"})
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            rc = preflight.main(["validate", "--root", str(root)])
        self.assertEqual(rc, 1)
        self.assertIn("VOICE_BARGE_IN_MODE", stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
