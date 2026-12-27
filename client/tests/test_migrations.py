"""Tests for the SQLite schema migration ledger and backup gate."""

import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot import db, db_cog
from bot.migrations import (
    ALL_MIGRATION_SETS,
    QUOTES_MIGRATIONS,
    DatabaseSpec,
    Migration,
    MigrationBackupError,
    MigrationChecksumError,
    MigrationError,
    MigrationRunReport,
    apply_migrations,
    migration_status,
    migrate_database,
    migrate_databases,
)


@pytest.fixture
def backup_dir(tmp_path, monkeypatch):
    path = tmp_path / "backups"
    monkeypatch.setenv("DORF_MIGRATION_BACKUP_DIR", str(path))
    return path


def _tables(path):
    with closing(sqlite3.connect(path)) as conn:
        return {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }


def _columns(path, table):
    with closing(sqlite3.connect(path)) as conn:
        return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]


def test_ordered_apply_records_checksums_and_rerun_is_noop(tmp_path, backup_dir):
    path = tmp_path / "ordered.db"
    events = []

    def make_apply(label):
        def _apply(conn):
            events.append(label)
            conn.execute("CREATE TABLE IF NOT EXISTS log (label TEXT)")
            conn.execute("INSERT INTO log(label) VALUES (?)", (label,))

        return _apply

    migrations = [
        Migration(3, "third", apply=make_apply("third")),
        Migration(1, "first", apply=make_apply("first")),
        Migration(2, "second", apply=make_apply("second")),
    ]
    result = migrate_database(path, migrations, "ordered.db")
    assert [record.version for record in result.applied] == [1, 2, 3]
    assert [record.name for record in result.applied] == ["first", "second", "third"]
    assert all(record.checksum and record.applied_at for record in result.applied)
    assert result.backup_path is None
    assert events == ["first", "second", "third"]

    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT label FROM log ORDER BY rowid").fetchall() == [
            ("first",),
            ("second",),
            ("third",),
        ]
        ledger = conn.execute(
            "SELECT version, name, checksum, applied_at FROM schema_migrations "
            "ORDER BY version"
        ).fetchall()
    assert [row[0] for row in ledger] == [1, 2, 3]
    assert [row[1] for row in ledger] == ["first", "second", "third"]
    assert all(len(row[2]) == 64 and row[3] for row in ledger)

    with closing(db.open_db(path)) as conn:
        again = apply_migrations(conn, migrations, "ordered.db", path=path)
    assert again.applied == ()
    assert again.already_applied == 3
    assert again.backup_path is None
    assert events == ["first", "second", "third"]
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM schema_migrations").fetchone() == (3,)
        assert conn.execute("SELECT COUNT(*) FROM log").fetchone() == (3,)
    assert not backup_dir.exists()


def test_duplicate_versions_and_names_are_rejected():
    with closing(sqlite3.connect(":memory:")) as conn:
        with pytest.raises(MigrationError, match="duplicate migration version"):
            apply_migrations(
                conn,
                [
                    Migration(1, "one", sql="CREATE TABLE one (id INTEGER)"),
                    Migration(1, "other", sql="CREATE TABLE other (id INTEGER)"),
                ],
                "dupes.db",
            )
        with pytest.raises(MigrationError, match="duplicate migration name"):
            apply_migrations(
                conn,
                [
                    Migration(1, "same", sql="CREATE TABLE one (id INTEGER)"),
                    Migration(2, "same", sql="CREATE TABLE two (id INTEGER)"),
                ],
                "dupes.db",
            )
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations'"
        ).fetchone() is None


def test_checksum_mismatch_is_detected(tmp_path, backup_dir):
    path = tmp_path / "checksum.db"
    original = Migration(
        1,
        "create_things",
        sql="CREATE TABLE things (id INTEGER PRIMARY KEY)",
    )
    migrate_database(path, [original], "checksum.db")

    changed = Migration(
        1,
        "create_things",
        sql="CREATE TABLE things (id INTEGER PRIMARY KEY, extra TEXT)",
    )
    with pytest.raises(MigrationChecksumError, match="checksum changed"):
        migrate_database(path, [changed], "checksum.db")

    status = migration_status(path, [changed], db_name="checksum.db")
    assert status.applied_count == 1
    assert status.pending_count == 0
    assert status.problems
    assert "checksum changed" in status.problems[0]
    assert not status.up_to_date
    assert _columns(path, "things") == ["id"]


