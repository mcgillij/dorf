import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import deps_check  # noqa: E402

CLIENT_PYPROJECT = """\
[tool.poetry]
name = "client"
version = "0.1.0"

[tool.poetry.dependencies]
python = ">=3.13.0,<3.14"
redis = "^8.1"
python-dotenv = "^1.2.3"
lmstudio = "1.5.0"
discord-ext-voice-recv = { git = "https://example.invalid/voice.git", rev = "ac04ea7b0941112e83767cf1c1469b408fa06748" }
"""

API_PYPROJECT = """\
[project]
name = "api"
version = "0.1.0"
requires-python = ">=3.13.0,<3.14"
dependencies = [
    "redis (>=8.1.0,<9.0.0)",
    "python-dotenv (>=1.2.3,<2.0.0)",
]
"""

CLIENT_LOCK = """\
[[package]]
name = "lmstudio"
version = "1.5.0"

[[package]]
name = "redis"
version = "8.1.0"

[[package]]
name = "python-dotenv"
version = "1.2.3"

[[package]]
name = "discord-ext-voice-recv"
version = "0.0.0"

[package.source]
type = "git"
url = "https://example.invalid/voice.git"
reference = "ac04ea7b0941112e83767cf1c1469b408fa06748"
resolved_reference = "ac04ea7b0941112e83767cf1c1469b408fa06748"
"""

API_LOCK = """\
[[package]]
name = "redis"
version = "8.1.0"

[[package]]
name = "python-dotenv"
version = "1.2.3"
"""


def write_repo(root: Path) -> None:
    (root / "client").mkdir(parents=True, exist_ok=True)
    (root / "api").mkdir(parents=True, exist_ok=True)
    (root / "client" / "pyproject.toml").write_text(CLIENT_PYPROJECT, encoding="utf-8")
    (root / "api" / "pyproject.toml").write_text(API_PYPROJECT, encoding="utf-8")
    (root / "client" / "poetry.lock").write_text(CLIENT_LOCK, encoding="utf-8")
    (root / "api" / "poetry.lock").write_text(API_LOCK, encoding="utf-8")


def failures(findings):
    return [message for level, message in findings if level == "FAIL"]


class DepsCheckTest(unittest.TestCase):
    def test_repository_pins_bounds_and_locks_pass_offline(self):
        findings = deps_check.check_repo(REPO_ROOT, run_poetry=False)
        self.assertEqual(failures(findings), [])
        self.assertTrue(any(level == "PASS" and "lmstudio" in msg for level, msg in findings))
        self.assertTrue(
            any(level == "PASS" and "discord-ext-voice-recv" in msg for level, msg in findings)
        )

    def test_synthetic_repo_passes(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        write_repo(tmp)
        findings = deps_check.check_repo(tmp, run_poetry=False)
        self.assertEqual(failures(findings), [])

    def test_detects_python_bound_drift(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        write_repo(tmp)
        (tmp / "api" / "pyproject.toml").write_text(
            API_PYPROJECT.replace(">=3.13.0,<3.14", ">=3.13.0"), encoding="utf-8"
        )
        self.assertTrue(any("Python bounds differ" in msg for msg in failures(deps_check.check_repo(tmp, run_poetry=False))))

    def test_detects_unpinned_lmstudio_and_missing_commit_rev(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        write_repo(tmp)
        client = (tmp / "client" / "pyproject.toml").read_text(encoding="utf-8")
        client = client.replace('lmstudio = "1.5.0"', 'lmstudio = "*"')
        client = client.replace(
            ', rev = "ac04ea7b0941112e83767cf1c1469b408fa06748"', ""
        )
        (tmp / "client" / "pyproject.toml").write_text(client, encoding="utf-8")
        messages = failures(deps_check.check_repo(tmp, run_poetry=False))
        self.assertTrue(any("lmstudio" in message for message in messages))
        self.assertTrue(any("discord-ext-voice-recv" in message for message in messages))

    def test_detects_lock_drift_for_pins_and_shared_bounds(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        write_repo(tmp)
        (tmp / "client" / "poetry.lock").write_text(
            CLIENT_LOCK.replace('version = "1.5.0"', 'version = "1.4.0"').replace(
                'resolved_reference = "ac04ea7b0941112e83767cf1c1469b408fa06748"',
                'resolved_reference = "0000000000000000000000000000000000000000"',
            ),
            encoding="utf-8",
        )
        (tmp / "api" / "pyproject.toml").write_text(
            API_PYPROJECT.replace("redis (>=8.1.0,<9.0.0)", "redis (>=7.0.0,<8.0.0)"),
            encoding="utf-8",
        )
        messages = failures(deps_check.check_repo(tmp, run_poetry=False))
        self.assertTrue(any("lmstudio pin" in message for message in messages))
        self.assertTrue(any("resolved_reference" in message for message in messages))
        self.assertTrue(any("shared dependency redis" in message for message in messages))

    def test_cli_offline_exit_codes(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        write_repo(tmp)
        self.assertEqual(deps_check.main(["--root", str(tmp), "--no-poetry"]), 0)
        (tmp / "api" / "pyproject.toml").write_text(
            API_PYPROJECT.replace(">=3.13.0,<3.14", ">=3.13"), encoding="utf-8"
        )
        self.assertEqual(deps_check.main(["--root", str(tmp), "--no-poetry"]), 1)


if __name__ == "__main__":
    unittest.main()
