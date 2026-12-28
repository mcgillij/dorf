"""Ordered SQLite schema migrations with a per-database ledger and backup gate.

The ledger is intentionally small and standalone: it only depends on the
standard library so it can be used from ``bot.db`` without an import cycle.
Every database records applied migrations in ``schema_migrations``. Before a
pending migration touches an existing populated database, a consistent copy is
made with sqlite3's online backup API.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import sqlite3
import uuid
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Sequence

logger = logging.getLogger(__name__)

LEDGER_TABLE = "schema_migrations"
BUSY_TIMEOUT_MS = 5000
DEFAULT_BACKUP_DIR = Path(__file__).resolve().parents[1] / "backups" / "pre-migration"
_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class MigrationError(RuntimeError):
    """Base error for schema migration validation and execution."""


class MigrationChecksumError(MigrationError):
    """An already-applied migration changed since it was recorded."""


class MigrationBackupError(MigrationError):
    """The pre-migration backup could not be created."""


@dataclass(frozen=True)
class Migration:
    """One ordered schema change.

    Define either ``sql`` (one or more SQL statements) or ``apply`` (a callable
    receiving the open connection). Callables must not commit or roll back; the
    runner owns the transaction.
    """

    version: int
    name: str
    sql: str | None = None
    apply: Callable[[sqlite3.Connection], None] | None = None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.version, int)
            or isinstance(self.version, bool)
            or self.version < 1
        ):
            raise ValueError(f"migration version must be a positive integer: {self.version!r}")
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("migration name must be a non-empty string")
        if (self.sql is None) == (self.apply is None):
            raise ValueError(f"migration {self.version} ({self.name}) needs exactly one of sql or apply")
        if self.sql is not None and not isinstance(self.sql, str):
            raise TypeError(f"migration {self.version} ({self.name}) sql must be a string")
        if self.apply is not None and not callable(self.apply):
            raise TypeError(f"migration {self.version} ({self.name}) apply must be callable")

    @property
    def checksum(self) -> str:
        """Stable checksum of the migration definition."""
        if self.sql is not None:
            payload = "sql\0" + _normalize_sql(self.sql)
        else:
            payload = "py\0" + _callable_fingerprint(self.apply)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class AppliedMigration:
    version: int
    name: str
    checksum: str
    applied_at: str


@dataclass(frozen=True)
class MigrationResult:
    db_name: str
    path: str | None
    applied: tuple[AppliedMigration, ...] = ()
    backup_path: str | None = None
    already_applied: int = 0

    @property
    def applied_count(self) -> int:
        return len(self.applied)


@dataclass(frozen=True)
class MigrationStatus:
    db_name: str
    path: str | None
    applied: tuple[AppliedMigration, ...] = ()
    pending: tuple[Migration, ...] = ()
    latest_backup: str | None = None
    exists: bool = False
    problems: tuple[str, ...] = ()

    @property
    def applied_count(self) -> int:
        return len(self.applied)

    @property
    def pending_count(self) -> int:
        return len(self.pending)

    @property
    def total_count(self) -> int:
        return len(self.applied) + len(self.pending)

    @property
    def up_to_date(self) -> bool:
        return self.pending_count == 0 and not self.problems


@dataclass(frozen=True)
class DatabaseSpec:
    name: str
    path: str | os.PathLike[str]
    migrations: tuple[Migration, ...]


@dataclass
class MigrationRunReport:
    results: list[MigrationResult] = field(default_factory=list)
    failures: list[tuple[DatabaseSpec, BaseException]] = field(default_factory=list)

    @property
    def applied_count(self) -> int:
        return sum(result.applied_count for result in self.results)

    @property
    def backup_paths(self) -> tuple[str, ...]:
        return tuple(result.backup_path for result in self.results if result.backup_path)

    def summary(self) -> str:
        parts = [
            f"{len(self.results)}/{len(self.results) + len(self.failures)} db ok",
            f"{self.applied_count} migration(s) applied",
        ]
        if self.backup_paths:
            parts.append(f"{len(self.backup_paths)} backup(s)")
        if self.failures:
            parts.append(f"{len(self.failures)} failed")
        return ", ".join(parts)


def _normalize_sql(sql: str) -> str:
    return sql.replace("\r\n", "\n").strip()


def _callable_fingerprint(function: Callable[..., object] | None) -> str:
    if function is None:
        return ""
    code = getattr(function, "__code__", None)
    if code is None:
        return repr(function)
    parts = [
        getattr(function, "__module__", ""),
        getattr(function, "__qualname__", ""),
        code.co_code.hex(),
        repr(code.co_consts),
        repr(code.co_names),
        repr(code.co_freevars),
    ]
    closure = getattr(function, "__closure__", None)
    if closure:
        for cell in closure:
            try:
                value = cell.cell_contents
            except ValueError:
                parts.append("<empty>")
                continue
            if isinstance(value, (str, int, float, bool, bytes, type(None))):
                parts.append(repr(value))
            else:
                # Skip mutable captured state (lists, connections, etc.) so a
                # migration's checksum does not change as the process runs.
                parts.append(f"<{type(value).__name__}>")
    defaults = getattr(function, "__defaults__", None)
    if defaults:
        parts.append(repr(defaults))
    kwdefaults = getattr(function, "__kwdefaults__", None)
    if kwdefaults:
        parts.append(repr(sorted(kwdefaults.items())))
    return "\0".join(parts)


def _prepare_migrations(migrations: Iterable[Migration]) -> tuple[Migration, ...]:
    ordered: list[Migration] = []
    seen_versions: dict[int, Migration] = {}
    seen_names: dict[str, Migration] = {}
    for migration in migrations:
        if not isinstance(migration, Migration):
            raise TypeError(f"expected Migration, got {type(migration).__name__}")
        previous = seen_versions.get(migration.version)
        if previous is not None:
            raise MigrationError(
                f"duplicate migration version {migration.version}: "
                f"{previous.name!r} and {migration.name!r}"
            )
        previous = seen_names.get(migration.name)
        if previous is not None:
            raise MigrationError(
                f"duplicate migration name {migration.name!r}: "
                f"versions {previous.version} and {migration.version}"
            )
        seen_versions[migration.version] = migration
        seen_names[migration.name] = migration
        ordered.append(migration)
    ordered.sort(key=lambda migration: migration.version)
    return tuple(ordered)


def _connect(path: str | os.PathLike[str], *, timeout: float = 5.0) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=timeout)
    conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    return conn


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
        is not None
    )


def _has_user_tables(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' "
            "AND name NOT LIKE 'sqlite_%' LIMIT 1"
        ).fetchone()
        is not None
    )


def _read_applied(conn: sqlite3.Connection) -> dict[int, AppliedMigration]:
    if not _table_exists(conn, LEDGER_TABLE):
        return {}
    rows = conn.execute(
        f"SELECT version, name, checksum, applied_at FROM {LEDGER_TABLE} ORDER BY version"
    ).fetchall()
    return {
        int(version): AppliedMigration(
            version=int(version),
            name=str(name),
            checksum=str(checksum),
            applied_at=str(applied_at),
        )
        for version, name, checksum, applied_at in rows
    }


def _ensure_ledger(conn: sqlite3.Connection) -> None:
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {LEDGER_TABLE} (
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            checksum TEXT NOT NULL,
            applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(version)
        )
        """
    )


