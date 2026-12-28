"""Read, check, and synchronize the single DORF version source.

The tracked ``VERSION`` file at the repository root is the source of truth.
``check`` verifies that project metadata and shared contract metadata agree
with it; ``sync`` rewrites the metadata from ``VERSION`` (or from ``--version``,
which also updates ``VERSION``).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?$")
DEFAULT_ROOT = Path(__file__).resolve().parents[1]


class VersionError(RuntimeError):
    """A user-facing version metadata error."""


def read_version(root: str | Path = DEFAULT_ROOT) -> str:
    path = Path(root) / "VERSION"
    try:
        version = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise VersionError(f"cannot read {path}: {exc}") from exc
    if not VERSION_RE.fullmatch(version):
        raise VersionError(f"VERSION must be a semantic version, got {version!r}")
    return version


def _version_tuple(version: str) -> tuple[int, int, int]:
    core = re.split(r"[-+]", version, maxsplit=1)[0]
    parts = core.split(".")
    try:
        return int(parts[0]), int(parts[1]), int(parts[2])
    except (IndexError, ValueError) as exc:
        raise VersionError(f"invalid semantic version: {version!r}") from exc


def android_version_code(version: str) -> int:
    major, minor, patch = _version_tuple(version)
    return major * 10000 + minor * 100 + patch


def _replace_toml_section_value(text: str, section: str, key: str, value: str) -> str:
    lines = text.splitlines()
    in_section = False
    header = f"[{section}]"
    replaced = False
    pattern = re.compile(rf"^(\s*{re.escape(key)}\s*=\s*)(\"[^\"]*\"|'[^']*')(.*)$")
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_section = stripped == header
            continue
        if in_section:
            match = pattern.match(line)
            if match:
                lines[index] = f'{match.group(1)}"{value}"{match.group(3)}'
                replaced = True
                break
    if not replaced:
        raise VersionError(f"{section}.{key} not found")
    return "\n".join(lines) + ("\n" if text.endswith("\n") else "")


def _read_toml_section_value(text: str, section: str, key: str) -> str | None:
    in_section = False
    header = f"[{section}]"
    pattern = re.compile(rf"^\s*{re.escape(key)}\s*=\s*(['\"])([^'\"]*)\1")
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_section = stripped == header
            continue
        if in_section:
            match = pattern.match(line)
            if match:
                return match.group(2)
    return None


def _update_contract_version(text: str, version: str) -> str:
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise VersionError(f"shared/contract.json is not valid JSON: {exc}") from exc
    api = data.get("api")
    if not isinstance(api, dict):
        raise VersionError("shared/contract.json has no api object")
    if api.get("version") == version:
        return text
    # Replace only the version value inside the api object so the rest of the
    # hand-formatted contract stays byte-for-byte unchanged.
    marker = re.search(r'"api"\s*:\s*\{', text)
    if not marker:
        raise VersionError("shared/contract.json has no api object")
    version_match = re.search(r'"version"\s*:\s*"[^"]*"', text[marker.end() :])
    if not version_match:
        raise VersionError("shared/contract.json api.version not found")
    start = marker.end() + version_match.start()
    end = marker.end() + version_match.end()
    return text[:start] + f'"version": "{version}"' + text[end:]


def _update_android(text: str, version: str) -> str:
    code = android_version_code(version)
    updated, count = re.subn(
        r"(versionName\s+)'[^']*'", rf"\g<1>'{version}'", text, count=1
    )
    if count != 1:
        raise VersionError("android-app/app/build.gradle versionName not found")
    updated, count = re.subn(
        r"(versionCode\s+)\d+", rf"\g<1>{code}", updated, count=1
    )
    if count != 1:
        raise VersionError("android-app/app/build.gradle versionCode not found")
    return updated


def _read_android(text: str) -> tuple[str, int] | None:
    name = re.search(r"versionName\s+'([^']*)'", text)
    code = re.search(r"versionCode\s+(\d+)", text)
    if not name or not code:
        return None
    return name.group(1), int(code.group(1))


def _update_godot(text: str, version: str) -> str:
    pattern = re.compile(r'^(\s*config/version\s*=\s*)"[^"]*"', re.MULTILINE)
    if pattern.search(text):
        return pattern.sub(rf'\g<1>"{version}"', text, count=1)
    app_header = re.search(r"^\[application\]\s*$", text, re.MULTILINE)
    if not app_header:
        raise VersionError("project.godot has no [application] section")
    insert_at = text.find("\n", app_header.end())
    if insert_at == -1:
        insert_at = len(text)
    insertion = f'\nconfig/version="{version}"'
    return text[:insert_at] + insertion + text[insert_at:]


def _read_godot(text: str) -> str | None:
    match = re.search(r'^\s*config/version\s*=\s*"([^"]*)"', text, re.MULTILINE)
    return match.group(1) if match else None


_CLIENT_FALLBACK_RE = re.compile(r'(or )"(\d+\.\d+\.\d+(?:[-+][^"]*)?)"')


def _read_client_fallback(text: str) -> str | None:
    values = {match.group(2) for match in _CLIENT_FALLBACK_RE.finditer(text)}
    if len(values) != 1:
        return None
    return values.pop()


def _update_client_fallback(text: str, version: str) -> str:
    updated, count = _CLIENT_FALLBACK_RE.subn(rf'\g<1>"{version}"', text)
    if count == 0:
        raise VersionError("client/bot/misc.py version fallback not found")
    return updated


def metadata(root: str | Path = DEFAULT_ROOT) -> list[tuple[str, Path, str | None]]:
    root_path = Path(root)
    entries: list[tuple[str, Path, str | None]] = []

    client_pyproject = root_path / "client" / "pyproject.toml"
    client_text = client_pyproject.read_text(encoding="utf-8")
    entries.append(
        (
            "client/pyproject.toml version",
            client_pyproject,
            _read_toml_section_value(client_text, "tool.poetry", "version"),
        )
    )

    api_pyproject = root_path / "api" / "pyproject.toml"
    api_text = api_pyproject.read_text(encoding="utf-8")
    entries.append(
        (
            "api/pyproject.toml version",
            api_pyproject,
            _read_toml_section_value(api_text, "project", "version"),
        )
    )

    contract_path = root_path / "shared" / "contract.json"
    try:
        contract = json.loads(contract_path.read_text(encoding="utf-8"))
        contract_version = (contract.get("api") or {}).get("version")
    except (OSError, ValueError):
        contract_version = None
    entries.append(("shared/contract.json api.version", contract_path, contract_version))

    android_path = root_path / "android-app" / "app" / "build.gradle"
    android = _read_android(android_path.read_text(encoding="utf-8"))
    entries.append(
        (
            "android-app/app/build.gradle versionName",
            android_path,
            android[0] if android else None,
        )
    )
    entries.append(
        (
            "android-app/app/build.gradle versionCode",
            android_path,
            str(android[1]) if android else None,
        )
    )

    godot_path = root_path / "project.godot"
    entries.append(
        (
            "project.godot config/version",
            godot_path,
            _read_godot(godot_path.read_text(encoding="utf-8")),
        )
    )

    misc_path = root_path / "client" / "bot" / "misc.py"
    entries.append(
        (
            "client/bot/misc.py version fallback",
            misc_path,
            _read_client_fallback(misc_path.read_text(encoding="utf-8")),
        )
    )
    return entries


def check(root: str | Path = DEFAULT_ROOT) -> list[str]:
    root_path = Path(root)
    version = read_version(root_path)
    errors: list[str] = []
    expected_code = str(android_version_code(version))
    for label, _path, actual in metadata(root_path):
        if actual is None:
            errors.append(f"{label}: missing")
            continue
        expected = expected_code if label.endswith("versionCode") else version
        if actual != expected:
            errors.append(f"{label}: {actual!r} != {expected!r}")
    return errors


def sync(root: str | Path = DEFAULT_ROOT, version: str | None = None) -> str:
    root_path = Path(root)
    if version is not None:
        if not VERSION_RE.fullmatch(version):
            raise VersionError(f"version must be a semantic version, got {version!r}")
        (root_path / "VERSION").write_text(version + "\n", encoding="utf-8")
    target = read_version(root_path)

    client_path = root_path / "client" / "pyproject.toml"
    client_text = client_path.read_text(encoding="utf-8")
    client_path.write_text(
        _replace_toml_section_value(client_text, "tool.poetry", "version", target),
        encoding="utf-8",
    )

    api_path = root_path / "api" / "pyproject.toml"
    api_text = api_path.read_text(encoding="utf-8")
    api_path.write_text(
        _replace_toml_section_value(api_text, "project", "version", target),
        encoding="utf-8",
    )

    contract_path = root_path / "shared" / "contract.json"
    contract_path.write_text(
        _update_contract_version(contract_path.read_text(encoding="utf-8"), target),
        encoding="utf-8",
    )

    android_path = root_path / "android-app" / "app" / "build.gradle"
    android_path.write_text(
        _update_android(android_path.read_text(encoding="utf-8"), target),
        encoding="utf-8",
    )

    godot_path = root_path / "project.godot"
    godot_path.write_text(
        _update_godot(godot_path.read_text(encoding="utf-8"), target),
        encoding="utf-8",
    )

    misc_path = root_path / "client" / "bot" / "misc.py"
    misc_path.write_text(
        _update_client_fallback(misc_path.read_text(encoding="utf-8"), target),
        encoding="utf-8",
    )
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("show", help="print the version from VERSION")
    sub.add_parser("check", help="verify metadata matches VERSION")
    sync_parser = sub.add_parser("sync", help="rewrite metadata from VERSION")
    sync_parser.add_argument(
        "--version", help="set VERSION to this value before syncing metadata"
    )
    args = parser.parse_args(argv)

    try:
        if args.command == "show":
            print(read_version(args.root))
            return 0
        if args.command == "check":
            errors = check(args.root)
            if errors:
                for error in errors:
                    print(error, file=sys.stderr)
                return 1
            print(f"Version OK: {read_version(args.root)}")
            return 0
        if args.command == "sync":
            version = sync(args.root, args.version)
            print(f"Synced metadata to {version}")
            return 0
    except (VersionError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
