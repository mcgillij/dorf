"""Check Python dependency pins, shared bounds, and lock consistency.

The checker needs only the standard library. When Poetry is available it also
runs ``poetry check --lock`` for both projects; pass ``--no-poetry`` (or use
the library API with ``run_poetry=False``) for offline/unit-test use.

Checks:
  * client and API Python version ranges match.
  * ``lmstudio`` is pinned to an exact version that matches the client lock.
  * ``discord-ext-voice-recv`` is pinned to a full git commit that matches the
    client lock's resolved reference.
  * direct dependencies shared by both projects have overlapping bounds and
    their locked versions satisfy the other project's constraint.
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path

DEFAULT_ROOT = Path(__file__).resolve().parents[1]
SHARED_NAMES = ("redis", "python-dotenv")
_GIT_REV_RE = re.compile(r"^[0-9a-f]{40}$")
_VERSION_RE = re.compile(r"^(\d+(?:\.\d+)*)$")
_SIMPLE_VERSION_RE = re.compile(r"^\d+(?:\.\d+)*$")


class DependencyCheckError(RuntimeError):
    """A malformed dependency specification."""


def _vtuple(text: str) -> tuple[int, ...]:
    match = _VERSION_RE.fullmatch(text.strip())
    if not match:
        raise DependencyCheckError(f"invalid version: {text!r}")
    return tuple(int(part) for part in match.group(1).split("."))


def _pad(version: tuple[int, ...], width: int = 3) -> tuple[int, ...]:
    return version + (0,) * max(0, width - len(version))


def _compare(a: tuple[int, ...], b: tuple[int, ...]) -> int:
    width = max(len(a), len(b), 3)
    left, right = _pad(a, width), _pad(b, width)
    return (left > right) - (left < right)


@dataclass(frozen=True)
class Bound:
    op: str
    version: tuple[int, ...]


@dataclass(frozen=True)
class Constraint:
    raw: str
    bounds: tuple[Bound, ...]

    def allows(self, version: tuple[int, ...]) -> bool:
        for bound in self.bounds:
            cmp = _compare(version, bound.version)
            if bound.op == ">=" and cmp < 0:
                return False
            if bound.op == ">" and cmp <= 0:
                return False
            if bound.op == "<=" and cmp > 0:
                return False
            if bound.op == "<" and cmp >= 0:
                return False
            if bound.op == "==" and cmp != 0:
                return False
            if bound.op == "!=" and cmp == 0:
                return False
        return True


def _caret_upper(version: tuple[int, ...]) -> tuple[int, ...]:
    parts = _pad(version)
    if parts[0] > 0:
        return (parts[0] + 1, 0, 0)
    if parts[1] > 0:
        return (0, parts[1] + 1, 0)
    return (0, 0, parts[2] + 1)


def _tilde_upper(version: tuple[int, ...]) -> tuple[int, ...]:
    parts = _pad(version)
    return (parts[0], parts[1] + 1, 0)


def parse_constraint(raw: object) -> Constraint:
    if not isinstance(raw, str):
        raise DependencyCheckError(f"unsupported dependency spec: {raw!r}")
    text = raw.strip()
    if text in ("*", ""):
        return Constraint(text, ())
    if "," not in text:
        # Poetry shorthand: caret, tilde, or exact version.
        if text.startswith("^"):
            low = _vtuple(text[1:])
            return Constraint(
                text,
                (Bound(">=", low), Bound("<", _caret_upper(low))),
            )
        if text.startswith("~"):
            low = _vtuple(text[1:])
            return Constraint(
                text,
                (Bound(">=", low), Bound("<", _tilde_upper(low))),
            )
        if text.startswith("=="):
            return Constraint(text, (Bound("==", _vtuple(text[2:])),))
        if _SIMPLE_VERSION_RE.fullmatch(text):
            return Constraint(text, (Bound("==", _vtuple(text)),))
    bounds: list[Bound] = []
    for item in text.split(","):
        token = item.strip()
        if not token:
            continue
        match = re.match(r"^(>=|<=|==|!=|>|<)\s*(.+)$", token)
        if not match:
            raise DependencyCheckError(f"unsupported constraint: {token!r}")
        bounds.append(Bound(match.group(1), _vtuple(match.group(2))))
    if not bounds:
        raise DependencyCheckError(f"empty constraint: {text!r}")
    return Constraint(text, tuple(bounds))


def _find_bound(bounds: tuple[Bound, ...], op: str) -> tuple[tuple[int, ...], bool] | None:
    for bound in bounds:
        if bound.op == op:
            return bound.version, True
    return None


def constraints_overlap(left: Constraint, right: Constraint) -> bool:
    # Exact pins must satisfy the other constraint.
    for constraint in (left, right):
        for bound in constraint.bounds:
            if bound.op == "==":
                other = right if constraint is left else left
                return other.allows(bound.version)
    lower: tuple[tuple[int, ...], bool] | None = None
    upper: tuple[tuple[int, ...], bool] | None = None
    for constraint in (left, right):
        for bound in constraint.bounds:
            if bound.op in (">", ">="):
                candidate = (bound.version, bound.op == ">=")
                if lower is None or _compare(candidate[0], lower[0]) > 0:
                    lower = candidate
                elif _compare(candidate[0], lower[0]) == 0:
                    lower = (candidate[0], lower[1] and candidate[1])
            elif bound.op in ("<", "<="):
                candidate = (bound.version, bound.op == "<=")
                if upper is None or _compare(candidate[0], upper[0]) < 0:
                    upper = candidate
                elif _compare(candidate[0], upper[0]) == 0:
                    upper = (candidate[0], upper[1] and candidate[1])
    if lower is None or upper is None:
        return True
    cmp = _compare(lower[0], upper[0])
    if cmp < 0:
        return True
    if cmp > 0:
        return False
    return lower[1] and upper[1]


def _parse_pep508(spec: str) -> tuple[str, str]:
    text = spec.strip()
    match = re.match(r"^([A-Za-z0-9_.-]+)(?:\[[^\]]*\])?\s*(.*)$", text)
    if not match:
        raise DependencyCheckError(f"invalid PEP 508 dependency: {spec!r}")
    name = match.group(1).lower().replace("_", "-")
    rest = match.group(2).strip()
    if rest.startswith("(") and rest.endswith(")"):
        rest = rest[1:-1].strip()
    return name, rest or "*"


def _normalize_project_deps(raw: object) -> dict[str, object]:
    if isinstance(raw, dict):
        return {str(name).lower().replace("_", "-"): value for name, value in raw.items()}
    if isinstance(raw, list):
        result: dict[str, object] = {}
        for item in raw:
            if not isinstance(item, str):
                raise DependencyCheckError(f"invalid dependency entry: {item!r}")
            name, constraint = _parse_pep508(item)
            result[name] = constraint
        return result
    raise DependencyCheckError("dependency list has an unsupported shape")


def _read_pyproject(path: Path) -> dict:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise DependencyCheckError(f"cannot read {path}: {exc}") from exc


def _load_project(path: Path) -> tuple[object, dict[str, object]]:
    data = _read_pyproject(path)
    project = data.get("project")
    if isinstance(project, dict) and (
        "dependencies" in project or "requires-python" in project
    ):
        return project.get("requires-python", "*"), _normalize_project_deps(
            project.get("dependencies", [])
        )
    if "tool" in data and isinstance(data["tool"], dict):
        poetry = data["tool"].get("poetry")
        if isinstance(poetry, dict):
            deps = poetry.get("dependencies") or {}
            return deps.get("python", "*"), _normalize_project_deps(deps)
    if isinstance(project, dict):
        return project.get("requires-python", "*"), _normalize_project_deps(
            project.get("dependencies", [])
        )
    raise DependencyCheckError(f"{path} has no [tool.poetry] or [project] table")


def _lock_packages(path: Path) -> dict[str, dict]:
    try:
        lock = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise DependencyCheckError(f"cannot read {path}: {exc}") from exc
    packages: dict[str, dict] = {}
    for package in lock.get("package", []):
        if isinstance(package, dict) and isinstance(package.get("name"), str):
            packages[package["name"].lower().replace("_", "-")] = package
    return packages


def _constraint_allows_locked(name: str, raw: object, version: str) -> bool | None:
    if name.startswith("discord-ext-voice-recv"):
        return None
    try:
        return parse_constraint(raw).allows(_vtuple(version))
    except DependencyCheckError:
        return None


def check_repo(root: str | Path = DEFAULT_ROOT, *, run_poetry: bool = True) -> list[tuple[str, str]]:
    """Return ``(level, message)`` findings; level is PASS, WARN, or FAIL."""
    root_path = Path(root)
    findings: list[tuple[str, str]] = []

    def add(level: str, message: str) -> None:
        findings.append((level, message))

    try:
        client_python, client_deps = _load_project(root_path / "client" / "pyproject.toml")
        api_python, api_deps = _load_project(root_path / "api" / "pyproject.toml")
        client_lock = _lock_packages(root_path / "client" / "poetry.lock")
        api_lock = _lock_packages(root_path / "api" / "poetry.lock")
    except DependencyCheckError as exc:
        add("FAIL", str(exc))
        return findings

    try:
        client_py = parse_constraint(client_python)
        api_py = parse_constraint(api_python)
        if not constraints_overlap(client_py, api_py):
            add("FAIL", f"Python bounds do not overlap: client {client_python!r}, API {api_python!r}")
        elif _canonical_bounds(client_py) != _canonical_bounds(api_py):
            add(
                "FAIL",
                "Python bounds differ: client "
                f"{client_python!r} vs API {api_python!r} (align upper bound and range)",
            )
        else:
            add("PASS", f"Python bounds align ({client_python})")
    except DependencyCheckError as exc:
        add("FAIL", f"Python bounds: {exc}")

    # lmstudio exact pin and lock match.
    lmstudio = client_deps.get("lmstudio")
    if lmstudio is None:
        add("FAIL", "client lmstudio dependency is missing")
    else:
        try:
            raw = lmstudio if isinstance(lmstudio, str) else None
            exact = None
            if raw is not None:
                stripped = raw.strip()
                if stripped.startswith("=="):
                    exact = stripped[2:].strip()
                elif _SIMPLE_VERSION_RE.fullmatch(stripped):
                    exact = stripped
            if exact is None:
                add("FAIL", f"client lmstudio must be an exact pin, got {lmstudio!r}")
            else:
                locked = client_lock.get("lmstudio", {}).get("version")
                if locked != exact:
                    add(
                        "FAIL",
                        f"client lmstudio pin {exact} does not match lock version {locked!r}",
                    )
                else:
                    add("PASS", f"lmstudio pinned to locked version {exact}")
        except DependencyCheckError as exc:
            add("FAIL", f"lmstudio: {exc}")

    # discord-ext-voice-recv full commit pin and lock match.
    voice_recv = client_deps.get("discord-ext-voice-recv")
    if not isinstance(voice_recv, dict):
        add(
            "FAIL",
            "client discord-ext-voice-recv must use a git source with a commit rev",
        )
    else:
        rev = voice_recv.get("rev")
        url = voice_recv.get("git")
        if not isinstance(url, str) or not url:
            add("FAIL", "client discord-ext-voice-recv is missing its git URL")
        if not isinstance(rev, str) or not _GIT_REV_RE.fullmatch(rev):
            add(
                "FAIL",
                "client discord-ext-voice-recv must pin a full 40-character commit rev",
            )
        else:
            locked = client_lock.get("discord-ext-voice-recv", {})
            source = locked.get("source") or {}
            resolved = source.get("resolved_reference")
            reference = source.get("reference")
            if resolved != rev:
                add(
                    "FAIL",
                    "client discord-ext-voice-recv lock resolved_reference "
                    f"{resolved!r} != pinned rev {rev!r}",
                )
            elif reference != rev:
                add(
                    "WARN",
                    "client discord-ext-voice-recv lock reference "
                    f"{reference!r} does not equal pinned rev {rev!r}",
                )
            else:
                add("PASS", f"discord-ext-voice-recv pinned to {rev[:12]}")

    # Shared direct dependency bounds and locked versions.
    for name in SHARED_NAMES:
        left = client_deps.get(name)
        right = api_deps.get(name)
        if left is None or right is None:
            add("WARN", f"shared dependency {name} is not declared in both projects")
            continue
        try:
            left_constraint = parse_constraint(left)
            right_constraint = parse_constraint(right)
            if not constraints_overlap(left_constraint, right_constraint):
                add(
                    "FAIL",
                    f"shared dependency {name} bounds do not overlap: "
                    f"client {left!r}, API {right!r}",
                )
                continue
            ok = True
            client_version = client_lock.get(name, {}).get("version")
            api_version = api_lock.get(name, {}).get("version")
            if client_version and not right_constraint.allows(_vtuple(client_version)):
                add(
                    "FAIL",
                    f"client lock {name} {client_version} violates API constraint {right!r}",
                )
                ok = False
            if api_version and not left_constraint.allows(_vtuple(api_version)):
                add(
                    "FAIL",
                    f"API lock {name} {api_version} violates client constraint {left!r}",
                )
                ok = False
            if ok:
                if client_version and api_version and client_version != api_version:
                    add(
                        "WARN",
                        f"shared dependency {name} lock versions differ: "
                        f"client {client_version}, API {api_version}",
                    )
                else:
                    suffix = f" (locked {client_version})" if client_version else ""
                    add("PASS", f"shared dependency {name} bounds overlap{suffix}")
        except DependencyCheckError as exc:
            add("FAIL", f"shared dependency {name}: {exc}")

    if not run_poetry:
        add("WARN", "poetry check --lock skipped (--no-poetry)")
    elif not shutil.which("poetry"):
        add("WARN", "poetry not found; skipped poetry check --lock")
    else:
        for project in ("client", "api"):
            completed = subprocess.run(
                ["poetry", "check", "--lock"],
                cwd=root_path / project,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            if completed.returncode == 0:
                add("PASS", f"{project} lockfile matches pyproject")
            else:
                detail = (completed.stderr or completed.stdout or "").strip().splitlines()
                suffix = f": {detail[-1][:160]}" if detail else ""
                add("FAIL", f"{project} poetry check --lock failed{suffix}")

    return findings


def _canonical_bounds(constraint: Constraint) -> tuple[tuple[str, tuple[int, ...]], ...]:
    # Normalize e.g. >=3.13 and >=3.13.0 to the same padded version tuple.
    return tuple(
        sorted(
            (bound.op, _pad(bound.version, 4))
            for bound in constraint.bounds
        )
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument(
        "--no-poetry", action="store_true", help="skip poetry check --lock subprocesses"
    )
    args = parser.parse_args(argv)
    findings = check_repo(args.root, run_poetry=not args.no_poetry)
    failed = False
    for level, message in findings:
        print(f"{level:<4} {message}")
        if level == "FAIL":
            failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