def _check_conflicts(
    ordered: Sequence[Migration],
    applied: dict[int, AppliedMigration],
    db_name: str,
) -> None:
    for migration in ordered:
        record = applied.get(migration.version)
        if record is None:
            continue
        if record.name != migration.name:
            raise MigrationChecksumError(
                f"{db_name}: migration {migration.version} name changed: "
                f"ledger has {record.name!r}, code has {migration.name!r}"
            )
        if record.checksum != migration.checksum:
            raise MigrationChecksumError(
                f"{db_name}: migration {migration.version} ({migration.name}) "
                "checksum changed since it was applied"
            )


def split_sql_statements(sql: str) -> tuple[str, ...]:
    """Split a SQL script into statements without executescript's implicit commit."""
    statements: list[str] = []
    buffer: list[str] = []
    for char in sql:
        buffer.append(char)
        if char == ";" and sqlite3.complete_statement("".join(buffer)):
            statement = "".join(buffer).strip()
            if statement:
                statements.append(statement)
            buffer = []
    tail = "".join(buffer).strip()
    if tail:
        statements.append(tail)
    return tuple(statements)


def _execute_migration(conn: sqlite3.Connection, migration: Migration) -> None:
    if migration.sql is not None:
        for statement in split_sql_statements(migration.sql):
            conn.execute(statement)
    else:
        migration.apply(conn)


