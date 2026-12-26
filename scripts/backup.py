"""Back up and restore DORF SQLite/Chroma data and, when available, Redis.

SQLite databases are snapshotted with sqlite3's online backup API, so open
WAL transactions are included in a consistent copy. The backup directory
mirrors client/ paths and contains manifest.json.

Redis is optional during backup: if Docker Compose is unavailable or Redis
is not running, the backup warns and records redis_backup=false. Use
--require-redis to treat that as an error instead.

Restore only SQLite/Chroma files by default. Any redis.rdb in the backup is
copied to client/backup_restore_redis.rdb with instructions, or can be
deployed to the running container with --restore-redis. Stop the stack before
restoring.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

COMPOSE_FILENAMES = (
    "docker-compose.yml",
    "docker-compose.yaml",
    "compose.yml",
    "compose.yaml",
)


class BackupError(RuntimeError):
    """A user-facing backup or restore failure."""


def _read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return values
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[len("export ") :].lstrip()
        if "=" not in stripped:
            continue
        key, raw_value = stripped.split("=", 1)
        key = key.strip()
        value = raw_value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


def discover_databases(client_dir: str | os.PathLike[str]) -> list[Path]:
    """Return SQLite files in client/*.db and under client/chromadb.db/."""
    client_path = Path(client_dir)
    found: list[Path] = []
    for path in sorted(client_path.glob("*.db"), key=lambda item: item.name):
        if path.is_file():
            found.append(path)
    chroma_dir = client_path / "chromadb.db"
    if chroma_dir.is_dir():
        for path in sorted(chroma_dir.rglob("*"), key=lambda item: item.as_posix()):
            if path.is_file() and path.suffix.lower() in {".sqlite3", ".sqlite", ".db"}:
                if path not in found:
                    found.append(path)
    return found


def _snapshot_sqlite(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = destination.with_name(
        f".{destination.name}.snapshot.{os.getpid()}.tmp"
    )
    for leftover in (
        tmp_path,
        Path(str(tmp_path) + "-wal"),
        Path(str(tmp_path) + "-shm"),
    ):
        try:
            leftover.unlink()
        except FileNotFoundError:
            pass

    src_conn: sqlite3.Connection | None = None
    dst_conn: sqlite3.Connection | None = None
    try:
        src_conn = sqlite3.connect(str(source))
        dst_conn = sqlite3.connect(str(tmp_path))
        src_conn.backup(dst_conn)
        dst_conn.close()
        dst_conn = None
        src_conn.close()
        src_conn = None
        os.replace(tmp_path, destination)
    except (OSError, sqlite3.Error) as exc:
        if dst_conn is not None:
            dst_conn.close()
        if src_conn is not None:
            src_conn.close()
        for leftover in (
            tmp_path,
            Path(str(tmp_path) + "-wal"),
            Path(str(tmp_path) + "-shm"),
        ):
            try:
                leftover.unlink()
            except FileNotFoundError:
                pass
        rel = source.name
        raise BackupError(f"failed to snapshot SQLite database {rel}: {exc}") from exc

    for suffix in ("-wal", "-shm"):
        try:
            Path(str(destination) + suffix).unlink()
        except FileNotFoundError:
            pass


def _command_detail(completed: subprocess.CompletedProcess[str]) -> str:
    text = (completed.stderr or "") + "\n" + (completed.stdout or "")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return f"exit status {completed.returncode}"
    return lines[-1][:200]


def _snapshot_redis(
    client_dir: Path, destination: Path, require_redis: bool
) -> dict[str, Any]:
    def skipped(status: str, detail: str) -> dict[str, Any]:
        message = f"Redis snapshot skipped: {detail}"
        if require_redis:
            raise BackupError(message)
        print(f"warning: {message}", file=sys.stderr)
        return {
            "redis_backup": False,
            "redis_file": None,
            "redis_status": status,
            "redis_detail": detail,
            "warning": message,
        }

    if not any((client_dir / name).is_file() for name in COMPOSE_FILENAMES):
        return skipped("skipped", "no docker-compose.yml in client directory")
    if shutil.which("docker") is None:
        return skipped("unavailable", "docker binary not found on PATH")

    password = os.environ.get("REDIS_PASSWORD", "").strip()
    if not password:
        password = _read_env_file(client_dir / ".env").get("REDIS_PASSWORD", "").strip()
    process_env = os.environ.copy()
    if password:
        process_env["REDISCLI_AUTH"] = password

    save_command = ["docker", "compose", "exec", "-T"]
    if password:
        # Forward REDISCLI_AUTH from the process environment without putting
        # the secret in argv.
        save_command += ["-e", "REDISCLI_AUTH"]
    save_command += ["redis", "redis-cli", "--no-auth-warning", "SAVE"]
    try:
        save = subprocess.run(
            save_command,
            cwd=client_dir,
            env=process_env,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return skipped("failed", f"redis SAVE failed ({type(exc).__name__})")
    if save.returncode != 0:
        return skipped("failed", f"redis SAVE failed ({_command_detail(save)})")

    redis_path = destination / "redis.rdb"
    try:
        redis_path.unlink()
    except FileNotFoundError:
        pass
    try:
        copy = subprocess.run(
            [
                "docker",
                "compose",
                "cp",
                "redis:/data/dump.rdb",
                str(redis_path),
            ],
            cwd=client_dir,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        try:
            redis_path.unlink()
        except FileNotFoundError:
            pass
        return skipped("failed", f"redis dump copy failed ({type(exc).__name__})")
    if copy.returncode != 0 or not redis_path.is_file():
        try:
            redis_path.unlink()
        except FileNotFoundError:
            pass
        detail = _command_detail(copy) if copy.returncode != 0 else "dump.rdb missing"
        return skipped("failed", f"redis dump copy failed ({detail})")

    return {
        "redis_backup": True,
        "redis_file": "redis.rdb",
        "redis_status": "ok",
        "redis_detail": None,
        "warning": None,
    }


def _utc_timestamp() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace(
        "+00:00", "Z"
    )


def backup(
    client_dir: str | os.PathLike[str],
    dest: str | os.PathLike[str],
    *,
    include_redis: bool = True,
    require_redis: bool = False,
) -> dict[str, Any]:
    """Back up client SQLite databases and optionally Redis to dest."""
    client_path = Path(client_dir)
    destination = Path(dest)
    if not client_path.is_dir():
        raise BackupError(f"client directory not found: {client_path}")
    if destination.exists() and not destination.is_dir():
        raise BackupError(f"backup destination is not a directory: {destination}")
    destination.mkdir(parents=True, exist_ok=True)

    entries: list[dict[str, Any]] = []
    warnings: list[str] = []
    for source in discover_databases(client_path):
        relative = source.relative_to(client_path)
        target = destination / relative
        _snapshot_sqlite(source, target)
        entries.append(
            {
                "path": relative.as_posix(),
                "size": target.stat().st_size,
                "sha256": _sha256(target),
            }
        )

    if include_redis:
        redis_info = _snapshot_redis(client_path, destination, require_redis)
    else:
        redis_info = {
            "redis_backup": False,
            "redis_file": None,
            "redis_status": "disabled",
            "redis_detail": "disabled by option",
            "warning": None,
        }
    if redis_info.get("warning"):
        warnings.append(redis_info["warning"])

    manifest: dict[str, Any] = {
        "version": 1,
        "timestamp": _utc_timestamp(),
        "files": entries,
        "total_size": sum(entry["size"] for entry in entries),
        "redis_backup": bool(redis_info["redis_backup"]),
        "redis_file": redis_info["redis_file"],
        "redis_status": redis_info["redis_status"],
        "warnings": warnings,
    }
    _atomic_write_text(
        destination / "manifest.json", json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    )
    return manifest


def _safe_relative(raw: Any) -> Path:
    if not isinstance(raw, str) or not raw:
        raise BackupError("invalid manifest.json: empty or non-string file path")
    path = Path(raw)
    if path.is_absolute() or ".." in path.parts:
        raise BackupError(f"invalid manifest.json: unsafe path {raw!r}")
    return path


def _load_manifest(source: Path) -> dict[str, Any]:
    if not source.is_dir():
        raise BackupError(f"backup directory not found: {source}")
    manifest_path = source / "manifest.json"
    if not manifest_path.is_file():
        raise BackupError(f"manifest.json not found in backup directory: {source}")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BackupError(f"invalid manifest.json: {exc}") from exc
    if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), list):
        raise BackupError("invalid manifest.json: missing files list")
    return manifest


def _restore_redis_rdb(
    client_dir: Path, redis_source: Path, deploy_to_container: bool
) -> dict[str, Any]:
    if deploy_to_container:
        compose_present = any(
            (client_dir / name).is_file() for name in COMPOSE_FILENAMES
        )
        if not compose_present:
            raise BackupError("cannot restore Redis: no docker-compose.yml in client")
        if shutil.which("docker") is None:
            raise BackupError("cannot restore Redis: docker binary not found on PATH")
        try:
            copy = subprocess.run(
                [
                    "docker",
                    "compose",
                    "cp",
                    str(redis_source),
                    "redis:/data/dump.rdb",
                ],
                cwd=client_dir,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if copy.returncode != 0:
                raise BackupError(
                    f"failed to copy Redis dump into container ({_command_detail(copy)})"
                )
            restart = subprocess.run(
                ["docker", "compose", "restart", "redis"],
                cwd=client_dir,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            if restart.returncode != 0:
                raise BackupError(
                    "failed to restart Redis after copying dump "
                    f"({_command_detail(restart)})"
                )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise BackupError(
                f"failed to restore Redis dump ({type(exc).__name__})"
            ) from exc
        print("Redis dump copied to the redis container and service restarted")
        return {"redis_restored": True, "redis_file": str(redis_source)}

    target = client_dir / "backup_restore_redis.rdb"
    try:
        shutil.copy2(redis_source, target)
    except OSError as exc:
        raise BackupError(f"failed to copy Redis dump: {exc}") from exc
    print(f"Redis dump copied to {target}")
    print(
        "Redis was not restored automatically. Stop the stack, then load it with:\n"
        "  cd client && docker compose cp backup_restore_redis.rdb "
        "redis:/data/dump.rdb && docker compose restart redis"
    )
    return {"redis_restored": False, "redis_file": str(target)}


def restore(
    client_dir: str | os.PathLike[str],
    source: str | os.PathLike[str],
    yes: bool = False,
    *,
    restore_redis: bool = False,
) -> dict[str, Any]:
    """Restore SQLite/Chroma files from a backup directory into client_dir."""
    client_path = Path(client_dir)
    source_path = Path(source)
    if not client_path.is_dir():
        raise BackupError(f"client directory not found: {client_path}")
    manifest = _load_manifest(source_path)

    checked: list[tuple[Path, Path]] = []
    for entry in manifest["files"]:
        if not isinstance(entry, dict) or "path" not in entry:
            raise BackupError("invalid manifest.json: malformed file entry")
        relative = _safe_relative(entry["path"])
        backup_file = source_path / relative
        if not backup_file.is_file():
            raise BackupError(f"backup file missing: {relative.as_posix()}")
        size = entry.get("size")
        if isinstance(size, int) and backup_file.stat().st_size != size:
            raise BackupError(
                f"backup file size mismatch for {relative.as_posix()}"
            )
        expected_hash = entry.get("sha256")
        if isinstance(expected_hash, str) and _sha256(backup_file) != expected_hash:
            raise BackupError(
                f"backup file checksum mismatch for {relative.as_posix()}"
            )
        checked.append((relative, backup_file))

    if not yes:
        if not sys.stdin.isatty():
            raise BackupError(
                "refusing to restore without --yes in a non-interactive session"
            )
        print(f"Restore {len(checked)} SQLite file(s) from {source_path} into {client_path}?")
        print("Stop the DORF stack first (for example: just down).")
        try:
            answer = input("Continue? [y/N] ")
        except EOFError:
            answer = ""
        if answer.strip().lower() not in {"y", "yes"}:
            raise BackupError("restore cancelled")
    else:
        print("Note: stop the DORF stack (for example: just down) before restoring.")

    restored: list[str] = []
    for relative, backup_file in checked:
        target = client_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target.with_name(f".{target.name}.restore.{os.getpid()}.tmp")
        try:
            shutil.copy2(backup_file, tmp_path)
            os.replace(tmp_path, target)
        except OSError as exc:
            try:
                tmp_path.unlink()
            except FileNotFoundError:
                pass
            raise BackupError(
                f"failed to restore {relative.as_posix()}: {exc}"
            ) from exc
        for suffix in ("-wal", "-shm"):
            try:
                Path(str(target) + suffix).unlink()
            except FileNotFoundError:
                pass
        restored.append(relative.as_posix())
        print(f"restored {relative.as_posix()}")

    redis_result: dict[str, Any] = {
        "redis_restored": False,
        "redis_file": None,
    }
    redis_name = manifest.get("redis_file")
    if manifest.get("redis_backup") and isinstance(redis_name, str):
        try:
            redis_relative = _safe_relative(redis_name)
        except BackupError:
            redis_relative = None
        if redis_relative is not None:
            redis_source = source_path / redis_relative
            if redis_source.is_file():
                redis_result = _restore_redis_rdb(
                    client_path, redis_source, restore_redis
                )

    return {"restored": restored, **redis_result}


def _default_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _default_destination(root: Path) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%SZ")
    base = root / "backups" / f"dorf-{stamp}"
    candidate = base
    counter = 2
    while candidate.exists():
        candidate = base.with_name(f"{base.name}-{counter}")
        counter += 1
    return candidate


def main(argv: list[str] | None = None, root: str | os.PathLike[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--root", type=Path, default=None, help="repository root")
    subparsers = parser.add_subparsers(dest="command", required=True)

    backup_parser = subparsers.add_parser("backup", help="back up client data")
    backup_parser.add_argument(
        "dest",
        nargs="?",
        default=None,
        help="backup directory (default: backups/dorf-<UTC timestamp>)",
    )
    backup_parser.add_argument(
        "--no-redis", action="store_true", help="skip the Redis snapshot"
    )
    backup_parser.add_argument(
        "--require-redis",
        action="store_true",
        help="fail when the Redis snapshot cannot be taken",
    )
    backup_parser.add_argument("--root", type=Path, default=argparse.SUPPRESS)

    restore_parser = subparsers.add_parser("restore", help="restore client data")
    restore_parser.add_argument("source", help="backup directory")
    restore_parser.add_argument(
        "-y", "--yes", action="store_true", help="do not prompt for confirmation"
    )
    restore_parser.add_argument(
        "--restore-redis",
        action="store_true",
        help="copy redis.rdb into the container and restart Redis",
    )
    restore_parser.add_argument("--root", type=Path, default=argparse.SUPPRESS)

    args = parser.parse_args(argv)
    if root is None:
        root_path = getattr(args, "root", None) or _default_root()
    else:
        root_path = Path(root)
    root_path = Path(root_path)
    client_path = root_path / "client"

    try:
        if args.command == "backup":
            raw_dest = args.dest
            if raw_dest is None or not str(raw_dest).strip():
                destination = _default_destination(root_path)
            else:
                destination = Path(str(raw_dest)).expanduser()
            manifest = backup(
                client_path,
                destination,
                include_redis=not args.no_redis,
                require_redis=args.require_redis,
            )
            print(f"Backup written to {destination}")
            print(
                f"SQLite files: {len(manifest['files'])}; "
                f"Redis backup: {'yes' if manifest['redis_backup'] else 'no'}"
            )
            return 0

        if args.command == "restore":
            result = restore(
                client_path,
                Path(args.source).expanduser(),
                yes=args.yes,
                restore_redis=args.restore_redis,
            )
            print(f"Restored {len(result['restored'])} SQLite file(s)")
            return 0
    except (BackupError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    parser.error(f"unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