def test_legacy_database_is_adopted_with_backup_and_preserves_rows(
    tmp_path, backup_dir
):
    path = tmp_path / "quotes.db"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            """
            CREATE TABLE quotes (
                id INTEGER PRIMARY KEY,
                author TEXT,
                quote_text TEXT,
                source TEXT,
                added_by TEXT
            )
            """
        )
        conn.execute(
            "INSERT INTO quotes(id, author, quote_text) VALUES (1, 'Alex', 'kept quote')"
        )

    result = migrate_database(path, QUOTES_MIGRATIONS, "quotes.db")
    assert result.applied_count == len(QUOTES_MIGRATIONS)
    assert result.backup_path is not None
    backup = result.backup_path
    assert backup_dir in list(Path(backup).parents)
    assert backup.endswith(".bak")

    # The backup was taken before migrations: old schema, row intact, no ledger.
    assert "schema_migrations" not in _tables(backup)
    assert "pinned" not in _columns(backup, "quotes")
    with closing(sqlite3.connect(backup)) as conn:
        assert conn.execute(
            "SELECT author, quote_text FROM quotes WHERE id = 1"
        ).fetchone() == ("Alex", "kept quote")

    # The live database was migrated in place without losing the legacy row.
    assert {"pinned", "guild_id", "channel_id"} <= set(_columns(path, "quotes"))
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute(
            "SELECT author, quote_text, pinned, guild_id, channel_id FROM quotes "
            "WHERE id = 1"
        ).fetchone() == ("Alex", "kept quote", 0, None, None)
        indexes = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            )
        }
        assert "quote_audience" in indexes
        assert conn.execute("SELECT COUNT(*) FROM schema_migrations").fetchone() == (3,)

    rerun = migrate_database(path, QUOTES_MIGRATIONS, "quotes.db")
    assert rerun.applied == ()
    assert rerun.backup_path is None
    assert len(list(backup_dir.glob("quotes.db-*.bak"))) == 1


def test_new_and_empty_databases_do_not_create_backups(tmp_path, backup_dir):
    missing = tmp_path / "brand-new.db"
    result = migrate_database(missing, QUOTES_MIGRATIONS, "quotes.db")
    assert result.applied_count == 3
    assert result.backup_path is None
    assert not backup_dir.exists()

    empty = tmp_path / "empty.db"
    empty.touch()
    result = migrate_database(empty, QUOTES_MIGRATIONS, "quotes.db")
    assert result.applied_count == 3
    assert result.backup_path is None
    assert not backup_dir.exists()

    with closing(sqlite3.connect(tmp_path / "empty-existing.db")) as conn:
        conn.execute("CREATE TABLE only_table (id INTEGER)")
    result = migrate_database(tmp_path / "empty-existing.db", QUOTES_MIGRATIONS, "quotes.db")
    assert result.backup_path is not None


def test_backup_failure_is_loud_and_prevents_migration(tmp_path, monkeypatch):
    path = tmp_path / "legacy.db"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE legacy (id INTEGER)")
        conn.execute("INSERT INTO legacy VALUES (1)")

    blocked = tmp_path / "blocked-backup-path"
    blocked.write_text("not a directory")
    monkeypatch.setenv("DORF_MIGRATION_BACKUP_DIR", str(blocked))
    migrations = (
        Migration(
            1,
            "add_column",
            apply=lambda conn: conn.execute("ALTER TABLE legacy ADD COLUMN extra TEXT"),
        ),
    )
    with pytest.raises(MigrationBackupError, match="failed to back up"):
        migrate_database(path, migrations, "legacy.db")

    assert "schema_migrations" not in _tables(path)
    assert _columns(path, "legacy") == ["id"]
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT id FROM legacy").fetchall() == [(1,)]


def test_failed_migration_rolls_back_and_reports_backup(tmp_path, backup_dir):
    path = tmp_path / "rollback.db"
    migrate_database(path, [Migration(1, "create_items", sql="CREATE TABLE items (id INTEGER)")], "rollback.db")

    migrations = (
        Migration(1, "create_items", sql="CREATE TABLE items (id INTEGER)"),
        Migration(
            2,
            "broken",
            sql="""
                CREATE TABLE partial (id INTEGER);
                INSERT INTO missing_table VALUES (1)
            """,
        ),
    )
    with pytest.raises(sqlite3.OperationalError, match="missing_table") as caught:
        migrate_database(path, migrations, "rollback.db")

    assert any(
        note.startswith("Pre-migration backup:")
        for note in getattr(caught.value, "__notes__", [])
    )
    backup = next(backup_dir.glob("rollback.db-*.bak"))
    assert backup.is_file()

    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT version FROM schema_migrations").fetchall() == [(1,)]
    assert "partial" not in _tables(path)
    assert "items" in _tables(path)
    status = migration_status(path, migrations, db_name="rollback.db")
    assert status.applied_count == 1
    assert status.pending_count == 1
    assert status.latest_backup == str(backup)


