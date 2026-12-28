"""Initialize, validate, and preflight the local DORF environment files.

Subcommands:
  init-env   Create missing .env files from the examples and fill empty
             shared secrets (REDIS_PASSWORD and DORF_API_TOKEN) without
             clobbering existing values.
  validate   Check file permissions, required client keys, integer IDs,
             Redis parity, DORF_API_TOKEN parity, and typed optional values.
  check      Run validate plus local prerequisite checks (Docker Compose,
             FFmpeg, the Whisper model, typed configuration summary, and the
             optional Kokoro import).
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import env_config

REQUIRED_CLIENT_KEYS = (
    "DISCORD_BOT_TOKEN",
    "NIC_DISCORD_BOT_TOKEN",
    "VOICE_CHANNEL_ID",
    "CHAT_CHANNEL_ID",
)
INTEGER_CLIENT_KEYS = ("VOICE_CHANNEL_ID", "CHAT_CHANNEL_ID")
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
ENV_FILES = (
    (".env", Path(".env")),
    ("client/.env", Path("client") / ".env"),
    ("api/.env", Path("api") / ".env"),
)
EXAMPLE_FILES = (
    (".env", Path(".env.example")),
    ("client/.env", Path("client") / ".env.example"),
    ("api/.env", Path("api") / ".env.example"),
)


class PreflightError(RuntimeError):
    """A user-facing preflight failure."""


def _parse_env_line(line: str) -> tuple[str, str] | None:
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None
    if stripped.startswith("export "):
        stripped = stripped[len("export ") :].lstrip()
    if "=" not in stripped:
        return None
    key, raw_value = stripped.split("=", 1)
    key = key.strip()
    if not ENV_KEY_RE.match(key):
        return None
    value = raw_value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
        value = value[1:-1]
    return key, value


def read_env(path: str | os.PathLike[str]) -> dict[str, str]:
    """Parse a simple KEY=VALUE dotenv file, ignoring comments and export."""
    values: dict[str, str] = {}
    text = Path(path).read_text(encoding="utf-8")
    for line in text.splitlines():
        parsed = _parse_env_line(line)
        if parsed is not None:
            key, value = parsed
            values[key] = value
    return values


def _atomic_write(path: Path, text: str, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


def write_env_updates(path: str | os.PathLike[str], updates: dict[str, str]) -> None:
    """Update existing keys and append missing keys, preserving other lines."""
    target = Path(path)
    incoming = {str(key): str(value) for key, value in updates.items()}
    if not incoming:
        return
    try:
        existing_mode = stat.S_IMODE(target.stat().st_mode)
        lines = target.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        existing_mode = 0o600
        lines = []

    seen: set[str] = set()
    output: list[str] = []
    for line in lines:
        parsed = _parse_env_line(line)
        if parsed is not None and parsed[0] in incoming:
            key = parsed[0]
            prefix = "export " if line.lstrip().startswith("export ") else ""
            output.append(f"{prefix}{key}={incoming[key]}")
            seen.add(key)
        else:
            output.append(line)
    for key, value in incoming.items():
        if key not in seen:
            output.append(f"{key}={value}")
    text = "\n".join(output)
    if output:
        text += "\n"
    _atomic_write(target, text, existing_mode)


def _copy_private(source: Path, target: Path) -> None:
    data = source.read_text(encoding="utf-8")
    _atomic_write(target, data, 0o600)


def init_env(root: str | os.PathLike[str], force: bool = False) -> list[str]:
    """Create/fill the three env files and return messages without secrets."""
    root_path = Path(root)
    actions: list[str] = []
    env_paths = {label: root_path / rel for label, rel in ENV_FILES}
    example_paths = {label: root_path / rel for label, rel in EXAMPLE_FILES}

    for label, rel in ENV_FILES:
        target = env_paths[label]
        if force or not target.is_file():
            example = example_paths[label]
            if not example.is_file():
                raise PreflightError(f"missing example file: {rel}.example")
            _copy_private(example, target)
            actions.append(f"created {label} from {rel}.example")

    envs = {label: read_env(path) for label, path in env_paths.items()}
    updates: dict[str, dict[str, str]] = {label: {} for label in env_paths}

    client_password = envs["client/.env"].get("REDIS_PASSWORD", "").strip()
    api_password = envs["api/.env"].get("REDIS_PASSWORD", "").strip()
    if client_password:
        redis_password = client_password
    elif api_password:
        redis_password = api_password
    else:
        redis_password = secrets.token_urlsafe(24)
    if not client_password:
        updates["client/.env"]["REDIS_PASSWORD"] = redis_password
    if not api_password:
        updates["api/.env"]["REDIS_PASSWORD"] = redis_password

    root_token = envs[".env"].get("DORF_API_TOKEN", "").strip()
    api_token = envs["api/.env"].get("DORF_API_TOKEN", "").strip()
    if root_token:
        token = root_token
    elif api_token:
        token = api_token
    else:
        token = secrets.token_urlsafe(24)
    if not root_token:
        updates[".env"]["DORF_API_TOKEN"] = token
    if not api_token:
        updates["api/.env"]["DORF_API_TOKEN"] = token

    for label, rel in ENV_FILES:
        path = env_paths[label]
        changes = updates[label]
        if changes:
            write_env_updates(path, changes)
            keys = ", ".join(sorted(changes))
            actions.append(f"updated {label}: {keys}")
        os.chmod(path, 0o600)
    return actions


def validate(root: str | os.PathLike[str]) -> list[str]:
    """Return human-readable validation errors (never secret values)."""
    root_path = Path(root)
    errors: list[str] = []
    envs: dict[str, dict[str, str]] = {}

    for label, rel in ENV_FILES:
        path = root_path / rel
        if not path.is_file():
            errors.append(
                f"{label} is missing (run: python3 scripts/preflight.py init-env)"
            )
            continue
        try:
            mode = stat.S_IMODE(path.stat().st_mode)
        except OSError as exc:
            errors.append(f"{label} is not readable: {exc}")
            continue
        if mode & 0o077:
            errors.append(
                f"{label} has loose permissions {mode:04o}; "
                f"fix with: chmod 600 {label}"
            )
        try:
            envs[label] = read_env(path)
        except (OSError, UnicodeDecodeError) as exc:
            errors.append(f"{label} is not readable: {exc}")

    client_env = envs.get("client/.env")
    if client_env is not None:
        for key in REQUIRED_CLIENT_KEYS:
            if not client_env.get(key, "").strip():
                errors.append(f"client/.env: {key} must not be empty")
        for key in INTEGER_CLIENT_KEYS:
            value = client_env.get(key, "").strip()
            if value:
                try:
                    int(value)
                except ValueError:
                    errors.append(f"client/.env: {key} must be an integer")
        guild_id = client_env.get("GUILD_ID", "").strip()
        if guild_id:
            try:
                int(guild_id)
            except ValueError:
                errors.append("client/.env: GUILD_ID must be an integer")

    api_env = envs.get("api/.env")
    if client_env is not None and api_env is not None:
        defaults = {"REDIS_HOST": "localhost", "REDIS_PORT": "6379", "REDIS_DB": "0"}

        def normalize(key: str, raw: str) -> str:
            value = raw.strip() or defaults.get(key, "")
            if key == "REDIS_HOST" and value in ("localhost", "127.0.0.1", "::1"):
                return "127.0.0.1"
            if key == "REDIS_PORT" and value:
                try:
                    return str(int(value))
                except ValueError:
                    return value
            return value

        for key in ("REDIS_HOST", "REDIS_PORT", "REDIS_DB", "REDIS_PASSWORD"):
            client_raw = client_env.get(key, "")
            api_raw = api_env.get(key, "")
            client_value = normalize(key, client_raw)
            api_value = normalize(key, api_raw)
            if key == "REDIS_PASSWORD":
                if not client_raw.strip():
                    errors.append("client/.env: REDIS_PASSWORD must not be empty")
                if not api_raw.strip():
                    errors.append("api/.env: REDIS_PASSWORD must not be empty")
            if client_value != api_value:
                errors.append(
                    f"Redis {key} does not match between client/.env and api/.env"
                )

    for label, values in envs.items():
        errors.extend(env_config.validate_values(values, label))

    if api_env is not None:
        root_env = envs.get(".env", {})
        root_token = root_env.get("DORF_API_TOKEN", "").strip()
        if not root_token:
            root_token = os.environ.get("DORF_API_TOKEN", "").strip()
        api_token = api_env.get("DORF_API_TOKEN", "").strip()
        if not root_token:
            errors.append(
                "DORF_API_TOKEN is empty in .env (and the process environment)"
            )
        if not api_token:
            errors.append("api/.env: DORF_API_TOKEN must not be empty")
        if root_token and api_token and root_token != api_token:
            errors.append(
                "DORF_API_TOKEN does not match between .env and api/.env"
            )

    return errors


def _typed_config_summary(root_path: Path) -> tuple[int, list[str]]:
    count = 0
    errors: list[str] = []
    for label, rel in ENV_FILES:
        path = root_path / rel
        if not path.is_file():
            continue
        try:
            values = read_env(path)
        except (OSError, UnicodeDecodeError) as exc:
            errors.append(f"{label}: cannot read env for config validation: {exc}")
            continue
        errors.extend(env_config.validate_values(values, label))
        count += env_config.count_valid(values)
    return count, errors


def _last_line(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return ""
    return lines[-1][:200]



def _load_client_logs(root_path: Path):
    """Load the checkout's logs helper without requiring its package path."""
    logs_path = root_path / "client" / "scripts" / "logs.py"
    if not logs_path.is_file():
        return None
    try:
        spec = importlib.util.spec_from_file_location("dorf_logs", logs_path)
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module
    except Exception:
        sys.modules.pop("dorf_logs", None)
        return None


