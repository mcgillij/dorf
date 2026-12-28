#!/usr/bin/env python3
"""Lightweight offline secret scan for tracked files.

The scanner uses git's tracked file list (or a filtered walk outside a git
worktree) and checks for tracked private files and high-confidence credential
patterns. It never prints matched values. Add deliberate fixture paths or globs
to ``.security-scan-allowlist`` (one pattern per line) or append
``security-scan: allow`` to an individual line.

Optional dependency auditing is handled in CI with ``pip-audit``; this script
has no runtime dependencies and does not require network access.
"""

from __future__ import annotations

import argparse
import fnmatch
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

DEFAULT_ROOT = Path(__file__).resolve().parents[1]
ALLOWLIST_NAME = ".security-scan-allowlist"
MAX_FILE_BYTES = 2 * 1024 * 1024
SKIP_DIRS = {
    ".git",
    ".venv",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    ".godot",
    "node_modules",
    "dist",
    "build",
}
SENSITIVE_PATH_PATTERNS = (
    re.compile(r"(^|/)\.env$"),
    re.compile(r"(^|/)\.env\.(?!example$)[^/]+$"),
    re.compile(r"\.(?:pem|key|p12|pfx|jks|keystore|apk|aab)$", re.IGNORECASE),
    re.compile(r"(^|/)(?:id_rsa|id_ed25519|credentials\.json)$"),
    re.compile(r"(^|/)service-account[^/]*\.json$", re.IGNORECASE),
)
CREDENTIAL_PATTERNS = (
    ("private-key", re.compile(r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----")),
    (
        "discord-bot-token",
        re.compile(r"(?<![A-Za-z0-9_.-])[MN][A-Za-z0-9]{23,25}\.[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{27,}(?![A-Za-z0-9_.-])"),
    ),
    (
        "discord-webhook",
        re.compile(r"https://(?:canary\.|ptb\.)?discord(?:app)?\.com/api/webhooks/\d+/[A-Za-z0-9_-]+"),
    ),
    (
        "github-token",
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{20,})\b"),
    ),
    ("aws-access-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("slack-token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    (
        "openai-anthropic-key",
        re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}\b"),
    ),
    ("tailscale-key", re.compile(r"\btskey-[A-Za-z0-9-]{10,}\b")),
)


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    kind: str
    message: str


def load_allowlist(root: Path) -> list[str]:
    path = root / ALLOWLIST_NAME
    if not path.is_file():
        return []
    patterns: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            patterns.append(stripped)
    return patterns


def is_allowed(relative_path: str, allowlist: list[str]) -> bool:
    return any(
        fnmatch.fnmatchcase(relative_path, pattern)
        or fnmatch.fnmatchcase(Path(relative_path).name, pattern)
        for pattern in allowlist
    )


def tracked_files(root: Path) -> list[str]:
    try:
        completed = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z"],
            capture_output=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        completed = None
    if completed is not None and completed.returncode == 0:
        raw = completed.stdout.split(b"\0")
        return [item.decode("utf-8", "surrogateescape") for item in raw if item]

    files: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            name for name in dirnames if name not in SKIP_DIRS
        ]
        for filename in filenames:
            path = Path(dirpath) / filename
            try:
                files.append(path.relative_to(root).as_posix())
            except ValueError:
                continue
    return sorted(files)


def _read_text(path: Path) -> str | None:
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    if b"\0" in data[:4096]:
        return None
    return data.decode("utf-8", "replace")


def scan(root: str | Path = DEFAULT_ROOT, *, files: list[str] | None = None) -> list[Finding]:
    root_path = Path(root)
    allowlist = load_allowlist(root_path)
    findings: list[Finding] = []
    candidates = tracked_files(root_path) if files is None else list(files)
    for relative in candidates:
        if is_allowed(relative, allowlist):
            continue
        if any(pattern.search(relative) for pattern in SENSITIVE_PATH_PATTERNS):
            findings.append(
                Finding(
                    relative,
                    0,
                    "tracked-secret-file",
                    "sensitive file must not be tracked; remove it from git and rotate secrets",
                )
            )
            continue
        path = root_path / relative
        if not path.is_file():
            continue
        text = _read_text(path)
        if text is None:
            continue
        for line_number, line in enumerate(text.splitlines(), start=1):
            if "security-scan: allow" in line:
                continue
            for kind, pattern in CREDENTIAL_PATTERNS:
                if pattern.search(line):
                    findings.append(
                        Finding(
                            relative,
                            line_number,
                            kind,
                            "possible credential pattern detected (value redacted)",
                        )
                    )
                    break
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    args = parser.parse_args(argv)
    findings = scan(args.root)
    if not findings:
        print(f"Secret scan OK ({len(tracked_files(args.root))} tracked files)")
        return 0
    for finding in findings:
        location = (
            f"{finding.path}:{finding.line}"
            if finding.line
            else finding.path
        )
        print(f"FAIL {location}: {finding.kind}: {finding.message}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
