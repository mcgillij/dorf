import shutil
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import version  # noqa: E402


def make_repo(root: Path) -> None:
    for rel in (
        "client/pyproject.toml",
        "api/pyproject.toml",
        "client/bot/misc.py",
        "shared/contract.json",
        "android-app/app/build.gradle",
        "project.godot",
        "VERSION",
    ):
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / rel, target)


class VersionTest(unittest.TestCase):
    def test_repository_version_metadata_matches(self):
        self.assertEqual(version.check(REPO_ROOT), [])
        self.assertRegex(version.read_version(REPO_ROOT), r"^\d+\.\d+\.\d+")

    def test_sync_updates_all_metadata_from_version_file(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        make_repo(tmp)
        (tmp / "VERSION").write_text("1.2.3\n", encoding="utf-8")
        self.assertTrue(version.check(tmp))
        self.assertEqual(version.sync(tmp), "1.2.3")
        self.assertEqual(version.check(tmp), [])
        self.assertIn('version = "1.2.3"', (tmp / "client" / "pyproject.toml").read_text())
        self.assertIn('version = "1.2.3"', (tmp / "api" / "pyproject.toml").read_text())
        self.assertIn('"version": "1.2.3"', (tmp / "shared" / "contract.json").read_text())
        self.assertIn('versionName \'1.2.3\'', (tmp / "android-app" / "app" / "build.gradle").read_text())
        self.assertIn("versionCode 10203", (tmp / "android-app" / "app" / "build.gradle").read_text())
        self.assertIn('config/version="1.2.3"', (tmp / "project.godot").read_text())
        self.assertIn('or "1.2.3"', (tmp / "client" / "bot" / "misc.py").read_text())

    def test_sync_accepts_explicit_version_and_rejects_invalid(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        make_repo(tmp)
        version.sync(tmp, version="2.0.0")
        self.assertEqual((tmp / "VERSION").read_text(encoding="utf-8"), "2.0.0\n")
        with self.assertRaises(version.VersionError):
            version.sync(tmp, version="not-a-version")

    def test_check_reports_missing_godot_version(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        make_repo(tmp)
        godot = tmp / "project.godot"
        text = godot.read_text(encoding="utf-8")
        godot.write_text(
            "\n".join(
                line for line in text.splitlines() if not line.startswith("config/version=")
            ) + "\n",
            encoding="utf-8",
        )
        errors = version.check(tmp)
        self.assertTrue(any("config/version" in error for error in errors))

    def test_cli_show_check_and_errors(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        make_repo(tmp)
        self.assertEqual(version.main(["--root", str(tmp), "show"]), 0)
        self.assertEqual(version.main(["--root", str(tmp), "check"]), 0)
        (tmp / "VERSION").write_text("broken\n", encoding="utf-8")
        self.assertEqual(version.main(["--root", str(tmp), "check"]), 1)


if __name__ == "__main__":
    unittest.main()