def add_column_if_missing(
    conn: sqlite3.Connection,
    table: str,
    column: str,
    declaration: str,
) -> bool:
    """Add a column when PRAGMA table_info does not list it. Returns True if added."""
    if not _IDENTIFIER.match(table):
        raise ValueError(f"invalid table identifier: {table!r}")
    if not _IDENTIFIER.match(column):
        raise ValueError(f"invalid column identifier: {column!r}")
    columns = {
        row[1] for row in conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    }
    if column in columns:
        return False
    conn.execute(f'ALTER TABLE "{table}" ADD COLUMN "{column}" {declaration}')
    return True


def _connection_path(conn: sqlite3.Connection) -> str | None:
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
    except sqlite3.Error:
        return None
    for row in rows:
        if len(row) >= 3 and row[1] == "main" and row[2]:
            return str(row[2])
    return None


def resolve_backup_dir(backup_dir: str | os.PathLike[str] | None = None) -> Path:
    if backup_dir is not None:
        return Path(backup_dir)
    configured = os.getenv("DORF_MIGRATION_BACKUP_DIR")
    return Path(configured) if configured else DEFAULT_BACKUP_DIR


def _safe_name(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", Path(str(name)).name).strip("._")
    return cleaned or "database"


def _backup_path_exists(path: str | os.PathLike[str] | None) -> bool:
    if not path:
        return False
    text = str(path)
    if text in (":memory:", ""):
        return False
    return os.path.isfile(text)


def create_backup(
    path: str | os.PathLike[str],
    db_name: str,
    backup_dir: str | os.PathLike[str] | None = None,
) -> str:
    """Create a consistent SQLite backup with the online backup API."""
    source_path = Path(path)
    directory = resolve_backup_dir(backup_dir)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    destination = directory / f"{_safe_name(db_name)}-{timestamp}-{uuid.uuid4().hex[:8]}.bak"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with closing(_connect(source_path)) as source, closing(_connect(destination)) as target:
            source.backup(target)
            target.commit()
        if not destination.is_file() or destination.stat().st_size == 0:
            raise OSError("backup file is missing or empty")
    except Exception as exc:
        try:
            destination.unlink(missing_ok=True)
        except OSError:
            pass
        raise MigrationBackupError(
            f"failed to back up {db_name} ({source_path}) to {directory}: {exc}"
        ) from exc
    logger.info("sqlite pre-migration backup created: %s -> %s", db_name, destination)
    return str(destination)


def apply_migrations(
    conn: sqlite3.Connection,
    migrations: Iterable[Migration],
    db_name: str,
    *,
    path: str | os.PathLike[str] | None = None,
    backup_dir: str | os.PathLike[str] | None = None,
) -> MigrationResult:
    """Apply pending migrations in version order inside one transaction."""
    ordered = _prepare_migrations(migrations)
    conn_path = str(path) if path is not None else _connection_path(conn)

    applied = _read_applied(conn)
    _check_conflicts(ordered, applied, db_name)
    pending = [migration for migration in ordered if migration.version not in applied]

    backup_path: str | None = None
    if (
        pending
        and _backup_path_exists(conn_path)
        and _has_user_tables(conn)
    ):
        backup_path = create_backup(conn_path, db_name, backup_dir=backup_dir)

    if not pending:
        return MigrationResult(
            db_name=db_name,
            path=conn_path,
            already_applied=len(applied),
        )

    outer_transaction = conn.in_transaction
    savepoint = "dorf_schema_migrations"
    try:
        if outer_transaction:
            conn.execute(f"SAVEPOINT {savepoint}")
        else:
            conn.execute("BEGIN IMMEDIATE")
        _ensure_ledger(conn)
        current = _read_applied(conn)
        _check_conflicts(ordered, current, db_name)
        newly_applied: list[AppliedMigration] = []
        for migration in ordered:
            if migration.version in current:
                continue
            _execute_migration(conn, migration)
            applied_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            conn.execute(
                f"INSERT INTO {LEDGER_TABLE} (version, name, checksum, applied_at) "
                "VALUES (?, ?, ?, ?)",
                (
                    migration.version,
                    migration.name,
                    migration.checksum,
                    applied_at,
                ),
            )
            newly_applied.append(
                AppliedMigration(
                    version=migration.version,
                    name=migration.name,
                    checksum=migration.checksum,
                    applied_at=applied_at,
                )
            )
        if outer_transaction:
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        else:
            conn.commit()
    except BaseException as exc:
        try:
            if outer_transaction:
                conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                conn.execute(f"RELEASE SAVEPOINT {savepoint}")
            else:
                conn.rollback()
        except Exception:
            logger.exception("schema migration rollback failed for %s", db_name)
        if backup_path:
            exc.add_note(f"Pre-migration backup: {backup_path}")
        logger.error(
            "schema migration failed for %s (backup=%s): %s",
            db_name,
            backup_path or "none",
            exc,
        )
        raise

    logger.info(
        "schema migrations applied: db=%s versions=%s backup=%s",
        db_name,
        [record.version for record in newly_applied],
        backup_path or "none",
    )
    return MigrationResult(
        db_name=db_name,
        path=conn_path,
        applied=tuple(newly_applied),
        backup_path=backup_path,
        already_applied=len(current),
    )


def migrate_database(
    path: str | os.PathLike[str],
    migrations: Iterable[Migration],
    db_name: str | None = None,
    *,
    backup_dir: str | os.PathLike[str] | None = None,
    timeout: float = 5.0,
) -> MigrationResult:
    text_path = str(path)
    name = db_name or Path(text_path).name or "database"
    with closing(_connect(text_path, timeout=timeout)) as conn:
        return apply_migrations(
            conn,
            migrations,
            name,
            path=text_path,
            backup_dir=backup_dir,
        )


def _latest_backup_for(
    names: Iterable[str],
    backup_dir: str | os.PathLike[str] | None = None,
) -> str | None:
    directory = resolve_backup_dir(backup_dir)
    if not directory.is_dir():
        return None
    candidates: list[Path] = []
    for name in {_safe_name(name) for name in names if name}:
        candidates.extend(directory.glob(f"{name}-*.bak"))
    if not candidates:
        return None
    latest = max(candidates, key=lambda candidate: (candidate.stat().st_mtime, candidate.name))
    return str(latest)


def migration_status(
    path: str | os.PathLike[str] | None,
    migrations: Iterable[Migration],
    *,
    db_name: str | None = None,
    backup_dir: str | os.PathLike[str] | None = None,
) -> MigrationStatus:
    """Read-only ledger status for one database."""
    ordered = _prepare_migrations(migrations)
    text_path = None if path is None else str(path)
    name = db_name or (Path(text_path).name if text_path else "database")
    backup_names = [name]
    if text_path:
        backup_names.append(Path(text_path).name)
    latest_backup = _latest_backup_for(backup_names, backup_dir)

    exists = bool(text_path and text_path != ":memory:" and os.path.isfile(text_path))
    if text_path == ":memory:":
        return MigrationStatus(
            db_name=name,
            path=text_path,
            pending=ordered,
            latest_backup=latest_backup,
            exists=False,
        )
    if not exists:
        return MigrationStatus(
            db_name=name,
            path=text_path,
            pending=ordered,
            latest_backup=latest_backup,
            exists=False,
        )

    with closing(_connect(text_path)) as conn:
        applied_records = _read_applied(conn)

    applied = tuple(sorted(applied_records.values(), key=lambda record: record.version))
    applied_versions = set(applied_records)
    pending = tuple(
        migration for migration in ordered if migration.version not in applied_versions
    )
    problems: list[str] = []
    for migration in ordered:
        record = applied_records.get(migration.version)
        if record is None:
            continue
        if record.name != migration.name:
            problems.append(
                f"v{migration.version} name changed ({record.name!r} -> {migration.name!r})"
            )
        if record.checksum != migration.checksum:
            problems.append(
                f"v{migration.version} checksum changed ({migration.name})"
            )
    return MigrationStatus(
        db_name=name,
        path=text_path,
        applied=applied,
        pending=pending,
        latest_backup=latest_backup,
        exists=True,
        problems=tuple(problems),
    )


def migrate_databases(
    specs: Iterable[DatabaseSpec],
    *,
    backup_dir: str | os.PathLike[str] | None = None,
) -> MigrationRunReport:
    """Run migrations for a list of databases, collecting failures per database."""
    report = MigrationRunReport()
    for spec in specs:
        try:
            result = migrate_database(
                spec.path,
                spec.migrations,
                spec.name,
                backup_dir=backup_dir,
            )
        except Exception as exc:
            report.failures.append((spec, exc))
            logger.error(
                "schema migration failed for %s (%s): %s",
                spec.name,
                spec.path,
                exc,
                exc_info=exc,
            )
        else:
            report.results.append(result)
            if result.applied:
                logger.info(
                    "startup schema migration: %s applied=%s backup=%s",
                    spec.name,
                    [record.version for record in result.applied],
                    result.backup_path or "none",
                )
    return report


# ---------------------------------------------------------------------------
# Bot database schema migrations
# ---------------------------------------------------------------------------

VOICE_RESPONSES_MIGRATIONS = (
    Migration(
        1,
        "create_voice_responses",
        sql="""
            CREATE TABLE IF NOT EXISTS voice_responses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT,
                message TEXT,
                datetime TEXT
            )
        """,
    ),
    Migration(
        2,
        "add_voice_response_trace_id",
        apply=lambda conn: (
            add_column_if_missing(conn, "voice_responses", "trace_id", "TEXT"),
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS voice_responses_trace_id "
                "ON voice_responses(trace_id)"
            ),
        ),
    ),
)