def workflow_check(root_path: Path) -> tuple[str, str]:
    """Report launcher-vs-systemd state and the matching follow-log command."""
    logs = _load_client_logs(root_path)
    if logs is None:
        return (
            "PASS",
            "Stack workflow: unavailable (client log helper not found); "
            "log command: just logs",
        )
    client_dir = root_path / "client"
    try:
        workflow = logs.detect_workflow(client_dir)
        if workflow.mode == "mixed":
            return (
                "WARN",
                "Stack workflow: mixed (systemd user units and the manage_stack "
                "launcher are both active); stop one workflow before using logs",
            )
        plan_mode, note = logs.resolve_log_mode(workflow)
        plan = logs.build_log_plan(
            plan_mode,
            "all",
            client_dir=client_dir,
            lines=100,
            since="",
            follow=True,
        )
        command = " ; ".join(shlex.join(line) for line in plan.commands)
        return (
            "PASS" if workflow.mode in ("launcher", "systemd", "stopped") else "WARN",
            f"Stack workflow: {workflow.mode} ({note}); log command: {command}",
        )
    except Exception as error:
        return (
            "WARN",
            f"Stack workflow check unavailable ({type(error).__name__}); "
            "log command: just logs",
        )


def check(
    root: str | os.PathLike[str], include_tts: bool = True
) -> list[tuple[str, str]]:
    """Return (PASS/WARN/FAIL, message) checks for the local environment."""
    root_path = Path(root)
    results: list[tuple[str, str]] = []

    errors = validate(root_path)
    if errors:
        for error in errors:
            results.append(("FAIL", f"Environment: {error}"))
    else:
        results.append(("PASS", "Environment files are valid"))
    typed_count, typed_errors = _typed_config_summary(root_path)
    if typed_errors:
        results.append(
            ("FAIL", f"Configuration: {len(typed_errors)} typed setting(s) invalid")
        )
    else:
        results.append(
            ("PASS", f"Configuration: {typed_count} typed setting(s) valid")
        )

    docker = shutil.which("docker")
    if not docker:
        results.append(("FAIL", "Docker: docker binary not found on PATH"))
    else:
        try:
            completed = subprocess.run(
                [docker, "compose", "version"],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            results.append(
                ("FAIL", f"Docker Compose: check failed ({type(exc).__name__})")
            )
        else:
            if completed.returncode == 0:
                results.append(("PASS", "Docker Compose is available"))
            else:
                detail = _last_line(completed.stderr or completed.stdout)
                suffix = f": {detail}" if detail else ""
                results.append(
                    ("FAIL", f"Docker Compose is not available{suffix}")
                )

    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        results.append(("PASS", "FFmpeg is available"))
    else:
        results.append(("FAIL", "FFmpeg: ffmpeg binary not found on PATH"))

    model = root_path / "client" / "models" / "ggml-base.en.bin"
    if model.is_file():
        results.append(("PASS", "Whisper model is present"))
    else:
        results.append(
            ("WARN", "Whisper model is missing; run `just model` in client/")
        )

    results.append(workflow_check(root_path))

    if not include_tts:
        results.append(("WARN", "Kokoro TTS import check skipped"))
    elif not (root_path / "client" / "pyproject.toml").is_file():
        results.append(
            ("WARN", "Kokoro TTS import check skipped: client project not found")
        )
    else:
        poetry = shutil.which("poetry")
        if not poetry:
            results.append(("WARN", "Kokoro TTS check skipped: poetry not found"))
        else:
            try:
                completed = subprocess.run(
                    [poetry, "run", "python", "-c", "import kokoro"],
                    cwd=root_path / "client",
                    capture_output=True,
                    text=True,
                    timeout=20,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                results.append(("WARN", "Kokoro TTS import check timed out"))
            except OSError as exc:
                results.append(
                    (
                        "WARN",
                        f"Kokoro TTS check failed to start ({type(exc).__name__})",
                    )
                )
            else:
                if completed.returncode == 0:
                    results.append(("PASS", "Kokoro TTS is importable"))
                else:
                    results.append(
                        (
                            "WARN",
                            "Kokoro TTS is not importable; "
                            "run `just tts-deps` in client/",
                        )
                    )

    return results


def _default_root() -> Path:
    return Path(__file__).resolve().parents[1]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--root", type=Path, default=None, help="repository root")
    subparsers = parser.add_subparsers(dest="command", required=True)

    init_parser = subparsers.add_parser(
        "init-env", help="create env files and fill empty shared secrets"
    )
    init_parser.add_argument(
        "--force", action="store_true", help="overwrite env files from examples"
    )
    init_parser.add_argument("--root", type=Path, default=argparse.SUPPRESS)

    validate_parser = subparsers.add_parser(
        "validate", help="validate env files and parity"
    )
    validate_parser.add_argument("--root", type=Path, default=argparse.SUPPRESS)

    check_parser = subparsers.add_parser(
        "check", help="run environment and prerequisite checks"
    )
    check_parser.add_argument(
        "--no-tts", action="store_true", help="skip the optional Kokoro import check"
    )
    check_parser.add_argument("--root", type=Path, default=argparse.SUPPRESS)

    args = parser.parse_args(argv)
    root = getattr(args, "root", None) or _default_root()

    if args.command == "init-env":
        try:
            actions = init_env(root, force=args.force)
        except (PreflightError, OSError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        if actions:
            for action in actions:
                print(action)
        else:
            print("Environment files already initialized")
        return 0

    if args.command == "validate":
        errors = validate(root)
        if errors:
            for error in errors:
                print(error)
            return 1
        print("Environment OK")
        return 0

    if args.command == "check":
        results = check(root, include_tts=not args.no_tts)
        failed = False
        for level, message in results:
            print(f"{level:<4} {message}")
            if level == "FAIL":
                failed = True
        return 1 if failed else 0

    parser.error(f"unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
