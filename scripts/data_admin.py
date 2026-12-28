#!/usr/bin/env python3
"""Export, import, reset, and inspect DORF SQLite datasets.

This tool runs from the repository root with the system Python interpreter and
does not load client/.env credentials. Destructive operations create a
consistent SQLite backup under client/backups/pre-data-admin/<timestamp>/
before touching data, require confirmation (or --yes in non-interactive use),
and roll back on failure.

Scopes: xp, emoji, factions, quotes, macros, all. Guild filtering
(--guild-id) applies only to tables with a guild_id column (quotes and
macros); installation-wide tables are always included in full. Legacy rows
with guild_id IS NULL are preserved by guild-filtered resets/imports.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
CLIENT_DIR = REPO_ROOT / "client"
if str(CLIENT_DIR) not in sys.path:
    sys.path.insert(0, str(CLIENT_DIR))

from bot import data_admin as core  # noqa: E402


def _add_common(parser: argparse.ArgumentParser, *, suppress: bool) -> None:
    default = argparse.SUPPRESS if suppress else None
    parser.add_argument(
        "--client-dir",
        type=Path,
        default=default,
        help="client data directory (default: repository client/)",
    )
    parser.add_argument(
        "--backup-dir",
        type=Path,
        default=default,
        help="exact backup directory for reset/import (default: client/backups/pre-data-admin/<timestamp>/)",
    )
    parser.add_argument(
        "--guild-id",
        type=int,
        default=default,
        help="filter guild-scoped tables (quotes/macros) to this guild ID",
    )
    parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        default=argparse.SUPPRESS if suppress else False,
        help="do not prompt for confirmation",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=argparse.SUPPRESS if suppress else False,
        help="validate/preview without modifying data or creating backups",
    )


def _selected_scopes(
    args: argparse.Namespace,
    *,
    required: bool,
    default: Any = None,
) -> tuple[str, ...] | None:
    parts: list[str] = []
    positional = getattr(args, "scope", None)
    if positional:
        parts.append(positional)
    options = getattr(args, "scope_opts", None) or []
    parts.extend(options)
    if not parts:
        if required:
            raise core.DataAdminValidationError(
                "a scope is required; choose from "
                + ", ".join(core.SCOPES)
                + ", or all"
            )
        if default is None:
            return None
        return core.resolve_scopes(default)
    return core.resolve_scopes(parts)


def _load_payload(path: Path) -> Any:
    if not path.is_file():
        raise core.DataAdminError(f"import file not found: {path.name}")
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise core.DataAdminError(
            f"could not read import file ({type(exc).__name__})"
        ) from exc
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise core.DataAdminValidationError("import file is not valid JSON") from exc


def _confirm(args: argparse.Namespace, prompt: str, action: str) -> None:
    if getattr(args, "yes", False):
        return
    if not sys.stdin.isatty():
        raise core.DataAdminError(
            f"refusing to {action} without --yes in a non-interactive session"
        )
    print(prompt)
    try:
        answer = input("Continue? [y/N] ")
    except EOFError:
        answer = ""
    if answer.strip().lower() not in {"y", "yes"}:
        raise core.DataAdminError(f"{action} cancelled")


def _format_counts(counts: dict[str, dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    for scope in sorted(counts):
        table_parts = []
        for table in sorted(counts[scope]):
            value = counts[scope][table]
            if isinstance(value, dict):
                bits = [f"{key}={count}" for key, count in sorted(value.items()) if count]
                if not bits:
                    bits = ["0"]
                table_parts.append(f"{table}(" + ",".join(bits) + ")")
            else:
                table_parts.append(f"{table}({value})")
        lines.append(f"  {scope}: " + ", ".join(table_parts))
    return lines


def _print_import_summary(result: dict[str, Any], *, preview: bool = False) -> None:
    label = "Import preview" if preview else "Import complete"
    print(
        f"{label}: scopes={','.join(result['scopes'])} mode={result['mode']} "
        f"guild_filter={result['guild_id']} source={result['source']}"
    )
    totals = result["totals"]
    print(
        f"Totals: imported={totals['imported']} skipped={totals['skipped']} "
        f"deleted={totals['deleted']}"
    )
    print("Tables:")
    for line in _format_counts(result["counts"]):
        print(line)
    for warning in result.get("warnings", []):
        print(f"Warning: {warning}", file=sys.stderr)
    if result.get("backups"):
        print(f"Backups: {result.get('backup_dir')}")
        for path in result["backups"]:
            print(f"  {Path(path).name}")


def _print_reset_summary(result: dict[str, Any], *, preview: bool = False) -> None:
    label = "Reset preview" if preview else "Reset complete"
    print(
        f"{label}: scopes={','.join(result['scopes'])} "
        f"guild_filter={result['guild_id']}"
    )
    print(f"Rows deleted: {result['totals']['deleted']}")
    print("Tables:")
    for line in _format_counts(result["counts"]):
        print(line)
    for warning in result.get("warnings", []):
        print(f"Warning: {warning}", file=sys.stderr)
    if result.get("backups"):
        print(f"Backups: {result.get('backup_dir')}")
        for path in result["backups"]:
            print(f"  {Path(path).name}")


def _print_status(result: dict[str, Any]) -> None:
    print(
        f"Data status (guild_filter={result['guild_id']}): "
        f"backups={result['backup']['count']} latest={result['backup']['latest']}"
    )
    for scope in core.SCOPES:
        if scope not in result["scopes"]:
            continue
        entry = result["scopes"][scope]
        rows = " ".join(
            f"{table}={count}" for table, count in sorted(entry["row_counts"].items())
        )
        schema = entry["schema"]
        problems = f" problems={len(schema['problems'])}" if schema["problems"] else ""
        print(
            f"{scope}: {entry['database']} exists={'yes' if entry['exists'] else 'no'} "
            f"size={entry['size_bytes']} rows=[{rows}] total={entry['total_rows']} "
            f"schema={schema['applied']}/{schema['applied'] + schema['pending']} "
            f"pending={schema['pending']}{problems} "
            f"latest_backup={entry['latest_backup'] or 'none'}"
        )
    for warning in result.get("warnings", []):
        print(f"Warning: {warning}", file=sys.stderr)


def _export_command(args: argparse.Namespace, client_dir: Path) -> int:
    scopes = _selected_scopes(args, required=False, default="all")
    payload = core.export_data(
        client_dir,
        scopes,
        guild_id=args.guild_id,
        source="cli",
    )
    raw = core.serialize_export(payload)
    out = getattr(args, "out", None)
    if out is None or str(out) == "-":
        sys.stdout.write(raw.decode("utf-8"))
        return 0
    core.write_export_file(out, raw)
    rows = sum(
        len(table["rows"])
        for dataset in payload["datasets"].values()
        for table in dataset["tables"].values()
    )
    print(
        f"Exported {rows} row(s) from {','.join(payload['scopes'])} to {out}"
    )
    for warning in payload.get("warnings", []):
        print(f"Warning: {warning}", file=sys.stderr)
    return 0


def _import_command(args: argparse.Namespace, client_dir: Path) -> int:
    payload = _load_payload(args.in_path)
    selected = _selected_scopes(args, required=False)
    kwargs = {
        "guild_id": args.guild_id,
        "replace": bool(args.replace),
        "scopes": selected,
    }
    preview = core.plan_import(client_dir, payload, **kwargs)
    if args.dry_run:
        _print_import_summary(preview, preview=True)
        return 0
    prompt = (
        f"Import {','.join(preview['scopes'])} data in {preview['mode']} mode "
        f"(guild_filter={preview['guild_id']}, imported={preview['totals']['imported']}, "
        f"deleted={preview['totals']['deleted']})? "
        "A backup will be created first."
    )
    _confirm(args, prompt, "import data")
    result = core.import_data(
        client_dir,
        payload,
        backup_dir=args.backup_dir,
        **kwargs,
    )
    _print_import_summary(result)
    return 0


def _reset_command(args: argparse.Namespace, client_dir: Path) -> int:
    scopes = _selected_scopes(args, required=True)
    preview = core.reset_data(
        client_dir,
        scopes,
        guild_id=args.guild_id,
        dry_run=True,
    )
    if args.dry_run:
        _print_reset_summary(preview, preview=True)
        return 0
    prompt = (
        f"Delete {preview['totals']['deleted']} row(s) from "
        f"{','.join(preview['scopes'])} (guild_filter={preview['guild_id']})? "
        "A backup will be created first."
    )
    _confirm(args, prompt, "reset data")
    result = core.reset_data(
        client_dir,
        scopes,
        guild_id=args.guild_id,
        backup_dir=args.backup_dir,
    )
    _print_reset_summary(result)
    return 0


def _status_command(args: argparse.Namespace, client_dir: Path) -> int:
    scopes = _selected_scopes(args, required=False, default="all")
    result = core.status(
        client_dir,
        scopes,
        guild_id=args.guild_id,
        backup_dir=args.backup_dir,
    )
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        _print_status(result)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _add_common(parser, suppress=False)
    subparsers = parser.add_subparsers(dest="command", required=True)

    export_parser = subparsers.add_parser(
        "export", help="export selected scopes to JSON"
    )
    _add_common(export_parser, suppress=True)
    export_parser.add_argument("scope", nargs="?", default=None, help="scope (default all)")
    export_parser.add_argument(
        "--scope",
        dest="scope_opts",
        action="append",
        default=None,
        help="scope name; repeat or comma-separate",
    )
    export_parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="output JSON path (default stdout; use - for stdout)",
    )

    import_parser = subparsers.add_parser(
        "import", help="import a JSON export (merge/upsert by default)"
    )
    _add_common(import_parser, suppress=True)
    import_parser.add_argument(
        "--in",
        dest="in_path",
        type=Path,
        required=True,
        help="input export JSON path",
    )
    import_parser.add_argument(
        "--scope",
        dest="scope_opts",
        action="append",
        default=None,
        help="import only this scope from the export; repeat or comma-separate",
    )
    import_parser.add_argument(
        "--replace",
        action="store_true",
        help="replace selected scope rows instead of merging/upserting",
    )

    reset_parser = subparsers.add_parser(
        "reset", help="delete rows in selected scopes (backup first)"
    )
    _add_common(reset_parser, suppress=True)
    reset_parser.add_argument("scope", nargs="?", default=None, help="scope or all")
    reset_parser.add_argument(
        "--scope",
        dest="scope_opts",
        action="append",
        default=None,
        help="scope name; repeat or comma-separate",
    )

    status_parser = subparsers.add_parser(
        "status", help="show row counts, sizes and schema/backup info"
    )
    _add_common(status_parser, suppress=True)
    status_parser.add_argument("scope", nargs="?", default=None, help="scope (default all)")
    status_parser.add_argument(
        "--scope",
        dest="scope_opts",
        action="append",
        default=None,
        help="scope name; repeat or comma-separate",
    )
    status_parser.add_argument("--json", action="store_true", help="output JSON")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    client_dir = Path(args.client_dir).expanduser() if args.client_dir else CLIENT_DIR
    backup_dir = Path(args.backup_dir).expanduser() if args.backup_dir else None
    args.backup_dir = backup_dir
    try:
        if args.command == "export":
            return _export_command(args, client_dir)
        if args.command == "import":
            return _import_command(args, client_dir)
        if args.command == "reset":
            return _reset_command(args, client_dir)
        if args.command == "status":
            return _status_command(args, client_dir)
    except core.DataAdminValidationError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except (core.DataAdminError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    parser.error(f"unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