CHAT_HISTORY_MIGRATIONS = (
    Migration(
        1,
        "create_chat_messages",
        sql="""
            CREATE TABLE IF NOT EXISTS chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id TEXT NOT NULL,
                persona TEXT NOT NULL,
                guild_id INTEGER,
                channel_id INTEGER,
                user_id INTEGER,
                author_name TEXT,
                role TEXT CHECK(role IN ('user','assistant')) NOT NULL,
                content TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                source TEXT NOT NULL DEFAULT 'text',
                turn_id TEXT,
                UNIQUE(turn_id, role)
            )
        """,
    ),
    Migration(
        2,
        "create_chat_history_indexes",
        sql="""
            CREATE INDEX IF NOT EXISTS idx_chat_scope
            ON chat_messages(conversation_id, created_at);
            CREATE INDEX IF NOT EXISTS idx_chat_retention
            ON chat_messages(created_at)
        """,
    ),
    Migration(
        3,
        "create_memory_settings",
        sql="""
            CREATE TABLE IF NOT EXISTS memory_settings (
                guild_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                persona TEXT NOT NULL,
                scope TEXT NOT NULL CHECK(scope IN ('text','voice','pet')),
                mode TEXT NOT NULL CHECK(mode IN ('none','user','channel','room','pet')),
                updated_by INTEGER,
                updated_at INTEGER NOT NULL,
                PRIMARY KEY (guild_id, channel_id, persona, scope)
            )
        """,
    ),
)

