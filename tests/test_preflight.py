import io
import os
import stat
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

import preflight  # noqa: E402

EXAMPLES = (
    (".env.example", ".env.example"),
    ("client/.env.example", "client/.env.example"),
    ("api/.env.example", "api/.env.example"),
)
CLIENT_FILL = {
    "DISCORD_BOT_TOKEN": "fake-discord-token",
    "NIC_DISCORD_BOT_TOKEN": "fake-nic-token",
    "VOICE_CHANNEL_ID": "123456789",
    "CHAT_CHANNEL_ID": "987654321",
    "GUILD_ID": "555555555",
}


class PreflightTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.tmp / "repo"
        for source_rel, target_rel in EXAMPLES:
            target = self.root / target_rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                (REPO_ROOT / source_rel).read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            os.chmod(target, 0o644)
        env_patcher = mock.patch.dict(os.environ, {"DORF_API_TOKEN": ""}, clear=False)
        env_patcher.start()
        self.addCleanup(env_patcher.stop)

    def init_and_fill(self) -> None:
        preflight.init_env(self.root)
        preflight.write_env_updates(self.root / "client" / ".env", CLIENT_FILL)
        os.chmod(self.root / "client" / ".env", 0o600)

    def test_init_env_creates_private_files_with_shared_secrets(self):
        actions = preflight.init_env(self.root)
        self.assertTrue(actions)
        for rel in (".env", "client/.env", "api/.env"):
            path = self.root / rel
            self.assertTrue(path.is_file())
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

        root_env = preflight.read_env(self.root / ".env")
        client_env = preflight.read_env(self.root / "client" / ".env")
        api_env = preflight.read_env(self.root / "api" / ".env")
        self.assertTrue(root_env["DORF_API_TOKEN"])
        self.assertEqual(root_env["DORF_API_TOKEN"], api_env["DORF_API_TOKEN"])
        self.assertTrue(client_env["REDIS_PASSWORD"])
        self.assertEqual(client_env["REDIS_PASSWORD"], api_env["REDIS_PASSWORD"])
        self.assertEqual(client_env["CHAT_HISTORY_MAX_MESSAGES"], "40")
        self.assertNotIn(root_env["DORF_API_TOKEN"], " ".join(actions))
        self.assertNotIn(client_env["REDIS_PASSWORD"], " ".join(actions))

    def test_second_init_preserves_values_and_fills_only_empty_secrets(self):
        preflight.init_env(self.root)
        preflight.write_env_updates(
            self.root / "client" / ".env",
            {**CLIENT_FILL, "CHAT_HISTORY_MAX_MESSAGES": "55"},
        )
        original_root = preflight.read_env(self.root / ".env")
        original_client = preflight.read_env(self.root / "client" / ".env")
        original_api = preflight.read_env(self.root / "api" / ".env")

        actions = preflight.init_env(self.root)
        self.assertEqual(actions, [])
        self.assertEqual(preflight.read_env(self.root / ".env"), original_root)
        self.assertEqual(
            preflight.read_env(self.root / "client" / ".env"), original_client
        )
        self.assertEqual(preflight.read_env(self.root / "api" / ".env"), original_api)

        preflight.write_env_updates(
            self.root / "api" / ".env",
            {"REDIS_PASSWORD": "", "DORF_API_TOKEN": ""},
        )
        actions = preflight.init_env(self.root)
        self.assertTrue(any("api/.env" in action for action in actions))
        client_env = preflight.read_env(self.root / "client" / ".env")
        api_env = preflight.read_env(self.root / "api" / ".env")
        root_env = preflight.read_env(self.root / ".env")
        self.assertEqual(api_env["REDIS_PASSWORD"], client_env["REDIS_PASSWORD"])
        self.assertEqual(api_env["DORF_API_TOKEN"], root_env["DORF_API_TOKEN"])
        self.assertEqual(client_env["CHAT_HISTORY_MAX_MESSAGES"], "55")
        for rel in (".env", "client/.env", "api/.env"):
            self.assertEqual(
                stat.S_IMODE((self.root / rel).stat().st_mode), 0o600
            )

    def test_existing_root_env_with_local_llm_key_gets_api_token(self):
        root_env = self.root / ".env"
        root_env.write_text("LOCAL_LLM_KEY=local-key\n", encoding="utf-8")
        os.chmod(root_env, 0o600)
        preflight.init_env(self.root)
        values = preflight.read_env(root_env)
        api_values = preflight.read_env(self.root / "api" / ".env")
        self.assertEqual(values["LOCAL_LLM_KEY"], "local-key")
        self.assertTrue(values["DORF_API_TOKEN"])
        self.assertEqual(values["DORF_API_TOKEN"], api_values["DORF_API_TOKEN"])
        self.assertEqual(stat.S_IMODE(root_env.stat().st_mode), 0o600)

    def test_validate_passes_after_init_and_fake_values(self):
        self.init_and_fill()
        self.assertEqual(preflight.validate(self.root), [])

    def test_validate_allows_nonempty_placeholder_like_values(self):
        self.init_and_fill()
        preflight.write_env_updates(
            self.root / "client" / ".env", {"DISCORD_BOT_TOKEN": "replace-me"}
        )
        self.assertEqual(preflight.validate(self.root), [])

    def test_validate_detects_mismatched_redis_password(self):
        self.init_and_fill()
        preflight.write_env_updates(
            self.root / "api" / ".env", {"REDIS_PASSWORD": "different-value"}
        )
        errors = preflight.validate(self.root)
        self.assertTrue(any("REDIS_PASSWORD" in error for error in errors))

    def test_validate_accepts_defaults_and_loopback_aliases(self):
        self.init_and_fill()
        preflight.write_env_updates(
            self.root / "client" / ".env",
            {"REDIS_HOST": "localhost", "REDIS_DB": "0"},
        )
        preflight.write_env_updates(
            self.root / "api" / ".env",
            {"REDIS_HOST": "127.0.0.1", "REDIS_DB": ""},
        )
        self.assertEqual(preflight.validate(self.root), [])
        preflight.write_env_updates(
            self.root / "api" / ".env", {"REDIS_HOST": "192.0.2.10"}
        )
        errors = preflight.validate(self.root)
        self.assertTrue(any("REDIS_HOST" in error for error in errors))

    def test_validate_detects_missing_and_mismatched_tokens(self):
        self.init_and_fill()
        api_env = self.root / "api" / ".env"
        preflight.write_env_updates(api_env, {"DORF_API_TOKEN": ""})
        errors = preflight.validate(self.root)
        self.assertTrue(
            any("api/.env" in error and "DORF_API_TOKEN" in error for error in errors)
        )

        preflight.write_env_updates(
            api_env, {"DORF_API_TOKEN": "api-only-token"}
        )
        preflight.write_env_updates(
            self.root / ".env", {"DORF_API_TOKEN": "root-only-token"}
        )
        errors = preflight.validate(self.root)
        self.assertTrue(any("does not match" in error for error in errors))

        preflight.write_env_updates(self.root / ".env", {"DORF_API_TOKEN": ""})
        with mock.patch.dict(
            os.environ, {"DORF_API_TOKEN": "process-env-token"}, clear=False
        ):
            errors = preflight.validate(self.root)
        self.assertTrue(
            any(".env" in error and "DORF_API_TOKEN" in error for error in errors)
        )

    def test_validate_uses_process_token_as_root_fallback(self):
        self.init_and_fill()
        preflight.write_env_updates(
            self.root / ".env", {"DORF_API_TOKEN": "process-token"}
        )
        preflight.write_env_updates(
            self.root / "api" / ".env", {"DORF_API_TOKEN": "process-token"}
        )
        preflight.write_env_updates(self.root / ".env", {"DORF_API_TOKEN": ""})
        with mock.patch.dict(
            os.environ, {"DORF_API_TOKEN": "process-token"}, clear=False
        ):
            self.assertEqual(preflight.validate(self.root), [])

    def test_validate_detects_missing_required_values_and_bad_ids(self):
        self.init_and_fill()
        preflight.write_env_updates(
            self.root / "client" / ".env",
            {"DISCORD_BOT_TOKEN": "", "VOICE_CHANNEL_ID": "not-an-int", "GUILD_ID": "bad"},
        )
        errors = preflight.validate(self.root)
        self.assertTrue(any("DISCORD_BOT_TOKEN" in error for error in errors))
        self.assertTrue(any("VOICE_CHANNEL_ID" in error for error in errors))
        self.assertTrue(any("GUILD_ID" in error for error in errors))

    def test_validate_detects_missing_files_and_loose_permissions(self):
        missing = self.tmp / "empty"
        missing.mkdir()
        errors = preflight.validate(missing)
        self.assertTrue(any(".env is missing" in error for error in errors))

        self.init_and_fill()
        os.chmod(self.root / "client" / ".env", 0o644)
        errors = preflight.validate(self.root)
        self.assertTrue(
            any(
                "loose permissions" in error and "chmod 600" in error
                for error in errors
            )
        )

    def test_check_reports_pass_warn_fail_and_cli_exit_codes(self):
        self.init_and_fill()
        completed = mock.Mock(returncode=0, stdout="Docker Compose version v2\n", stderr="")
        with mock.patch.object(
            preflight.shutil, "which", return_value="/usr/bin/tool"
        ), mock.patch.object(preflight.subprocess, "run", return_value=completed):
            results = preflight.check(self.root, include_tts=False)
            self.assertTrue(
                any(level == "PASS" and "Environment" in message for level, message in results)
            )
            self.assertTrue(
                any(level == "PASS" and "Docker Compose" in message for level, message in results)
            )
            self.assertTrue(
                any(level == "PASS" and "FFmpeg" in message for level, message in results)
            )
            self.assertTrue(
                any(level == "WARN" and "Whisper model" in message for level, message in results)
            )

            stdout = io.StringIO()
            with redirect_stdout(stdout):
                rc = preflight.main(["check", "--no-tts", "--root", str(self.root)])
            self.assertEqual(rc, 0)
            self.assertIn("PASS", stdout.getvalue())
            self.assertIn("WARN", stdout.getvalue())

        os.chmod(self.root / "client" / ".env", 0o644)
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            rc = preflight.main(["check", "--no-tts", "--root", str(self.root)])
        self.assertEqual(rc, 1)
        self.assertIn("FAIL", stdout.getvalue())
        self.assertIn("permissions", stdout.getvalue())

    def test_cli_init_and_validate(self):
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            rc = preflight.main(["init-env", "--root", str(self.root)])
        self.assertEqual(rc, 0)
        self.assertTrue((self.root / ".env").is_file())
        self.assertNotIn(
            preflight.read_env(self.root / ".env")["DORF_API_TOKEN"],
            stdout.getvalue(),
        )

        stdout = io.StringIO()
        with redirect_stdout(stdout):
            rc = preflight.main(["validate", "--root", str(self.root)])
        self.assertEqual(rc, 1)
        self.assertIn("DISCORD_BOT_TOKEN", stdout.getvalue())

        preflight.write_env_updates(self.root / "client" / ".env", CLIENT_FILL)
        os.chmod(self.root / "client" / ".env", 0o600)
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            rc = preflight.main(["validate", "--root", str(self.root)])
        self.assertEqual(rc, 0)
        self.assertIn("Environment OK", stdout.getvalue())


