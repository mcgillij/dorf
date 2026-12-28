"""Shared data administration for DORF SQLite datasets.

This module is intentionally standard-library-only at import time (aside from
``bot.migrations``, which is also standard-library-only). Both the root CLI
``scripts/data_admin.py`` and the Discord cog ``bot.data_admin_cog`` use it, so
exports, imports and resets behave the same everywhere and the CLI works
without loading bot configuration or reading ``.env`` credentials.

Datasets are the five user/admin data stores under ``client/``:

* ``xp``: ``xp_users.db`` / ``user_xp`` (``level_roles`` is configuration and
  is left untouched by export/import/reset)
* ``emoji``: ``emojis.db`` / ``emoji_usage``, ``emoji_daily``,
  ``emoji_daily_user`` (installation-wide; no guild column)
* ``factions``: ``faction_data.db`` / ``factions``, ``user_factions``,
  ``faction_scores``, ``war_history``, ``war_state``, ``war_announcements``,
  ``war_matches``, ``faction_optouts`` (installation-wide)
* ``quotes``: ``quotes.db`` / ``quotes`` (guild-scoped when ``guild_id`` is set)
* ``macros``: ``macros.db`` / ``macros`` (guild-scoped when ``guild_id`` is set)

Guild filtering only applies to tables whose schema contains ``guild_id``.
Installation-wide tables are always included in full. Guild filtering never
deletes or exports legacy rows with ``guild_id IS NULL``.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import tempfile
import uuid
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

try:  # pragma: no cover - exercised indirectly from the root script
    from bot import migrations as _migrations
except ModuleNotFoundError:  # pragma: no cover - allows direct script loading
    _client_dir = str(Path(__file__).resolve().parents[1])
    if _client_dir not in sys.path:
        sys.path.insert(0, _client_dir)
    from bot import migrations as _migrations

EXPORT_FORMAT = "dorf-data-export"
EXPORT_SCHEMA_VERSION = 1
MAX_EXPORT_BYTES = 8 * 1024 * 1024
BACKUP_SUBDIR = Path("backups") / "pre-data-admin"
SCOPES = ("xp", "emoji", "factions", "quotes", "macros")
ALL_SCOPE = "all"
_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class DataAdminError(RuntimeError):
    """Base error for data export/import/reset operations."""


class DataAdminValidationError(DataAdminError):
    """Input JSON or target schema failed validation before any write."""


class DataAdminBackupError(DataAdminError):
    """The pre-operation backup could not be created."""


@dataclass(frozen=True)
class TableSpec:
    name: str
    order_by: tuple[str, ...] = ()


@dataclass(frozen=True)
class ScopeSpec:
    scope: str
    database: str
    migrations: tuple[_migrations.Migration, ...]
    tables: tuple[TableSpec, ...]


@dataclass(frozen=True)
class ColumnInfo:
    name: str
    declared_type: str
    notnull: bool
    pk: bool
    has_default: bool


# Exact copy of LEVEL_ROLE_MIGRATIONS v2 from bot/leveling.py. The local
# migration keeps level_roles configuration intact; the xp dataset itself
# only exports/imports/resets user_xp rows.
_LEVEL_ROLE_MIGRATION = _migrations.Migration(
    2,
    "create_level_roles",
    sql="""
            CREATE TABLE IF NOT EXISTS level_roles (
                level INTEGER PRIMARY KEY,
                role_id INTEGER NOT NULL,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """,
)

# This is an exact copy of FACTION_CONTROL_MIGRATIONS from bot/faction.py.
# The migration ledger checksums existing migrations, so the SQL text must
# stay identical. Keeping it here lets the CLI and cog initialize a fresh
# faction database without importing Discord/faction code.
_FACTION_CONTROL_MIGRATIONS = (
    _migrations.Migration(
        8,
        "add_faction_controls_and_war_matches",
        sql="""
            ALTER TABLE war_state ADD COLUMN ends_at TEXT;
            ALTER TABLE war_history ADD COLUMN war_match_id INTEGER;
            CREATE TABLE IF NOT EXISTS war_matches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                started_at TEXT NOT NULL,
                ended_at TEXT NOT NULL,
                end_reason TEXT NOT NULL DEFAULT 'expired',
                winner_faction_id INTEGER,
                winner_name TEXT,
                winner_symbol TEXT,
                scores_json TEXT NOT NULL DEFAULT '[]'
            );
            CREATE INDEX IF NOT EXISTS idx_war_matches_ended
                ON war_matches(ended_at);
            CREATE INDEX IF NOT EXISTS idx_war_history_match
                ON war_history(war_match_id);
            CREATE TABLE IF NOT EXISTS faction_optouts (
                user_id INTEGER PRIMARY KEY,
                opted_out_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """,
    ),
)

SCOPE_SPECS: dict[str, ScopeSpec] = {
    "xp": ScopeSpec(
        "xp",
        "xp_users.db",
        _migrations.LEVELING_MIGRATIONS + (_LEVEL_ROLE_MIGRATION,),
        (TableSpec("user_xp", ("user_id",)),),
    ),
    "emoji": ScopeSpec(
        "emoji",
        "emojis.db",
        _migrations.EMOJI_MIGRATIONS,
        (
            TableSpec("emoji_usage", ("user_id", "emoji")),
            TableSpec("emoji_daily", ("emoji", "day")),
            TableSpec("emoji_daily_user", ("user_id", "emoji", "day")),
        ),
    ),
    "factions": ScopeSpec(
        "factions",
        "faction_data.db",
        _migrations.FACTION_MIGRATIONS + _FACTION_CONTROL_MIGRATIONS,
        (
            TableSpec("factions", ("id",)),
            TableSpec("user_factions", ("user_id",)),
            TableSpec("faction_scores", ("faction_id", "emoji")),
            TableSpec("war_history", ("id",)),
            TableSpec("war_state", ("id",)),
            TableSpec("war_announcements", ("started_at",)),
            TableSpec("war_matches", ("id",)),
            TableSpec("faction_optouts", ("user_id",)),
        ),
    ),
    "quotes": ScopeSpec(
        "quotes",
        "quotes.db",
        _migrations.QUOTES_MIGRATIONS,
        (TableSpec("quotes", ("id",)),),
    ),
    "macros": ScopeSpec(
        "macros",
        "macros.db",
        _migrations.MACROS_MIGRATIONS,
        (TableSpec("macros", ("id",)),),
    ),
}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_timestamp() -> str:
    return _utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")


def _backup_stamp() -> str:
    return _utc_now().strftime("%Y%m%dT%H%M%S.%fZ")


def resolve_scopes(scopes: Any = None) -> tuple[str, ...]:
    """Return canonical selected scopes, expanding ``all`` and comma lists."""
    if scopes is None:
        return SCOPES
    if isinstance(scopes, str):
        source_items = [scopes]
    else:
        try:
            source_items = list(scopes)
        except TypeError as exc:
            raise DataAdminValidationError("invalid scope selection") from exc
    raw = [
        token.strip().lower()
        for item in source_items
        for token in str(item).split(",")
        if token.strip()
    ]
    if not raw:
        raise DataAdminValidationError(
            f"no scope selected; choose from {', '.join(SCOPES)}, or all"
        )
    selected: set[str] = set()
    for item in raw:
        if item == ALL_SCOPE:
            selected.update(SCOPES)
        elif item in SCOPE_SPECS:
            selected.add(item)
        else:
            raise DataAdminValidationError(
                f"unknown scope {item!r}; choose from {', '.join(SCOPES)}, or all"
            )
    return tuple(scope for scope in SCOPES if scope in selected)


def _validate_guild_id(guild_id: Any) -> int | None:
    if guild_id is None:
        return None
    if isinstance(guild_id, bool):
        raise DataAdminValidationError("guild_id must be a positive integer or null")
    try:
        value = int(guild_id)
    except (TypeError, ValueError) as exc:
        raise DataAdminValidationError("guild_id must be a positive integer or null") from exc
    if value <= 0 or str(value) != str(guild_id):
        raise DataAdminValidationError("guild_id must be a positive integer or null")
    return value


def _require_client_dir(client_dir: str | os.PathLike[str]) -> Path:
    path = Path(client_dir)
    if not path.is_dir():
        raise DataAdminError(f"client directory not found: {path.name or path}")
    return path


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
        is not None
    )


def _table_columns(conn: sqlite3.Connection, table: str) -> dict[str, ColumnInfo]:
    rows = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    columns: dict[str, ColumnInfo] = {}
    for row in rows:
        columns[str(row[1])] = ColumnInfo(
            name=str(row[1]),
            declared_type=str(row[2] or ""),
            notnull=bool(row[3]),
            pk=bool(row[5]),
            has_default=row[4] is not None,
        )
    return columns


def _canonical_schema() -> dict[str, dict[str, dict[str, ColumnInfo]]]:
    """Derive canonical table columns by running scope migrations in memory."""
    result: dict[str, dict[str, dict[str, ColumnInfo]]] = {}
    for scope in SCOPES:
        spec = SCOPE_SPECS[scope]
        conn = sqlite3.connect(":memory:")
        try:
            _migrations.apply_migrations(
                conn,
                spec.migrations,
                spec.database,
                path=None,
                backup_dir=None,
            )
            tables: dict[str, dict[str, ColumnInfo]] = {}
            for table_spec in spec.tables:
                tables[table_spec.name] = _table_columns(conn, table_spec.name)
            result[scope] = tables
        finally:
            conn.close()
    return result


def _open_readonly(path: Path) -> sqlite3.Connection:
    uri = path.resolve().as_uri() + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    except sqlite3.Error as exc:
        raise DataAdminError(f"could not open database {path.name}") from exc
    conn.execute(f"PRAGMA busy_timeout={_migrations.BUSY_TIMEOUT_MS}")
    return conn


def _read_migrations(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    if not _table_exists(conn, "schema_migrations"):
        return []
    try:
        rows = conn.execute(
            "SELECT version, name FROM schema_migrations ORDER BY version"
        ).fetchall()
    except sqlite3.Error:
        return []
    return [{"version": int(version), "name": str(name)} for version, name in rows]


def _json_value(value: Any, *, scope: str, table: str, column: str) -> Any:
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise DataAdminError(
                f"{scope}.{table}.{column} contains a non-finite number and cannot be exported as JSON"
            )
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        raise DataAdminError(
            f"{scope}.{table}.{column} contains binary data; this dataset is not JSON-exportable"
        )
    raise DataAdminError(
        f"{scope}.{table}.{column} contains unsupported value type {type(value).__name__}"
    )


def _warn_guild_column_missing(
    warnings: list[str], scope: str, table: str, *, action: str
) -> None:
    warnings.append(
        f"{scope}.{table} has no guild_id column; guild filter skipped this legacy table ({action})"
    )


def export_data(
    client_dir: str | os.PathLike[str],
    scopes: Any = None,
    *,
    guild_id: int | None = None,
    source: str = "cli",
) -> dict[str, Any]:
    """Read selected datasets from SQLite and return a deterministic JSON dict."""
    client_path = _require_client_dir(client_dir)
    selected = resolve_scopes(scopes)
    guild = _validate_guild_id(guild_id)
    canonical = _canonical_schema()
    warnings: list[str] = []
    datasets: dict[str, Any] = {}

    for scope in selected:
        spec = SCOPE_SPECS[scope]
        db_path = client_path / spec.database
        db_present = db_path.is_file()
        migrations: list[dict[str, Any]] = []
        tables: dict[str, Any] = {}
        if db_present:
            try:
                conn = _open_readonly(db_path)
            except DataAdminError:
                raise
            with closing(conn):
                try:
                    migrations = _read_migrations(conn)
                    for table_spec in spec.tables:
                        table = table_spec.name
                        if not _table_exists(conn, table):
                            warnings.append(
                                f"{scope}.{table} is missing from {spec.database}; exported as empty"
                            )
                            columns = list(canonical[scope][table].keys())
                            tables[table] = {
                                "columns": columns,
                                "rows": [],
                                "present": False,
                            }
                            continue
                        columns = list(_table_columns(conn, table).keys())
                        if not columns:
                            tables[table] = {
                                "columns": [],
                                "rows": [],
                                "present": True,
                            }
                            continue
                        column_sql = ", ".join(f'"{name}"' for name in columns)
                        where_sql = ""
                        params: list[Any] = []
                        canonical_guild = "guild_id" in canonical[scope][table]
                        if guild is not None and canonical_guild:
                            if "guild_id" in columns:
                                where_sql = ' WHERE "guild_id" = ?'
                                params.append(guild)
                            else:
                                _warn_guild_column_missing(
                                    warnings,
                                    scope,
                                    table,
                                    action="export",
                                )
                                tables[table] = {
                                    "columns": columns,
                                    "rows": [],
                                    "present": True,
                                }
                                continue
                        order_sql = ", ".join(f'"{name}"' for name in columns)
                        query = (
                            f'SELECT {column_sql} FROM "{table}"'
                            f"{where_sql} ORDER BY {order_sql}"
                        )
                        rows = [
                            [
                                _json_value(
                                    value,
                                    scope=scope,
                                    table=table,
                                    column=columns[index],
                                )
                                for index, value in enumerate(row)
                            ]
                            for row in conn.execute(query, params).fetchall()
                        ]
                        tables[table] = {
                            "columns": columns,
                            "rows": rows,
                            "present": True,
                        }
                except sqlite3.Error as exc:
                    raise DataAdminError(
                        f"failed to export {spec.database} ({type(exc).__name__})"
                    ) from exc
        else:
            warnings.append(f"{spec.database} is missing; exported empty {scope} dataset")
            for table_spec in spec.tables:
                table = table_spec.name
                tables[table] = {
                    "columns": list(canonical[scope][table].keys()),
                    "rows": [],
                    "present": False,
                }
        datasets[scope] = {
            "database": spec.database,
            "migrations": migrations,
            "tables": tables,
        }

    return {
        "format": EXPORT_FORMAT,
        "schema_version": EXPORT_SCHEMA_VERSION,
        "exported_at": _utc_timestamp(),
        "source": str(source),
        "scopes": list(selected),
        "guild_id": guild,
        "warnings": sorted(warnings),
        "datasets": datasets,
    }


def serialize_export(payload: dict[str, Any]) -> bytes:
    """Serialize an export payload deterministically as UTF-8 JSON."""
    try:
        text = json.dumps(
            payload,
            indent=2,
            sort_keys=True,
            ensure_ascii=False,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise DataAdminError("export payload could not be serialized as JSON") from exc
    return (text + "\n").encode("utf-8")


def write_export_file(path: str | os.PathLike[str], raw: bytes) -> Path:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{destination.name}.", suffix=".tmp", dir=str(destination.parent)
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, destination)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise
    return destination


def _json_type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    return type(value).__name__


def _affinity(declared_type: str) -> str:
    upper = (declared_type or "").upper()
    if "INT" in upper:
        return "INTEGER"
    if any(token in upper for token in ("CHAR", "CLOB", "TEXT")):
        return "TEXT"
    if "BLOB" in upper or not upper:
        return "ANY"
    if any(token in upper for token in ("REAL", "FLOA", "DOUB")):
        return "REAL"
    return "NUMERIC"


def _validate_column_value(
    value: Any,
    column: ColumnInfo,
    *,
    scope: str,
    table: str,
    row_index: int,
) -> None:
    location = f"{scope}.{table} row {row_index + 1} column {column.name!r}"
    if isinstance(value, (dict, list)):
        raise DataAdminValidationError(f"{location}: expected scalar, got {_json_type_name(value)}")
    if isinstance(value, bool):
        raise DataAdminValidationError(f"{location}: booleans are not accepted")
    if value is None:
        if column.notnull or column.pk:
            raise DataAdminValidationError(f"{location}: null is not allowed")
        return
    if isinstance(value, float) and not math.isfinite(value):
        raise DataAdminValidationError(f"{location}: non-finite numbers are not allowed")
    affinity = _affinity(column.declared_type)
    label = column.declared_type or "ANY"
    if affinity == "INTEGER":
        if not isinstance(value, int):
            raise DataAdminValidationError(
                f"{location}: expected {label} integer, got {_json_type_name(value)}"
            )
    elif affinity == "REAL":
        if not isinstance(value, (int, float)):
            raise DataAdminValidationError(
                f"{location}: expected {label} number, got {_json_type_name(value)}"
            )
    elif affinity == "TEXT":
        if not isinstance(value, str):
            raise DataAdminValidationError(
                f"{location}: expected {label} string, got {_json_type_name(value)}"
            )
    elif affinity == "NUMERIC":
        if not isinstance(value, (int, float, str)):
            raise DataAdminValidationError(
                f"{location}: expected {label} value, got {_json_type_name(value)}"
            )
    else:
        if not isinstance(value, (int, float, str)):
            raise DataAdminValidationError(
                f"{location}: expected scalar value, got {_json_type_name(value)}"
            )


def _validate_shape(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise DataAdminValidationError("export payload must be a JSON object")
    allowed_top = {
        "format",
        "schema_version",
        "exported_at",
        "source",
        "scopes",
        "guild_id",
        "warnings",
        "datasets",
    }
    unexpected = sorted(set(payload) - allowed_top)
    if unexpected:
        raise DataAdminValidationError(
            f"export payload has unexpected field(s): {', '.join(str(item) for item in unexpected)}"
        )
    if payload.get("format") != EXPORT_FORMAT:
        raise DataAdminValidationError(
            f"unsupported export format (expected {EXPORT_FORMAT!r})"
        )
    version = payload.get("schema_version")
    if isinstance(version, bool) or not isinstance(version, int):
        raise DataAdminValidationError("schema_version must be an integer")
    if version != EXPORT_SCHEMA_VERSION:
        raise DataAdminValidationError(
            f"unsupported export schema_version {version}; expected {EXPORT_SCHEMA_VERSION}"
        )
    exported_at = payload.get("exported_at")
    if not isinstance(exported_at, str) or not exported_at.strip():
        raise DataAdminValidationError("exported_at must be a non-empty string")
    source = payload.get("source")
    if not isinstance(source, str) or not source.strip():
        raise DataAdminValidationError("source must be a non-empty string")
    scopes_raw = payload.get("scopes")
    if not isinstance(scopes_raw, list) or not scopes_raw:
        raise DataAdminValidationError("scopes must be a non-empty list")
    if any(not isinstance(item, str) for item in scopes_raw):
        raise DataAdminValidationError("scopes must contain only strings")
    scopes = resolve_scopes(scopes_raw)
    if len(set(scopes_raw)) != len(scopes_raw):
        raise DataAdminValidationError("scopes must not contain duplicates")
    if set(scopes_raw) != set(scopes):
        raise DataAdminValidationError("scopes must list known scope names only")
    raw_guild = payload.get("guild_id")
    guild_id = _validate_guild_id(raw_guild)
    warnings = payload.get("warnings", [])
    if not isinstance(warnings, list) or any(not isinstance(item, str) for item in warnings):
        raise DataAdminValidationError("warnings must be a list of strings")
    datasets = payload.get("datasets")
    if not isinstance(datasets, dict):
        raise DataAdminValidationError("datasets must be an object")
    if set(datasets) != set(scopes):
        raise DataAdminValidationError("datasets keys must match the selected scopes")
    normalized_datasets: dict[str, Any] = {}
    for scope in scopes:
        spec = SCOPE_SPECS[scope]
        dataset = datasets[scope]
        if not isinstance(dataset, dict):
            raise DataAdminValidationError(f"{scope} dataset must be an object")
        allowed_dataset = {"database", "migrations", "tables"}
        extra = sorted(set(dataset) - allowed_dataset)
        if extra:
            raise DataAdminValidationError(
                f"{scope} dataset has unexpected field(s): {', '.join(str(item) for item in extra)}"
            )
        if dataset.get("database") != spec.database:
            raise DataAdminValidationError(
                f"{scope} dataset database must be {spec.database!r}"
            )
        migrations = dataset.get("migrations", [])
        if not isinstance(migrations, list):
            raise DataAdminValidationError(f"{scope} migrations must be a list")
        for item in migrations:
            if (
                not isinstance(item, dict)
                or isinstance(item.get("version"), bool)
                or not isinstance(item.get("version"), int)
                or not isinstance(item.get("name"), str)
            ):
                raise DataAdminValidationError(f"{scope} migrations contains an invalid entry")
        tables = dataset.get("tables")
        if not isinstance(tables, dict):
            raise DataAdminValidationError(f"{scope} tables must be an object")
        expected_tables = {table.name for table in spec.tables}
        if set(tables) != expected_tables:
            raise DataAdminValidationError(
                f"{scope} tables must match the known tables for that scope"
            )
        normalized_tables: dict[str, Any] = {}
        for table_spec in spec.tables:
            table = table_spec.name
            entry = tables[table]
            if not isinstance(entry, dict):
                raise DataAdminValidationError(f"{scope}.{table} must be an object")
            allowed_table = {"columns", "rows", "present"}
            extra = sorted(set(entry) - allowed_table)
            if extra:
                raise DataAdminValidationError(
                    f"{scope}.{table} has unexpected field(s): {', '.join(str(item) for item in extra)}"
                )
            columns = entry.get("columns")
            if not isinstance(columns, list) or not columns:
                raise DataAdminValidationError(
                    f"{scope}.{table} columns must be a non-empty list"
                )
            if any(
                not isinstance(column, str) or not _IDENTIFIER.match(column)
                for column in columns
            ):
                raise DataAdminValidationError(
                    f"{scope}.{table} columns must be valid identifiers"
                )
            if len(set(columns)) != len(columns):
                raise DataAdminValidationError(f"{scope}.{table} columns must be unique")
            present = entry.get("present", True)
            if not isinstance(present, bool):
                raise DataAdminValidationError(f"{scope}.{table} present must be a boolean")
            rows = entry.get("rows")
            if not isinstance(rows, list):
                raise DataAdminValidationError(f"{scope}.{table} rows must be a list")
            for row_index, row in enumerate(rows):
                if not isinstance(row, list):
                    raise DataAdminValidationError(
                        f"{scope}.{table} row {row_index + 1} must be a list"
                    )
                if len(row) != len(columns):
                    raise DataAdminValidationError(
                        f"{scope}.{table} row {row_index + 1} has wrong number of values"
                    )
                for value in row:
                    if isinstance(value, (dict, list)):
                        raise DataAdminValidationError(
                            f"{scope}.{table} row {row_index + 1} contains a non-scalar value"
                        )
                    if isinstance(value, bool):
                        raise DataAdminValidationError(
                            f"{scope}.{table} row {row_index + 1} contains a boolean"
                        )
                    if isinstance(value, float) and not math.isfinite(value):
                        raise DataAdminValidationError(
                            f"{scope}.{table} row {row_index + 1} contains a non-finite number"
                        )
            normalized_tables[table] = {
                "columns": list(columns),
                "rows": rows,
                "present": present,
            }
        normalized_datasets[scope] = {
            "database": spec.database,
            "migrations": migrations,
            "tables": normalized_tables,
        }
    return {
        "scopes": scopes,
        "guild_id": guild_id,
        "exported_at": exported_at,
        "source": source,
        "warnings": list(warnings),
        "datasets": normalized_datasets,
    }


@dataclass
class _PreparedTable:
    columns: tuple[str, ...]
    rows: list[list[Any]]
    imported: int = 0
    skipped: int = 0
    deleted: int = 0


@dataclass
class _PreparedDataset:
    scope: str
    database: str
    tables: dict[str, _PreparedTable] = field(default_factory=dict)


@dataclass
class _PreparedImport:
    scopes: tuple[str, ...]
    payload_guild_id: int | None
    filter_guild_id: int | None
    replace: bool
    datasets: list[_PreparedDataset]
    warnings: list[str]
    exported_at: str
    source: str


def _target_schema_for(
    client_path: Path, scope: str, canonical_tables: dict[str, dict[str, ColumnInfo]]
) -> tuple[dict[str, dict[str, ColumnInfo]], list[str]]:
    """Inspect existing target columns read-only; validate migration ledger."""
    spec = SCOPE_SPECS[scope]
    warnings: list[str] = []
    actual: dict[str, dict[str, ColumnInfo]] = {}
    path = client_path / spec.database
    if not path.exists():
        return actual, warnings
    if not path.is_file():
        raise DataAdminError(f"{spec.database} is not a regular file")
    try:
        migration_state = _migrations.migration_status(
            path,
            spec.migrations,
            db_name=spec.database,
        )
    except sqlite3.Error as exc:
        raise DataAdminError(
            f"could not inspect {spec.database} ({type(exc).__name__})"
        ) from exc
    if migration_state.problems:
        raise DataAdminValidationError(
            f"{spec.database} has schema migration problems: "
            + "; ".join(migration_state.problems)
        )
    try:
        conn = _open_readonly(path)
    except DataAdminError:
        raise
    with closing(conn):
        try:
            for table in canonical_tables:
                if _table_exists(conn, table):
                    actual[table] = _table_columns(conn, table)
        except sqlite3.Error as exc:
            raise DataAdminError(
                f"failed to inspect {spec.database} ({type(exc).__name__})"
            ) from exc
    return actual, warnings


def _prepare_import(
    client_dir: str | os.PathLike[str],
    payload: Any,
    *,
    guild_id: int | None = None,
    replace: bool = False,
    scopes: Any = None,
) -> _PreparedImport:
    client_path = _require_client_dir(client_dir)
    override_guild = _validate_guild_id(guild_id)
    validated = _validate_shape(payload)
    payload_guild = validated["guild_id"]
    if (
        override_guild is not None
        and payload_guild is not None
        and override_guild != payload_guild
    ):
        raise DataAdminValidationError(
            "export guild_id does not match the requested guild_id filter"
        )
    filter_guild = override_guild if override_guild is not None else payload_guild
    payload_scopes = validated["scopes"]
    if scopes is None:
        selected = payload_scopes
    else:
        requested = resolve_scopes(scopes)
        missing = [scope for scope in requested if scope not in payload_scopes]
        if missing:
            raise DataAdminValidationError(
                "scope(s) not present in export: " + ", ".join(missing)
            )
        selected = tuple(scope for scope in SCOPES if scope in requested)

    canonical = _canonical_schema()
    warnings = list(validated["warnings"])
    datasets: list[_PreparedDataset] = []

    for scope in selected:
        spec = SCOPE_SPECS[scope]
        db_path = client_path / spec.database
        actual_columns, _scope_warnings = _target_schema_for(
            client_path, scope, canonical[scope]
        )
        dataset = validated["datasets"][scope]
        prepared_dataset = _PreparedDataset(scope, spec.database)

        existing_counts: dict[str, int] = {}
        if replace and db_path.is_file():
            try:
                conn = _open_readonly(db_path)
            except DataAdminError:
                raise
            with closing(conn):
                try:
                    for table_spec in spec.tables:
                        table = table_spec.name
                        if not _table_exists(conn, table):
                            existing_counts[table] = 0
                            continue
                        columns = _table_columns(conn, table)
                        guild_scoped = "guild_id" in canonical[scope][table]
                        if filter_guild is not None and guild_scoped:
                            if "guild_id" in columns:
                                existing_counts[table] = int(
                                    conn.execute(
                                        f'SELECT COUNT(*) FROM "{table}" WHERE "guild_id" = ?',
                                        (filter_guild,),
                                    ).fetchone()[0]
                                )
                            else:
                                existing_counts[table] = 0
                                warnings.append(
                                    f"{scope}.{table} has no guild_id column; "
                                    "replace kept legacy rows untouched"
                                )
                        else:
                            existing_counts[table] = int(
                                conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
                            )
                except sqlite3.Error as exc:
                    raise DataAdminError(
                        f"failed to inspect {spec.database} ({type(exc).__name__})"
                    ) from exc

        for table_spec in spec.tables:
            table = table_spec.name
            entry = dataset["tables"][table]
            payload_columns: list[str] = entry["columns"]
            canonical_columns = canonical[scope][table]
            actual_table_columns = actual_columns.get(table, {})
            allowed = set(canonical_columns) | set(actual_table_columns)
            for column_name in payload_columns:
                if column_name not in allowed:
                    raise DataAdminValidationError(
                        f"{scope}.{table} has unknown column {column_name!r}"
                    )
            column_infos: list[ColumnInfo] = []
            for column_name in payload_columns:
                info = canonical_columns.get(column_name) or actual_table_columns.get(column_name)
                if info is None:
                    raise DataAdminValidationError(
                        f"{scope}.{table} has unknown column {column_name!r}"
                    )
                column_infos.append(info)

            guild_scoped = "guild_id" in canonical_columns
            guild_index = (
                payload_columns.index("guild_id") if "guild_id" in payload_columns else None
            )
            filtered_rows: list[list[Any]] = []
            skipped = 0
            for row_index, row in enumerate(entry["rows"]):
                for column_info, value in zip(column_infos, row):
                    _validate_column_value(
                        value,
                        column_info,
                        scope=scope,
                        table=table,
                        row_index=row_index,
                    )
                keep = True
                if filter_guild is not None and guild_scoped:
                    if guild_index is None:
                        keep = False
                    else:
                        keep = row[guild_index] == filter_guild
                if keep:
                    filtered_rows.append(row)
                else:
                    skipped += 1
            if (
                filter_guild is not None
                and guild_scoped
                and guild_index is None
                and entry["rows"]
            ):
                warnings.append(
                    f"{scope}.{table} export has no guild_id column; "
                    "rows skipped for guild-filtered import"
                )
            prepared_dataset.tables[table] = _PreparedTable(
                columns=tuple(payload_columns),
                rows=filtered_rows,
                imported=len(filtered_rows),
                skipped=skipped,
                deleted=existing_counts.get(table, 0) if replace else 0,
            )
        datasets.append(prepared_dataset)

    return _PreparedImport(
        scopes=selected,
        payload_guild_id=payload_guild,
        filter_guild_id=filter_guild,
        replace=bool(replace),
        datasets=datasets,
        warnings=sorted(set(warnings)),
        exported_at=validated["exported_at"],
        source=validated["source"],
    )


def _prepared_summary(
    prepared: _PreparedImport,
    *,
    dry_run: bool,
    backups: list[str] | None = None,
    backup_dir: str | None = None,
) -> dict[str, Any]:
    counts: dict[str, dict[str, dict[str, int]]] = {}
    total_imported = 0
    total_skipped = 0
    total_deleted = 0
    for dataset in prepared.datasets:
        scope_counts: dict[str, dict[str, int]] = {}
        for table, entry in dataset.tables.items():
            scope_counts[table] = {
                "imported": entry.imported,
                "skipped": entry.skipped,
                "deleted": entry.deleted,
            }
            total_imported += entry.imported
            total_skipped += entry.skipped
            total_deleted += entry.deleted
        counts[dataset.scope] = scope_counts
    return {
        "operation": "import",
        "dry_run": bool(dry_run),
        "mode": "replace" if prepared.replace else "merge",
        "scopes": list(prepared.scopes),
        "guild_id": prepared.filter_guild_id,
        "payload_guild_id": prepared.payload_guild_id,
        "source": prepared.source,
        "exported_at": prepared.exported_at,
        "counts": counts,
        "totals": {
            "imported": total_imported,
            "skipped": total_skipped,
            "deleted": total_deleted,
        },
        "warnings": list(prepared.warnings),
        "backups": list(backups or []),
        "backup_dir": backup_dir,
    }


def plan_import(
    client_dir: str | os.PathLike[str],
    payload: Any,
    *,
    guild_id: int | None = None,
    replace: bool = False,
    scopes: Any = None,
) -> dict[str, Any]:
    """Validate an export payload and preview an import without writing."""
    prepared = _prepare_import(
        client_dir,
        payload,
        guild_id=guild_id,
        replace=replace,
        scopes=scopes,
    )
    return _prepared_summary(prepared, dry_run=True)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _snapshot_sqlite(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = destination.with_name(
        f".{destination.name}.snapshot.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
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
        src_conn = sqlite3.connect(str(source), timeout=5.0)
        src_conn.execute(f"PRAGMA busy_timeout={_migrations.BUSY_TIMEOUT_MS}")
        dst_conn = sqlite3.connect(str(tmp_path))
        src_conn.backup(dst_conn)
        dst_conn.commit()
        dst_conn.close()
        dst_conn = None
        src_conn.close()
        src_conn = None
        if not tmp_path.is_file() or tmp_path.stat().st_size == 0:
            raise OSError("backup file is missing or empty")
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
        raise DataAdminBackupError(
            f"failed to back up {source.name} ({type(exc).__name__})"
        ) from exc
    for suffix in ("-wal", "-shm"):
        try:
            Path(str(destination) + suffix).unlink()
        except FileNotFoundError:
            pass


def _default_backup_dir(client_path: Path, backup_dir: str | os.PathLike[str] | None) -> Path:
    if backup_dir is not None:
        return Path(backup_dir)
    base = client_path / BACKUP_SUBDIR
    stamp = _backup_stamp()
    candidate = base / stamp
    counter = 2
    while candidate.exists():
        candidate = base / f"{stamp}-{counter}"
        counter += 1
    return candidate


def _create_backups(
    client_path: Path,
    scopes: Iterable[str],
    *,
    operation: str,
    guild_id: int | None,
    backup_dir: str | os.PathLike[str] | None,
) -> tuple[list[str], str | None]:
    existing: list[tuple[str, Path]] = []
    for scope in scopes:
        spec = SCOPE_SPECS[scope]
        path = client_path / spec.database
        if path.exists():
            if not path.is_file():
                raise DataAdminBackupError(f"{spec.database} is not a regular file")
            existing.append((scope, path))
    if not existing:
        return [], None
    directory = _default_backup_dir(client_path, backup_dir)
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise DataAdminBackupError(
            f"could not create backup directory ({type(exc).__name__})"
        ) from exc
    entries: list[dict[str, Any]] = []
    for _scope, source in existing:
        destination = directory / source.name
        try:
            _snapshot_sqlite(source, destination)
        except DataAdminBackupError:
            raise
        except Exception as exc:
            raise DataAdminBackupError(
                f"failed to back up {source.name} ({type(exc).__name__})"
            ) from exc
        try:
            size = destination.stat().st_size
            digest = _sha256_file(destination)
        except OSError as exc:
            raise DataAdminBackupError(
                f"failed to verify backup for {source.name} ({type(exc).__name__})"
            ) from exc
        entries.append(
            {"database": source.name, "size": size, "sha256": digest}
        )
    manifest = {
        "timestamp": _utc_timestamp(),
        "operation": operation,
        "scopes": list(scopes),
        "guild_id": guild_id,
        "files": sorted(entries, key=lambda item: item["database"]),
    }
    try:
        encoded = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
        write_export_file(directory / "manifest.json", encoded)
    except (OSError, DataAdminError) as exc:
        raise DataAdminBackupError(
            f"failed to write backup manifest ({type(exc).__name__})"
        ) from exc
    return [str(directory / entry["database"]) for entry in entries], str(directory)


def _upsert_sql(
    table: str,
    columns: tuple[str, ...],
    canonical_columns: dict[str, ColumnInfo],
) -> str:
    column_sql = ", ".join(f'"{name}"' for name in columns)
    placeholders = ", ".join("?" for _ in columns)
    pk_columns = {name for name, info in canonical_columns.items() if info.pk}
    update_columns = [name for name in columns if name not in pk_columns]
    if update_columns:
        assignments = ", ".join(
            f'"{name}" = excluded."{name}"' for name in update_columns
        )
        conflict = f"ON CONFLICT DO UPDATE SET {assignments}"
    else:
        conflict = "ON CONFLICT DO NOTHING"
    return (
        f'INSERT INTO "{table}" ({column_sql}) VALUES ({placeholders}) {conflict}'
    )


def _cleanup_created_db(path: Path) -> None:
    for target in (path, Path(str(path) + "-wal"), Path(str(path) + "-shm")):
        try:
            target.unlink()
        except FileNotFoundError:
            pass


def import_data(
    client_dir: str | os.PathLike[str],
    payload: Any,
    *,
    guild_id: int | None = None,
    replace: bool = False,
    backup_dir: str | os.PathLike[str] | None = None,
    scopes: Any = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Validate, back up, and transactionally import an export payload.

    Default mode upserts by primary key/unique constraint. ``replace=True``
    deletes existing rows for each selected table first; with a guild filter
    only that guild's rows are replaced in guild-scoped tables. Installation-
    wide datasets (xp, emoji, factions) are always replaced in full.
    """
    prepared = _prepare_import(
        client_dir,
        payload,
        guild_id=guild_id,
        replace=replace,
        scopes=scopes,
    )
    if dry_run:
        return _prepared_summary(prepared, dry_run=True)
    client_path = _require_client_dir(client_dir)
    backups, backup_root = _create_backups(
        client_path,
        prepared.scopes,
        operation="import",
        guild_id=prepared.filter_guild_id,
        backup_dir=backup_dir,
    )
    canonical = _canonical_schema()
    connections: dict[str, sqlite3.Connection] = {}
    created_paths: dict[str, Path] = {}
    committed: set[str] = set()
    migration_backup_dir = (
        str(Path(backup_root) / "pre-migration") if backup_root else None
    )
    try:
        for scope in prepared.scopes:
            spec = SCOPE_SPECS[scope]
            path = client_path / spec.database
            created = not path.exists()
            conn = sqlite3.connect(str(path), timeout=5.0)
            conn.execute(f"PRAGMA busy_timeout={_migrations.BUSY_TIMEOUT_MS}")
            conn.execute("PRAGMA foreign_keys=ON")
            connections[scope] = conn
            if created:
                created_paths[scope] = path
        for conn in connections.values():
            conn.execute("BEGIN IMMEDIATE")
        for scope in prepared.scopes:
            spec = SCOPE_SPECS[scope]
            path = client_path / spec.database
            _migrations.apply_migrations(
                connections[scope],
                spec.migrations,
                spec.database,
                path=str(path),
                backup_dir=migration_backup_dir,
            )
        for dataset in prepared.datasets:
            scope = dataset.scope
            spec = SCOPE_SPECS[scope]
            conn = connections[scope]
            if prepared.replace:
                for table_spec in reversed(spec.tables):
                    table = table_spec.name
                    guild_scoped = "guild_id" in canonical[scope][table]
                    if prepared.filter_guild_id is not None and guild_scoped:
                        conn.execute(
                            f'DELETE FROM "{table}" WHERE "guild_id" = ?',
                            (prepared.filter_guild_id,),
                        )
                    else:
                        conn.execute(f'DELETE FROM "{table}"')
            for table_spec in spec.tables:
                table = table_spec.name
                prepared_table = dataset.tables[table]
                if not prepared_table.rows:
                    continue
                sql = _upsert_sql(
                    table,
                    prepared_table.columns,
                    canonical[scope][table],
                )
                conn.executemany(sql, prepared_table.rows)
        for scope in prepared.scopes:
            connections[scope].commit()
            committed.add(scope)
    except DataAdminError:
        for conn in connections.values():
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
        for scope, conn in connections.items():
            try:
                conn.close()
            except sqlite3.Error:
                pass
        for scope, path in created_paths.items():
            if scope not in committed:
                _cleanup_created_db(path)
        raise
    except Exception as exc:
        for conn in connections.values():
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
        for scope, conn in connections.items():
            try:
                conn.close()
            except sqlite3.Error:
                pass
        for scope, path in created_paths.items():
            if scope not in committed:
                _cleanup_created_db(path)
        raise DataAdminError(
            f"import failed for {', '.join(prepared.scopes)}; changes rolled back "
            f"({type(exc).__name__})"
        ) from exc
    finally:
        for conn in connections.values():
            try:
                conn.close()
            except sqlite3.Error:
                pass
    return _prepared_summary(
        prepared,
        dry_run=False,
        backups=backups,
        backup_dir=backup_root,
    )


def _plan_reset(
    client_path: Path,
    scopes: tuple[str, ...],
    guild_id: int | None,
) -> tuple[dict[str, dict[str, int]], list[str]]:
    canonical = _canonical_schema()
    counts: dict[str, dict[str, int]] = {}
    warnings: list[str] = []
    for scope in scopes:
        spec = SCOPE_SPECS[scope]
        scope_counts: dict[str, int] = {}
        path = client_path / spec.database
        if not path.is_file():
            for table_spec in spec.tables:
                scope_counts[table_spec.name] = 0
            counts[scope] = scope_counts
            warnings.append(f"{spec.database} is missing; nothing to reset for {scope}")
            continue
        try:
            conn = _open_readonly(path)
        except DataAdminError:
            raise
        with closing(conn):
            try:
                for table_spec in spec.tables:
                    table = table_spec.name
                    if not _table_exists(conn, table):
                        scope_counts[table] = 0
                        warnings.append(
                            f"{scope}.{table} is missing from {spec.database}; skipped"
                        )
                        continue
                    columns = _table_columns(conn, table)
                    guild_scoped = "guild_id" in canonical[scope][table]
                    if guild_id is not None and guild_scoped:
                        if "guild_id" in columns:
                            scope_counts[table] = int(
                                conn.execute(
                                    f'SELECT COUNT(*) FROM "{table}" WHERE "guild_id" = ?',
                                    (guild_id,),
                                ).fetchone()[0]
                            )
                        else:
                            scope_counts[table] = 0
                            _warn_guild_column_missing(
                                warnings,
                                scope,
                                table,
                                action="reset",
                            )
                    else:
                        scope_counts[table] = int(
                            conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
                        )
            except sqlite3.Error as exc:
                raise DataAdminError(
                    f"failed to inspect {spec.database} ({type(exc).__name__})"
                ) from exc
        counts[scope] = scope_counts
    return counts, sorted(set(warnings))


def _reset_result(
    scopes: tuple[str, ...],
    guild_id: int | None,
    counts: dict[str, dict[str, int]],
    warnings: list[str],
    *,
    dry_run: bool,
    backups: list[str],
    backup_dir: str | None,
) -> dict[str, Any]:
    total = sum(
        value for scope_counts in counts.values() for value in scope_counts.values()
    )
    return {
        "operation": "reset",
        "dry_run": bool(dry_run),
        "scopes": list(scopes),
        "guild_id": guild_id,
        "counts": counts,
        "totals": {"deleted": total},
        "warnings": list(warnings),
        "backups": backups,
        "backup_dir": backup_dir,
    }


def reset_data(
    client_dir: str | os.PathLike[str],
    scopes: Any,
    *,
    guild_id: int | None = None,
    backup_dir: str | os.PathLike[str] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Delete rows in the selected scopes after a backup gate."""
    if scopes is None:
        raise DataAdminValidationError(
            "reset requires a scope; choose from "
            + ", ".join(SCOPES)
            + ", or all"
        )
    if isinstance(scopes, (str, bytes)) and not str(scopes).strip():
        raise DataAdminValidationError(
            "reset requires a scope; choose from "
            + ", ".join(SCOPES)
            + ", or all"
        )
    selected = resolve_scopes(scopes)
    guild = _validate_guild_id(guild_id)
    client_path = _require_client_dir(client_dir)
    planned, warnings = _plan_reset(client_path, selected, guild)
    if dry_run:
        return _reset_result(
            selected,
            guild,
            planned,
            warnings,
            dry_run=True,
            backups=[],
            backup_dir=None,
        )
    backups, backup_root = _create_backups(
        client_path,
        selected,
        operation="reset",
        guild_id=guild,
        backup_dir=backup_dir,
    )
    existing_scopes = [
        scope for scope in selected if (client_path / SCOPE_SPECS[scope].database).is_file()
    ]
    if not existing_scopes:
        return _reset_result(
            selected,
            guild,
            planned,
            warnings,
            dry_run=False,
            backups=[],
            backup_dir=None,
        )
    canonical = _canonical_schema()
    counts: dict[str, dict[str, int]] = {
        scope: {table.name: 0 for table in SCOPE_SPECS[scope].tables}
        for scope in selected
    }
    connections: dict[str, sqlite3.Connection] = {}
    try:
        for scope in existing_scopes:
            spec = SCOPE_SPECS[scope]
            path = client_path / spec.database
            conn = sqlite3.connect(str(path), timeout=5.0)
            conn.execute(f"PRAGMA busy_timeout={_migrations.BUSY_TIMEOUT_MS}")
            conn.execute("PRAGMA foreign_keys=ON")
            connections[scope] = conn
        for conn in connections.values():
            conn.execute("BEGIN IMMEDIATE")
        for scope in existing_scopes:
            spec = SCOPE_SPECS[scope]
            conn = connections[scope]
            for table_spec in reversed(spec.tables):
                table = table_spec.name
                if not _table_exists(conn, table):
                    continue
                columns = _table_columns(conn, table)
                guild_scoped = "guild_id" in canonical[scope][table]
                before = conn.total_changes
                if guild is not None and guild_scoped:
                    if "guild_id" not in columns:
                        _warn_guild_column_missing(
                            warnings, scope, table, action="reset"
                        )
                        continue
                    conn.execute(
                        f'DELETE FROM "{table}" WHERE "guild_id" = ?',
                        (guild,),
                    )
                else:
                    conn.execute(f'DELETE FROM "{table}"')
                counts[scope][table] = conn.total_changes - before
        for scope in existing_scopes:
            connections[scope].commit()
    except Exception as exc:
        for conn in connections.values():
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
        raise DataAdminError(
            f"reset failed for {', '.join(selected)}; changes rolled back "
            f"({type(exc).__name__})"
        ) from exc
    finally:
        for conn in connections.values():
            try:
                conn.close()
            except sqlite3.Error:
                pass
    return _reset_result(
        selected,
        guild,
        counts,
        sorted(set(warnings)),
        dry_run=False,
        backups=backups,
        backup_dir=backup_root,
    )


def _backup_info(client_path: Path, backup_dir: str | os.PathLike[str] | None) -> dict[str, Any]:
    base = Path(backup_dir) if backup_dir is not None else client_path / BACKUP_SUBDIR
    if not base.is_dir():
        return {"location": str(BACKUP_SUBDIR), "count": 0, "latest": None}
    try:
        if (base / "manifest.json").is_file():
            return {"location": str(BACKUP_SUBDIR), "count": 1, "latest": base.name}
        entries = sorted(
            item.name
            for item in base.iterdir()
            if item.is_dir() and not item.name.startswith(".")
        )
    except OSError:
        entries = []
    return {
        "location": str(BACKUP_SUBDIR),
        "count": len(entries),
        "latest": entries[-1] if entries else None,
    }


def status(
    client_dir: str | os.PathLike[str],
    scopes: Any = None,
    *,
    guild_id: int | None = None,
    backup_dir: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Return bounded counts, sizes, schema/backup info for selected scopes."""
    client_path = _require_client_dir(client_dir)
    selected = resolve_scopes(scopes)
    guild = _validate_guild_id(guild_id)
    canonical = _canonical_schema()
    results: dict[str, Any] = {}
    warnings: list[str] = []
    for scope in selected:
        spec = SCOPE_SPECS[scope]
        path = client_path / spec.database
        exists = path.is_file()
        size_bytes = path.stat().st_size if exists else 0
        row_counts = {table.name: 0 for table in spec.tables}
        missing_tables: list[str] = []
        if exists:
            try:
                conn = _open_readonly(path)
            except DataAdminError:
                raise
            with closing(conn):
                try:
                    for table_spec in spec.tables:
                        table = table_spec.name
                        if not _table_exists(conn, table):
                            missing_tables.append(table)
                            continue
                        columns = _table_columns(conn, table)
                        guild_scoped = "guild_id" in canonical[scope][table]
                        if guild is not None and guild_scoped:
                            if "guild_id" in columns:
                                row_counts[table] = int(
                                    conn.execute(
                                        f'SELECT COUNT(*) FROM "{table}" WHERE "guild_id" = ?',
                                        (guild,),
                                    ).fetchone()[0]
                                )
                            else:
                                _warn_guild_column_missing(
                                    warnings,
                                    scope,
                                    table,
                                    action="status",
                                )
                        else:
                            row_counts[table] = int(
                                conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
                            )
                except sqlite3.Error as exc:
                    raise DataAdminError(
                        f"failed to inspect {spec.database} ({type(exc).__name__})"
                    ) from exc
        else:
            missing_tables = [table.name for table in spec.tables]
            warnings.append(f"{spec.database} is missing")
        try:
            migration_state = _migrations.migration_status(
                path if exists else None,
                spec.migrations,
                db_name=spec.database,
            )
            schema = {
                "applied": migration_state.applied_count,
                "pending": migration_state.pending_count,
                "latest_applied": (
                    max((item.version for item in migration_state.applied), default=None)
                ),
                "problems": list(migration_state.problems),
                "latest_migration_backup": (
                    Path(migration_state.latest_backup).name
                    if migration_state.latest_backup
                    else None
                ),
            }
        except sqlite3.Error as exc:
            schema = {
                "applied": 0,
                "pending": len(spec.migrations),
                "latest_applied": None,
                "problems": [f"could not inspect migration ledger ({type(exc).__name__})"],
                "latest_migration_backup": None,
            }
        results[scope] = {
            "database": spec.database,
            "exists": exists,
            "size_bytes": size_bytes,
            "row_counts": row_counts,
            "total_rows": sum(row_counts.values()),
            "missing_tables": sorted(missing_tables),
            "schema": schema,
            "latest_backup": _backup_info(client_path, backup_dir)["latest"],
        }
    return {
        "client_database_dir": "client",
        "guild_id": guild,
        "scopes": results,
        "backup": _backup_info(client_path, backup_dir),
        "warnings": sorted(set(warnings)),
    }