QUOTES_MIGRATIONS = (
    Migration(
        1,
        "create_quotes",
        sql="""
            CREATE TABLE IF NOT EXISTS quotes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                author TEXT,
                quote_text TEXT NOT NULL,
                added_by TEXT,
                added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                source TEXT
            )
        """,
    ),
    Migration(
        2,
        "add_quote_pinned",
        apply=lambda conn: add_column_if_missing(
            conn, "quotes", "pinned", "BOOLEAN DEFAULT 0"
        ),
    ),
    Migration(
        3,
        "add_quote_audience",
        apply=lambda conn: (
            add_column_if_missing(conn, "quotes", "guild_id", "INTEGER"),
            add_column_if_missing(conn, "quotes", "channel_id", "INTEGER"),
            conn.execute(
                "CREATE INDEX IF NOT EXISTS quote_audience "
                "ON quotes(guild_id, channel_id, id)"
            ),
        ),
    ),
)

MACROS_MIGRATIONS = (
    Migration(
        1,
        "create_macros",
        sql="""
            CREATE TABLE IF NOT EXISTS macros (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER,
                name TEXT,
                response TEXT,
                created_by TEXT,
                UNIQUE(guild_id, name)
            )
        """,
    ),
    Migration(
        2,
        "add_macro_creator_id",
        apply=lambda conn: add_column_if_missing(
            conn, "macros", "creator_id", "INTEGER"
        ),
    ),
    Migration(
        3,
        "add_macro_details",
        apply=lambda conn: (
            add_column_if_missing(conn, "macros", "description", "TEXT"),
            add_column_if_missing(conn, "macros", "alias", "TEXT"),
            add_column_if_missing(conn, "macros", "usage", "TEXT"),
            add_column_if_missing(conn, "macros", "updated_at", "TEXT"),
        ),
    ),
)