if __name__ == "__main__":
    unittest.main()


class WorkflowCheckTest(unittest.TestCase):
    def test_workflow_check_reports_mode_and_log_command(self):
        class FakeWorkflow:
            mode = "launcher"

        class FakePlan:
            commands = [["tail", "-F", "-n", "100", "client/bot.log"]]

        class FakeLogs:
            @staticmethod
            def detect_workflow(_):
                return FakeWorkflow()

            @staticmethod
            def resolve_log_mode(_):
                return "launcher", "launcher processes are active"

            @staticmethod
            def build_log_plan(*args, **kwargs):
                return FakePlan()

        with mock.patch.object(preflight, "_load_client_logs", return_value=FakeLogs):
            level, message = preflight.workflow_check(Path("/tmp/repo"))
        self.assertEqual(level, "PASS")
        self.assertIn("Stack workflow: launcher", message)
        self.assertIn("tail -F -n 100 client/bot.log", message)

    def test_workflow_check_warns_on_mixed_stack(self):
        class FakeWorkflow:
            mode = "mixed"

        class FakeLogs:
            @staticmethod
            def detect_workflow(_):
                return FakeWorkflow()

        with mock.patch.object(preflight, "_load_client_logs", return_value=FakeLogs):
            level, message = preflight.workflow_check(Path("/tmp/repo"))
        self.assertEqual(level, "WARN")
        self.assertIn("mixed", message)

    def test_workflow_check_handles_missing_helper(self):
        with tempfile.TemporaryDirectory() as tmp:
            level, message = preflight.workflow_check(Path(tmp))
        self.assertEqual(level, "PASS")
        self.assertIn("unavailable", message)
        self.assertIn("just logs", message)
