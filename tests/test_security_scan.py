import io
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import security_scan  # noqa: E402


class SecurityScanTest(unittest.TestCase):
    def test_repository_is_clean(self):
        findings = security_scan.scan(REPO_ROOT)
        self.assertEqual(findings, [])

    def test_detects_sensitive_tracked_files_and_credentials(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (tmp / ".env").write_text("DISCORD_BOT_TOKEN=fake\n", encoding="utf-8")
        (tmp / "client").mkdir()
        (tmp / "client" / "notes.txt").write_text(
            "token=" + "M" + "A" * 23 + ".ABCDEF." + "x" * 27 + "\n",
            encoding="utf-8",
        )
        findings = security_scan.scan(tmp)
        kinds = {finding.kind for finding in findings}
        self.assertIn("tracked-secret-file", kinds)
        self.assertIn("discord-bot-token", kinds)
        # Findings never expose the matched secret value.
        self.assertNotIn("x" * 27, "\n".join(finding.message for finding in findings))

    def test_allowlist_and_inline_allow_suppress_fixtures(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (tmp / "tests").mkdir()
        key_line = "-----BEGIN " + "PRIVATE KEY-----\n"
        (tmp / "tests" / "fixture.txt").write_text(key_line, encoding="utf-8")
        (tmp / "docs.txt").write_text(
            key_line.rstrip("\n") + " security-scan: allow\n", encoding="utf-8"
        )
        (tmp / ".security-scan-allowlist").write_text("tests/*\n", encoding="utf-8")
        self.assertEqual(security_scan.scan(tmp), [])
        (tmp / ".security-scan-allowlist").unlink()
        findings = security_scan.scan(tmp)
        self.assertEqual([f.path for f in findings], ["tests/fixture.txt"])

    def test_cli_reports_failure_without_leaking_value(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (tmp / "secret.txt").write_text("-----BEGIN " + "PRIVATE KEY-----\n", encoding="utf-8")
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            rc = security_scan.main(["--root", str(tmp)])
        self.assertEqual(rc, 1)
        self.assertIn("private-key", stdout.getvalue())
        self.assertNotIn("BEGIN PRIVATE KEY", stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