SCHEDULED_TASK_MIGRATIONS = (
    Migration(
        1,
        "create_scheduled_tasks",
        sql="""
            CREATE TABLE IF NOT EXISTS scheduled_tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_name TEXT NOT NULL,
                interval INTEGER NOT NULL,
                last_run TIMESTAMP,
                status TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users (user_id)
            )
        """,
    ),
    Migration(
        2,
        "add_scheduled_task_columns",
        apply=lambda conn: (
            # Unscoped legacy schedules stay dormant until their audience is known.
            add_column_if_missing(conn, "scheduled_tasks", "guild_id", "INTEGER"),
            add_column_if_missing(conn, "scheduled_tasks", "channel_id", "INTEGER"),
            add_column_if_missing(conn, "scheduled_tasks", "last_attempt", "TIMESTAMP"),
            add_column_if_missing(conn, "scheduled_tasks", "delivery_status", "TEXT"),
        ),
    ),
    Migration(
        3,
        "index_scheduled_audience",
        sql="""
            CREATE INDEX IF NOT EXISTS scheduled_audience
            ON scheduled_tasks(guild_id, channel_id, user_id)
        """,
    ),
)

NEWS_DB_MIGRATIONS = SCHEDULED_TASK_MIGRATIONS + (
    Migration(
        4,
        "create_news_tables",
        sql="""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT NOT NULL,
                location TEXT,
                country TEXT
            );
            CREATE TABLE IF NOT EXISTS preferences (
                user_id INTEGER,
                topic TEXT NOT NULL,
                source TEXT,
                FOREIGN KEY (user_id) REFERENCES users (user_id)
            )
        """,
    ),
    Migration(
        5,
        "add_scheduled_task_target_channel",
        apply=lambda conn: add_column_if_missing(
            conn, "scheduled_tasks", "target_channel_id", "INTEGER"
        ),
    ),
)

INSULT_DB_MIGRATIONS = SCHEDULED_TASK_MIGRATIONS + (
    Migration(
        4,
        "create_insult_users",
        sql="""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT NOT NULL
            )
        """,
    ),
    Migration(
        5,
        "add_scheduled_task_target_channel",
        apply=lambda conn: add_column_if_missing(
            conn, "scheduled_tasks", "target_channel_id", "INTEGER"
        ),
    ),
)

AVATAR_STATE_MIGRATIONS = (
    Migration(
        1,
        "create_avatar_state",
        sql="""
            CREATE TABLE IF NOT EXISTS avatar_state (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                state TEXT NOT NULL CHECK(state IN ('idle', 'talking', 'thinking', 'drawing')),
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """,
    ),
)

EMOJI_MIGRATIONS = (
    Migration(
        1,
        "create_emoji_usage",
        sql="""
            CREATE TABLE IF NOT EXISTS emoji_usage (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                emoji TEXT NOT NULL,
                usage_count INTEGER DEFAULT 1,
                last_used TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, emoji)
            )
        """,
    ),
    Migration(
        2,
        "create_emoji_daily",
        sql="""
            CREATE TABLE IF NOT EXISTS emoji_daily (
                emoji TEXT NOT NULL,
                day TEXT NOT NULL,
                usage_count INTEGER NOT NULL,
                PRIMARY KEY(emoji, day)
            )
        """,
    ),
    Migration(
        3,
        "create_emoji_daily_user",
        sql="""
            CREATE TABLE IF NOT EXISTS emoji_daily_user (
                user_id INTEGER NOT NULL,
                emoji TEXT NOT NULL,
                day TEXT NOT NULL,
                usage_count INTEGER NOT NULL,
                PRIMARY KEY(user_id, emoji, day)
            );
            CREATE INDEX IF NOT EXISTS emoji_daily_user_user_day
            ON emoji_daily_user(user_id, day);
            CREATE INDEX IF NOT EXISTS emoji_daily_user_day_emoji
            ON emoji_daily_user(day, emoji)
        """,
    ),
)

