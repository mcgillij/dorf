import ast
import re
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import env_config  # noqa: E402

ENV_HELPER_FUNCTIONS = {
    "_env_positive_int",
    "env_positive_int",
    "_env_int_min",
    "_env_float_min",
    "_require_int",
}
PRODUCTION_PY_ROOTS = ("client", "api", "scripts", "android-app")


def production_python_files() -> list[Path]:
    files: list[Path] = []
    for root_name in PRODUCTION_PY_ROOTS:
        root = REPO_ROOT / root_name
        if not root.exists():
            continue
        for path in root.rglob("*.py"):
            rel = path.relative_to(REPO_ROOT).as_posix()
            if "/.venv/" in rel or "/tests/" in rel or "/test_" in rel:
                continue
            if rel.startswith("android-app/tests/"):
                continue
            files.append(path)
    return files


def discover_env_keys() -> set[str]:
    keys: set[str] = set()
    for path in production_python_files():
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                if (
                    isinstance(func, ast.Attribute)
                    and isinstance(func.value, ast.Name)
                    and func.value.id == "os"
                ):
                    if (
                        func.attr == "getenv"
                        and node.args
                        and isinstance(node.args[0], ast.Constant)
                        and isinstance(node.args[0].value, str)
                    ):
                        keys.add(node.args[0].value)
                if (
                    isinstance(func, ast.Attribute)
                    and func.attr == "get"
                    and isinstance(func.value, ast.Attribute)
                    and isinstance(func.value.value, ast.Name)
                    and func.value.value.id == "os"
                    and func.value.attr == "environ"
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                ):
                    keys.add(node.args[0].value)
                if (
                    isinstance(func, ast.Attribute)
                    and func.attr == "setdefault"
                    and isinstance(func.value, ast.Attribute)
                    and isinstance(func.value.value, ast.Name)
                    and func.value.value.id == "os"
                    and func.value.attr == "environ"
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                ):
                    keys.add(node.args[0].value)
                if (
                    isinstance(func, ast.Name)
                    and func.id in ENV_HELPER_FUNCTIONS
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                ):
                    keys.add(node.args[0].value)
            elif isinstance(node, ast.Subscript):
                value = node.value
                if (
                    isinstance(value, ast.Attribute)
                    and isinstance(value.value, ast.Name)
                    and value.value.id == "os"
                    and value.attr == "environ"
                    and isinstance(node.slice, ast.Constant)
                    and isinstance(node.slice.value, str)
                ):
                    keys.add(node.slice.value)
        # SettingSpec(key, kind, env_var, ...) table entries in voice_ops.py.
        for match in re.finditer(
            r'SettingSpec\(\s*"[^"]+",\s*"[^"]+",\s*"([A-Z0-9_]+)"', text
        ):
            keys.add(match.group(1))
        # Constant-defined env var names (e.g. DORF_PERSONA_CONFIG).
        for match in re.finditer(
            r'^([A-Z_]*ENV_VAR|PERSONA_ENV_PREFIX)\s*=\s*"([A-Z0-9_]+)"', text, re.M
        ):
            if match.group(2) == "DORF_PERSONA_":
                keys.add("DORF_PERSONA_CONFIG")
            else:
                keys.add(match.group(2))
    # Godot scripts read process environment through OS.get_environment and
    # named constants.
    for path in REPO_ROOT.rglob("*.gd"):
        if ".godot" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        keys.update(re.findall(r'OS\.get_environment\(\s*"([A-Z0-9_]+)"', text))
        keys.update(
            re.findall(r'const\s+[A-Z0-9_]*ENV[A-Z0-9_]*\s*:?=\s*"([A-Z0-9_]+)"', text)
        )
    return keys


def documented_env_keys() -> set[str]:
    text = (REPO_ROOT / "docs" / "environment.md").read_text(encoding="utf-8")
    return set(re.findall(r"`([A-Z][A-Z0-9_]+)`", text))


def example_env_keys() -> set[str]:
    keys: set[str] = set()
    for rel in (".env.example", "client/.env.example", "api/.env.example"):
        for line in (REPO_ROOT / rel).read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped.startswith("#"):
                stripped = stripped[1:].strip()
            match = re.match(r"^([A-Z][A-Z0-9_]+)=", stripped)
            if match:
                keys.add(match.group(1))
    return keys


class EnvReferenceTest(unittest.TestCase):
    def test_every_production_env_key_is_documented(self):
        discovered = discover_env_keys()
        documented = documented_env_keys()
        missing = sorted(key for key in discovered if key not in documented)
        self.assertEqual(missing, [], f"missing from docs/environment.md: {missing}")
        self.assertIn("DORF_PERSONA_CONFIG", discovered)
        self.assertIn("DORF_API_URL", discovered)
        self.assertIn("DORF_MEMORY_FILE", discovered)
        self.assertIn("DORF_STATE_FILE", discovered)

    def test_example_files_are_documented(self):
        documented = documented_env_keys()
        missing = sorted(key for key in example_env_keys() if key not in documented)
        self.assertEqual(missing, [], f"example keys missing from reference: {missing}")

    def test_typed_config_specs_cover_documented_typed_keys(self):
        discovered = discover_env_keys()
        for spec in env_config.CONFIG_SPECS:
            self.assertIn(spec.name, discovered)
            self.assertIn(spec.name, documented_env_keys())

    def test_blank_fields_are_treated_as_unset_and_validation_handles_falsey(self):
        for name in (
            "REDIS_PORT",
            "MODEL_TOOL_SELECTION",
            "VOICE_RELAY_ENABLED",
            "CLIENT_QUEUE_LIMIT",
            "CHAT_HISTORY_MAX_AGE_DAYS",
        ):
            spec = env_config.SPECS_BY_NAME[name]
            self.assertIsNone(env_config.parse_value(spec, ""))
        self.assertEqual(env_config.validate_values({"REDIS_PORT": ""}), [])
        self.assertEqual(env_config.validate_values({"CLIENT_QUEUE_LIMIT": "0"}), [])
        self.assertEqual(
            env_config.validate_values({"VOICE_RELAY_ENABLED": "false"}), []
        )


if __name__ == "__main__":
    unittest.main()
