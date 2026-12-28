import io
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import backup  # noqa: E402


def create_db(path: Path, rows: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    try:
        connection.execute("CREATE TABLE items (name TEXT)")
        connection.executemany("INSERT INTO items VALUES (?)", [(row,) for row in rows])
        connection.commit()
    finally:
        connection.close()


def read_rows(path: Path) -> list[str]:
    connection = sqlite3.connect(path)
    try:
        return [row[0] for row in connection.execute("SELECT name FROM items ORDER BY name")]
    finally:
        connection.close()


class BackupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.client = self.tmp / "client"
        self.client.mkdir()
        self.dest = self.tmp / "backup"

    def make_client_data(self) -> None:
        create_db(self.client / "avatar_state.db", ["idle"])
        chroma = self.client / "chromadb.db"
        create_db(chroma / "chroma.sqlite3", ["collection"])
        # Non-SQLite Chroma files are not part of the SQLite backup.
        subdir = chroma / "7becf3f8-a710-4a55-80ef-44065eb4e9cb"
        subdir.mkdir(parents=True)
        (subdir / "data.bin").write_bytes(b"not sqlite")

    def test_backup_captures_sqlite_chroma_and_wal(self):
        self.make_client_data()
        main_db = self.client / "avatar_state.db"
        connection = sqlite3.connect(main_db)
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA wal_autocheckpoint=0")
            connection.execute("INSERT INTO items VALUES ('talking')")
            connection.commit()
            self.assertTrue(Path(f"{main_db}-wal").is_file())

            stderr = io.StringIO()
            with redirect_stderr(stderr):
                manifest = backup.backup(self.client, self.dest)
        finally:
            connection.close()

        self.assertIn("Redis snapshot skipped", stderr.getvalue())
        self.assertTrue(manifest["timestamp"].endswith("Z"))
        self.assertFalse(manifest["redis_backup"])
        self.assertFalse((self.dest / "redis.rdb").exists())

        paths = {entry["path"] for entry in manifest["files"]}
        self.assertEqual(paths, {"avatar_state.db", "chromadb.db/chroma.sqlite3"})
        self.assertNotIn("chromadb.db/7becf3f8-a710-4a55-80ef-44065eb4e9cb/data.bin", paths)
        self.assertEqual(manifest["total_size"], sum(entry["size"] for entry in manifest["files"]))
        for entry in manifest["files"]:
            copied = self.dest / entry["path"]
            self.assertTrue(copied.is_file())
            self.assertEqual(copied.stat().st_size, entry["size"])
            self.assertEqual(len(entry["sha256"]), 64)

        manifest_on_disk = json.loads((self.dest / "manifest.json").read_text())
        self.assertEqual(manifest_on_disk, manifest)
        self.assertEqual(
            read_rows(self.dest / "avatar_state.db"), ["idle", "talking"]
        )
        self.assertEqual(
            read_rows(self.dest / "chromadb.db" / "chroma.sqlite3"),
            ["collection"],
        )

    def test_backup_captures_chat_history_db(self):
        create_db(self.client / "chat_history.db", ["message"])
        with redirect_stderr(io.StringIO()):
            manifest = backup.backup(self.client, self.dest)
        paths = {entry["path"] for entry in manifest["files"]}
        self.assertIn("chat_history.db", paths)
        self.assertEqual(read_rows(self.dest / "chat_history.db"), ["message"])

    def test_backup_captures_server_config_guild_config(self):
        path = self.client / "server_config.db"
        connection = sqlite3.connect(path)
        try:
            connection.execute(
                "CREATE TABLE guild_config (guild_id INTEGER, key TEXT, value TEXT, "
                "updated_at TEXT, updated_by INTEGER, PRIMARY KEY(guild_id, key))"
            )
            connection.execute(
                "INSERT INTO guild_config(guild_id, key, value) "
                "VALUES (1, 'features.quotes', 'false')"
            )
            connection.commit()
        finally:
            connection.close()
        with redirect_stderr(io.StringIO()):
            manifest = backup.backup(self.client, self.dest)
        self.assertIn("server_config.db", {entry["path"] for entry in manifest["files"]})
        restored = sqlite3.connect(self.dest / "server_config.db")
        try:
            rows = restored.execute(
                "SELECT guild_id, key, value FROM guild_config"
            ).fetchall()
        finally:
            restored.close()
        self.assertEqual(rows, [(1, "features.quotes", "false")])

    def test_restore_requires_yes_in_non_interactive_session(self):
        self.make_client_data()
        with redirect_stderr(io.StringIO()):
            backup.backup(self.client, self.dest)
        main_db = self.client / "avatar_state.db"
        connection = sqlite3.connect(main_db)
        try:
            connection.execute("DELETE FROM items")
            connection.execute("INSERT INTO items VALUES ('changed')")
            connection.commit()
        finally:
            connection.close()

        with mock.patch.object(sys, "stdin", io.StringIO("")):
            with self.assertRaises(backup.BackupError):
                backup.restore(self.client, self.dest, yes=False)
        self.assertEqual(read_rows(main_db), ["changed"])

    def test_restore_yes_recovers_sqlite_and_drops_stale_sidecars(self):
        self.make_client_data()
        with redirect_stderr(io.StringIO()):
            backup.backup(self.client, self.dest)

        main_db = self.client / "avatar_state.db"
        connection = sqlite3.connect(main_db)
        try:
            connection.execute("DELETE FROM items")
            connection.execute("INSERT INTO items VALUES ('changed')")
            connection.commit()
        finally:
            connection.close()
        chroma = self.client / "chromadb.db" / "chroma.sqlite3"
        connection = sqlite3.connect(chroma)
        try:
            connection.execute("DELETE FROM items")
            connection.commit()
        finally:
            connection.close()
        stale_wal = Path(f"{main_db}-wal")
        stale_wal.write_bytes(b"stale")
        stale_shm = Path(f"{main_db}-shm")
        stale_shm.write_bytes(b"stale")

        stdout = io.StringIO()
        with redirect_stdout(stdout):
            result = backup.restore(self.client, self.dest, yes=True)

        self.assertEqual(
            set(result["restored"]),
            {"avatar_state.db", "chromadb.db/chroma.sqlite3"},
        )
        self.assertFalse(result["redis_restored"])
        self.assertEqual(read_rows(main_db), ["idle"])
        self.assertEqual(read_rows(chroma), ["collection"])
        self.assertFalse(stale_wal.exists())
        self.assertFalse(stale_shm.exists())
        self.assertIn("stop the dorf stack", stdout.getvalue().lower())

    def test_require_redis_fails_without_compose(self):
        self.make_client_data()
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(backup.BackupError):
                backup.backup(self.client, self.dest, require_redis=True)

    def test_restore_rejects_unsafe_manifest_path(self):
        self.dest.mkdir(parents=True)
        outside = self.tmp / "outside.db"
        outside.write_bytes(b"not in backup")
        manifest = {
            "version": 1,
            "timestamp": "2026-01-01T00:00:00Z",
            "files": [{"path": "../outside.db", "size": outside.stat().st_size}],
            "total_size": outside.stat().st_size,
            "redis_backup": False,
            "redis_file": None,
        }
        (self.dest / "manifest.json").write_text(json.dumps(manifest))
        with self.assertRaises(backup.BackupError):
            backup.restore(self.client, self.dest, yes=True)

    def test_cli_default_backup_and_bad_restore(self):
        root = self.tmp / "repo"
        create_db(root / "client" / "avatar_state.db", ["idle"])
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            rc = backup.main(["backup", "--no-redis"], root=root)
        self.assertEqual(rc, 0)
        backups = list((root / "backups").glob("dorf-*"))
        self.assertEqual(len(backups), 1)
        self.assertTrue((backups[0] / "manifest.json").is_file())

        stderr = io.StringIO()
        with redirect_stderr(stderr):
            rc = backup.main(["restore", str(self.tmp / "missing"), "--yes"], root=root)
        self.assertEqual(rc, 1)
        self.assertIn("backup directory not found", stderr.getvalue())

    def test_cli_empty_dest_uses_timestamp_directory(self):
        root = self.tmp / "repo"
        create_db(root / "client" / "avatar_state.db", ["idle"])
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            rc = backup.main(["backup", "", "--no-redis"], root=root)
        self.assertEqual(rc, 0)
        self.assertEqual(len(list((root / "backups").glob("dorf-*"))), 1)


if __name__ == "__main__":
    unittest.main()