FACTION_MIGRATIONS = (
    Migration(
        1,
        "create_factions",
        sql="""
            CREATE TABLE IF NOT EXISTS factions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE,
                symbol TEXT,
                color TEXT
            )
        """,
    ),
    Migration(
        2,
        "create_user_factions",
        sql="""
            CREATE TABLE IF NOT EXISTS user_factions (
                user_id INTEGER PRIMARY KEY,
                faction_id INTEGER,
                joined_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (faction_id) REFERENCES factions(id)
            )
        """,
    ),
    Migration(
        3,
        "create_faction_scores",
        sql="""
            CREATE TABLE IF NOT EXISTS faction_scores (
                faction_id INTEGER,
                emoji TEXT,
                usage_count INTEGER DEFAULT 1,
                last_used TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (faction_id, emoji),
                FOREIGN KEY (faction_id) REFERENCES factions(id)
            )
        """,
    ),
    Migration(
        4,
        "create_war_history",
        sql="""
            CREATE TABLE IF NOT EXISTS war_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ended_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                faction_id INTEGER,
                emoji TEXT,
                usage_count INTEGER,
                FOREIGN KEY (faction_id) REFERENCES factions(id)
            )
        """,
    ),
    Migration(
        5,
        "create_war_state",
        sql="""
            CREATE TABLE IF NOT EXISTS war_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                started_at TIMESTAMP
            )
        """,
    ),
    Migration(
        6,
        "create_war_announcements",
        sql="""
            CREATE TABLE IF NOT EXISTS war_announcements (
                started_at TEXT PRIMARY KEY,
                message TEXT NOT NULL
            )
        """,
    ),
    Migration(
        7,
        "add_war_state_warning_columns",
        apply=lambda conn: (
            add_column_if_missing(
                conn, "war_state", "warning_24h_sent", "INTEGER DEFAULT 0"
            ),
            add_column_if_missing(
                conn, "war_state", "warning_12h_sent", "INTEGER DEFAULT 0"
            ),
            add_column_if_missing(
                conn, "war_state", "warning_1h_sent", "INTEGER DEFAULT 0"
            ),
        ),
    ),
)

LEVELING_MIGRATIONS = (
    Migration(
        1,
        "create_user_xp",
        sql="""
            CREATE TABLE IF NOT EXISTS user_xp (
                user_id INTEGER PRIMARY KEY,
                xp INTEGER DEFAULT 0,
                level INTEGER DEFAULT 1,
                prestige INTEGER DEFAULT 0,
                last_message_ts REAL
            )
        """,
    ),
)

METRICS_MIGRATIONS = (
    Migration(
        1,
        "create_bot_usage",
        sql="""
            CREATE TABLE IF NOT EXISTS bot_usage (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                type TEXT,
                name TEXT,
                user_id INTEGER,
                channel_id INTEGER,
                guild_id INTEGER,
                timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """,
    ),
    Migration(
        2,
        "create_weekly_metrics",
        sql="""
            CREATE TABLE IF NOT EXISTS weekly_metrics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                week TEXT,
                guild_id INTEGER,
                type TEXT,
                name TEXT,
                count INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """,
    ),
    Migration(
        3,
        "add_weekly_metrics_guild_id",
        apply=lambda conn: add_column_if_missing(
            conn, "weekly_metrics", "guild_id", "INTEGER"
        ),
    ),
    Migration(
        4,
        "index_weekly_metrics_lookup",
        sql="""
            CREATE INDEX IF NOT EXISTS weekly_metrics_lookup
            ON weekly_metrics (week, type, name)
        """,
    ),
    Migration(
        5,
        "create_metric_events",
        sql="""
            CREATE TABLE IF NOT EXISTS metric_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL CHECK(kind IN ('voice', 'pet', 'image', 'llm')),
                name TEXT NOT NULL,
                outcome TEXT NOT NULL
                    CHECK(outcome IN ('success', 'failure', 'cancelled', 'timeout')),
                duration_ms REAL,
                user_id INTEGER,
                channel_id INTEGER,
                guild_id INTEGER,
                source TEXT,
                error_type TEXT,
                timestamp TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS metric_events_scope
            ON metric_events (guild_id, timestamp, kind, outcome);
            CREATE INDEX IF NOT EXISTS metric_events_kind_time
            ON metric_events (kind, timestamp)
        """,
    ),
)

ALL_MIGRATION_SETS = {
    "voice_responses.db": VOICE_RESPONSES_MIGRATIONS,
    "chat_history.db": CHAT_HISTORY_MIGRATIONS,
    "quotes.db": QUOTES_MIGRATIONS,
    "macros.db": MACROS_MIGRATIONS,
    "news_agent.db": NEWS_DB_MIGRATIONS,
    "insult.db": INSULT_DB_MIGRATIONS,
    "avatar_state.db": AVATAR_STATE_MIGRATIONS,
    "emojis.db": EMOJI_MIGRATIONS,
    "faction_data.db": FACTION_MIGRATIONS,
    "xp_users.db": LEVELING_MIGRATIONS,
    "metrics.db": METRICS_MIGRATIONS,
}