def test_status_reports_pending_applied_backups_and_does_not_create_files(
    tmp_path, backup_dir
):
    path = tmp_path / "status.db"
    migrations = (
        Migration(1, "first", sql="CREATE TABLE first (id INTEGER)"),
        Migration(2, "second", sql="CREATE TABLE second (id INTEGER)"),
    )
    missing = migration_status(path, migrations, db_name="status.db")
    assert missing.exists is False
    assert missing.applied_count == 0
    assert missing.pending_count == 2
    assert missing.up_to_date is False
    assert not path.exists()

    first = migrate_database(path, migrations[:1], "status.db")
    assert first.backup_path is None
    partial = migration_status(path, migrations, db_name="status.db")
    assert partial.exists is True
    assert partial.applied_count == 1
    assert partial.pending_count == 1
    assert [migration.version for migration in partial.pending] == [2]
    assert partial.latest_backup is None

    second = migrate_database(path, migrations, "status.db")
    assert second.backup_path is not None
    complete = migration_status(path, migrations, db_name="status.db")
    assert complete.applied_count == 2
    assert complete.pending_count == 0
    assert complete.up_to_date is True
    assert complete.latest_backup == second.backup_path
    assert complete.problems == ()


@pytest.mark.parametrize("db_name", sorted(ALL_MIGRATION_SETS))
def test_all_bot_migration_sets_apply_cleanly(tmp_path, backup_dir, db_name):
    path = tmp_path / db_name
    migrations = ALL_MIGRATION_SETS[db_name]
    result = migrate_database(path, migrations, db_name)
    assert result.applied_count == len(migrations)
    assert result.backup_path is None
    assert migration_status(path, migrations, db_name=db_name).up_to_date
    rerun = migrate_database(path, migrations, db_name)
    assert rerun.applied == ()
    assert rerun.backup_path is None


def test_migrate_databases_collects_failures(tmp_path, backup_dir):
    good = DatabaseSpec(
        "good.db",
        tmp_path / "good.db",
        (Migration(1, "create_good", sql="CREATE TABLE good (id INTEGER)"),),
    )
    bad = DatabaseSpec(
        "bad.db",
        tmp_path / "bad.db",
        (
            Migration(1, "create_bad", sql="CREATE TABLE bad (id INTEGER)"),
            Migration(2, "broken", sql="INSERT INTO nope VALUES (1)"),
        ),
    )
    report = migrate_databases((good, bad), backup_dir=backup_dir)
    assert [result.db_name for result in report.results] == ["good.db"]
    assert [spec.name for spec, _ in report.failures] == ["bad.db"]
    assert report.applied_count == 1
    assert "1/2 db ok" in report.summary()
    assert "1 failed" in report.summary()
    assert "bad" not in _tables(tmp_path / "bad.db")


def test_dbstatus_command_reports_ledger_and_backup(tmp_path, backup_dir, monkeypatch):
    path = tmp_path / "status.db"
    migrations = (
        Migration(1, "first", sql="CREATE TABLE first (id INTEGER)"),
        Migration(2, "second", sql="CREATE TABLE second (id INTEGER)"),
    )
    migrate_database(path, migrations[:1], "status.db")
    result = migrate_database(path, migrations, "status.db")
    spec = DatabaseSpec("status.db", path, migrations)
    monkeypatch.setattr(db, "startup_database_specs", lambda: (spec,))

    cog = db_cog.DatabaseStatusCog(None)
    ctx = SimpleNamespace(send=AsyncMock())
    asyncio.run(cog.dbstatus.callback(cog, ctx))
    sent = "\n".join(call.args[0] for call in ctx.send.await_args_list)
    assert "status.db" in sent
    assert "2/2 applied, 0 pending" in sent
    assert result.backup_path in sent


def test_derfbot_refuses_to_start_when_migrations_fail(monkeypatch):
    import derfbot

    spec = DatabaseSpec("broken.db", "broken.db", ())
    report = MigrationRunReport(failures=[(spec, RuntimeError("boom"))])
    constructed = []
    monkeypatch.setattr(derfbot, "setup_logging", lambda: None)
    monkeypatch.setattr(derfbot, "ensure_sqlite_pragmas", lambda: None)
    monkeypatch.setattr(derfbot, "startup_database_specs", lambda: (spec,))
    monkeypatch.setattr(derfbot, "migrate_databases", lambda specs: report)
    monkeypatch.setattr(derfbot, "NicBot", lambda **kwargs: constructed.append("nic"))
    monkeypatch.setattr(derfbot, "DerfBot", lambda **kwargs: constructed.append("derf"))

    with pytest.raises(RuntimeError, match="broken.db"):
        asyncio.run(derfbot.main())
    assert constructed == []
