"""Tests for the shared data admin core and scripts/data_admin.py CLI."""

import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
CLIENT = REPO_ROOT / "client"
for path in (SCRIPTS, CLIENT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import data_admin as cli  # noqa: E402
from bot import data_admin as core  # noqa: E402


FIXED_TIME = datetime(2026, 12, 27, 12, 0, 0, tzinfo=timezone.utc)


def add_row(payload, scope, table, values):
    entry = payload["datasets"][scope]["tables"][table]
    columns = entry["columns"]
    missing = set(values) - set(columns)
    if missing:
        raise AssertionError(f"unknown columns {missing} for {scope}.{table}")
    entry["rows"].append([values.get(column) for column in columns])


def sample_payload(client_dir):
    payload = core.export_data(client_dir, "all", source="test")
    # xp
    add_row(payload, "xp", "user_xp", {
        "user_id": 1, "xp": 100, "level": 2, "prestige": 0, "last_message_ts": 100.0,
    })
    add_row(payload, "xp", "user_xp", {
        "user_id": 2, "xp": 50, "level": 1, "prestige": 0, "last_message_ts": 90.0,
    })
    # emoji
    add_row(payload, "emoji", "emoji_usage", {
        "id": 1, "user_id": 1, "emoji": "👍", "usage_count": 5, "last_used": "2026-01-01",
    })
    add_row(payload, "emoji", "emoji_usage", {
        "id": 2, "user_id": 2, "emoji": "😂", "usage_count": 3, "last_used": "2026-01-01",
    })
    add_row(payload, "emoji", "emoji_daily", {
        "emoji": "👍", "day": "2026-01-01", "usage_count": 5,
    })
    add_row(payload, "emoji", "emoji_daily", {
        "emoji": "😂", "day": "2026-01-01", "usage_count": 3,
    })
    add_row(payload, "emoji", "emoji_daily_user", {
        "user_id": 1, "emoji": "👍", "day": "2026-01-01", "usage_count": 5,
    })
    add_row(payload, "emoji", "emoji_daily_user", {
        "user_id": 2, "emoji": "😂", "day": "2026-01-01", "usage_count": 3,
    })
    # factions
    add_row(payload, "factions", "factions", {
        "id": 1, "name": "Atiyas", "symbol": "🐺", "color": "#FFA500",
    })
    add_row(payload, "factions", "factions", {
        "id": 2, "name": "Rosies", "symbol": "🐕", "color": "#87CEFA",
    })
    add_row(payload, "factions", "user_factions", {
        "user_id": 1, "faction_id": 1, "joined_at": "2026-01-01",
    })
    add_row(payload, "factions", "user_factions", {
        "user_id": 2, "faction_id": 2, "joined_at": "2026-01-01",
    })
    add_row(payload, "factions", "faction_scores", {
        "faction_id": 1, "emoji": "🐺", "usage_count": 10, "last_used": "2026-01-01",
    })
    add_row(payload, "factions", "faction_scores", {
        "faction_id": 2, "emoji": "🐕", "usage_count": 7, "last_used": "2026-01-01",
    })
    add_row(payload, "factions", "war_history", {
        "id": 1, "ended_at": "2026-01-02", "faction_id": 1, "emoji": "🐺",
        "usage_count": 5, "war_match_id": 1,
    })
    add_row(payload, "factions", "war_state", {
        "id": 1, "started_at": "2026-01-01", "warning_24h_sent": 0,
        "warning_12h_sent": 0, "warning_1h_sent": 0,
        "ends_at": "2026-01-08T00:00:00+00:00",
    })
    add_row(payload, "factions", "war_announcements", {
        "started_at": "2026-01-01", "message": "war started",
    })
    add_row(payload, "factions", "war_matches", {
        "id": 1, "started_at": "2026-01-01", "ended_at": "2026-01-08",
        "end_reason": "expired", "winner_faction_id": 1, "winner_name": "Atiyas",
        "winner_symbol": "🐺", "scores_json": "[]",
    })
    add_row(payload, "factions", "faction_optouts", {
        "user_id": 9, "opted_out_at": "2026-01-03",
    })
    # quotes (guild 1, guild 2, legacy NULL)
    add_row(payload, "quotes", "quotes", {
        "id": 1, "author": "Alice", "quote_text": "quote one", "added_by": "Bob",
        "added_at": "2026-01-01", "source": "chan", "pinned": 0,
        "guild_id": 1, "channel_id": 10,
    })
    add_row(payload, "quotes", "quotes", {
        "id": 2, "author": "Alice", "quote_text": "quote two", "added_by": "Bob",
        "added_at": "2026-01-01", "source": "chan", "pinned": 0,
        "guild_id": 1, "channel_id": 10,
    })
    add_row(payload, "quotes", "quotes", {
        "id": 3, "author": "Carol", "quote_text": "other guild", "added_by": "Dan",
        "added_at": "2026-01-01", "source": "chan", "pinned": 0,
        "guild_id": 2, "channel_id": 20,
    })
    add_row(payload, "quotes", "quotes", {
        "id": 4, "author": "Legacy", "quote_text": "unscoped", "added_by": "Old",
        "added_at": "2025-01-01", "source": None, "pinned": 0,
        "guild_id": None, "channel_id": None,
    })
    # macros (guild 1, guild 2, legacy NULL)
    add_row(payload, "macros", "macros", {
        "id": 1, "guild_id": 1, "name": "hi", "response": "hello",
        "created_by": "Alice", "creator_id": 1, "description": "greet",
        "alias": "h", "usage": "!hi", "updated_at": "2026-01-01",
    })
    add_row(payload, "macros", "macros", {
        "id": 2, "guild_id": 2, "name": "bye", "response": "goodbye",
        "created_by": "Carol", "creator_id": 3, "description": None,
        "alias": None, "usage": None, "updated_at": None,
    })
    add_row(payload, "macros", "macros", {
        "id": 3, "guild_id": None, "name": "legacy", "response": "old",
        "created_by": "Old", "creator_id": None, "description": None,
        "alias": None, "usage": None, "updated_at": None,
    })
    return payload


def table_rows(path, query, params=()):
    if not Path(path).is_file():
        return None
    conn = sqlite3.connect(path)
    try:
        return conn.execute(query, params).fetchall()
    finally:
        conn.close()


class DataAdminCoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.client = self.tmp / "client"
        self.client.mkdir()

    def seed(self, client=None, payload=None):
        client = client or self.client
        payload = payload or sample_payload(client)
        core.import_data(client, payload)
        return payload

    def test_export_schema_deterministic_roundtrip_and_cli(self):
        source = self.tmp / "source"
        source.mkdir()
        scope_payload = sample_payload(source)
        fixed = core.export_data(source, "all", source="test")
        # Compare against manually constructed payload shape using canonical columns.
        self.assertEqual(fixed["format"], "dorf-data-export")
        self.assertEqual(fixed["schema_version"], 1)
        self.assertTrue(fixed["exported_at"].endswith("Z"))
        self.assertEqual(fixed["scopes"], list(core.SCOPES))
        self.assertIsNone(fixed["guild_id"])
        self.assertEqual(set(fixed["datasets"]), set(core.SCOPES))
        self.assertIn("columns", fixed["datasets"]["xp"]["tables"]["user_xp"])
        self.assertEqual(
            set(fixed["datasets"]["factions"]["tables"]),
            {
                "factions", "user_factions", "faction_scores", "war_history",
                "war_state", "war_announcements", "war_matches", "faction_optouts",
            },
        )
        self.assertTrue(all(table["present"] is False for table in fixed["datasets"]["xp"]["tables"].values()))
        self.assertFalse((source / "xp_users.db").exists())

        # Seed via import and then export twice deterministically.
        core.import_data(source, scope_payload)
        with mock.patch.object(core, "_utc_now", return_value=FIXED_TIME):
            first = core.export_data(source, "all", source="test")
            second = core.export_data(source, "all", source="test")
        self.assertEqual(core.serialize_export(first), core.serialize_export(second))
        xp_rows = first["datasets"]["xp"]["tables"]["user_xp"]["rows"]
        self.assertEqual([row[0] for row in xp_rows], [1, 2])
        self.assertEqual(
            first["datasets"]["quotes"]["tables"]["quotes"]["columns"][:3],
            ["id", "author", "quote_text"],
        )

        # Import the export into a fresh directory and compare all datasets.
        target = self.tmp / "target"
        target.mkdir()
        result = core.import_data(target, first)
        self.assertEqual(result["totals"]["imported"], 26)
        with mock.patch.object(core, "_utc_now", return_value=FIXED_TIME):
            roundtrip = core.export_data(target, "all", source="test")
        self.assertEqual(first, roundtrip)
        self.assertEqual(
            table_rows(target / "faction_data.db", "SELECT COUNT(*) FROM factions"),
            [(2,)],
        )
        self.assertEqual(
            table_rows(target / "xp_users.db", "SELECT xp FROM user_xp WHERE user_id = 1"),
            [(100,)],
        )

        # CLI export deterministic file output and status.
        out = self.tmp / "export.json"
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = cli.main([
                "--client-dir", str(source), "export", "--scope", "xp", "--out", str(out),
            ])
        self.assertEqual(code, 0)
        self.assertIn("Exported 2 row(s)", stdout.getvalue())
        exported = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(exported["scopes"], ["xp"])
        self.assertEqual(
            exported["datasets"]["xp"]["tables"]["user_xp"]["rows"][0][0], 1
        )

    def test_import_validation_failures_do_not_change_data_or_backup(self):
        self.seed()
        before = core.export_data(self.client, "all", source="test")
        backup_dir = self.tmp / "backups"
        bad_payloads = []
        bad = sample_payload(self.client)
        bad["format"] = "other"
        bad_payloads.append(("format", bad, {}))
        bad = sample_payload(self.client)
        bad["schema_version"] = 2
        bad_payloads.append(("version", bad, {}))
        bad = sample_payload(self.client)
        bad["scopes"] = ["bogus"]
        bad["datasets"] = {}
        bad_payloads.append(("scope", bad, {}))
        bad = sample_payload(self.client)
        del bad["datasets"]["xp"]["tables"]["user_xp"]
        bad_payloads.append(("missing table", bad, {}))
        bad = sample_payload(self.client)
        bad["datasets"]["xp"]["tables"]["extra"] = {
            "columns": ["id"], "rows": [], "present": True,
        }
        bad_payloads.append(("extra table", bad, {}))
        bad = sample_payload(self.client)
        bad["datasets"]["xp"]["tables"]["user_xp"]["rows"][0].append(1)
        bad_payloads.append(("row length", bad, {}))
        bad = sample_payload(self.client)
        bad["datasets"]["xp"]["tables"]["user_xp"]["rows"][0][1] = "bad-int"
        bad_payloads.append(("wrong type", bad, {}))
        bad = sample_payload(self.client)
        bad["datasets"]["emoji"]["tables"]["emoji_usage"]["rows"][0][3] = True
        bad_payloads.append(("boolean", bad, {}))
        bad = sample_payload(self.client)
        entry = bad["datasets"]["xp"]["tables"]["user_xp"]
        entry["columns"].append("nope")
        for row in entry["rows"]:
            row.append(None)
        bad_payloads.append(("unknown column", bad, {}))
        bad = sample_payload(self.client)
        bad["datasets"]["xp"]["tables"]["user_xp"]["rows"][0][1] = float("inf")
        bad_payloads.append(("non-finite", bad, {}))
        bad = sample_payload(self.client)
        bad["guild_id"] = 1
        bad_payloads.append(("guild mismatch", bad, {"guild_id": 2}))

        for label, payload, kwargs in bad_payloads:
            with self.subTest(label=label):
                with self.assertRaises(core.DataAdminValidationError):
                    core.import_data(
                        self.client, payload, backup_dir=backup_dir, **kwargs
                    )
                self.assertFalse(backup_dir.exists())
                after = core.export_data(self.client, "all", source="test")
                self.assertEqual(before["datasets"], after["datasets"])

    def test_merge_replace_guild_filter_and_legacy_rows(self):
        source = self.tmp / "source"
        source.mkdir()
        self.seed(source)
        guild_export = core.export_data(source, "all", guild_id=1)
        self.assertEqual(guild_export["guild_id"], 1)
        self.assertEqual(
            [row[0] for row in guild_export["datasets"]["quotes"]["tables"]["quotes"]["rows"]],
            [1, 2],
        )
        self.assertEqual(
            [row[0] for row in guild_export["datasets"]["macros"]["tables"]["macros"]["rows"]],
            [1],
        )
        # Global xp scope remains unfiltered.
        self.assertEqual(
            len(guild_export["datasets"]["xp"]["tables"]["user_xp"]["rows"]), 2
        )

        target = self.tmp / "target"
        target.mkdir()
        target_payload = core.export_data(target, "all", source="test")
        add_row(target_payload, "xp", "user_xp", {
            "user_id": 1, "xp": 999, "level": 2, "prestige": 0, "last_message_ts": 1.0,
        })
        add_row(target_payload, "xp", "user_xp", {
            "user_id": 3, "xp": 10, "level": 1, "prestige": 0, "last_message_ts": 1.0,
        })
        add_row(target_payload, "quotes", "quotes", {
            "id": 10, "author": "Old", "quote_text": "old guild1", "added_by": "X",
            "added_at": None, "source": None, "pinned": 0, "guild_id": 1, "channel_id": 1,
        })
        add_row(target_payload, "quotes", "quotes", {
            "id": 11, "author": "Keep", "quote_text": "other guild", "added_by": "X",
            "added_at": None, "source": None, "pinned": 0, "guild_id": 2, "channel_id": 1,
        })
        add_row(target_payload, "quotes", "quotes", {
            "id": 12, "author": "Legacy", "quote_text": "legacy", "added_by": "X",
            "added_at": None, "source": None, "pinned": 0, "guild_id": None, "channel_id": None,
        })
        add_row(target_payload, "macros", "macros", {
            "id": 20, "guild_id": 1, "name": "old", "response": "old",
            "created_by": "X", "creator_id": 1, "description": None, "alias": None,
            "usage": None, "updated_at": None,
        })
        add_row(target_payload, "macros", "macros", {
            "id": 21, "guild_id": 2, "name": "keep", "response": "keep",
            "created_by": "X", "creator_id": 1, "description": None, "alias": None,
            "usage": None, "updated_at": None,
        })
        add_row(target_payload, "macros", "macros", {
            "id": 22, "guild_id": None, "name": "legacy", "response": "legacy",
            "created_by": "X", "creator_id": None, "description": None, "alias": None,
            "usage": None, "updated_at": None,
        })
        self.seed(target, target_payload)

        # Merge: upserts matching IDs, inserts new IDs, keeps unrelated rows.
        result = core.import_data(
            target, guild_export, guild_id=1, replace=False,
            backup_dir=self.tmp / "merge-backups",
        )
        self.assertEqual(result["mode"], "merge")
        self.assertEqual(result["totals"]["skipped"], 0)
        quote_ids = [
            row[0] for row in table_rows(
                target / "quotes.db", "SELECT id FROM quotes ORDER BY id"
            )
        ]
        self.assertEqual(quote_ids, [1, 2, 10, 11, 12])
        self.assertEqual(
            table_rows(target / "xp_users.db", "SELECT xp FROM user_xp WHERE user_id=1"),
            [(100,)],
        )
        self.assertEqual(
            table_rows(target / "xp_users.db", "SELECT COUNT(*) FROM user_xp"),
            [(3,)],
        )
        self.assertTrue((self.tmp / "merge-backups" / "manifest.json").is_file())

        # Replace with guild filter: only guild 1 rows removed/replaced.
        result = core.import_data(
            target, guild_export, guild_id=1, replace=True,
            backup_dir=self.tmp / "replace-backups",
        )
        self.assertEqual(result["mode"], "replace")
        quote_rows = table_rows(
            target / "quotes.db", "SELECT id, guild_id FROM quotes ORDER BY id"
        )
        self.assertEqual(quote_rows, [(1, 1), (2, 1), (11, 2), (12, None)])
        macro_rows = table_rows(
            target / "macros.db", "SELECT id, guild_id FROM macros ORDER BY id"
        )
        self.assertEqual(macro_rows, [(1, 1), (21, 2), (22, None)])
        # Global xp is replaced in full (user 3 was removed).
        self.assertEqual(
            table_rows(target / "xp_users.db", "SELECT user_id FROM user_xp ORDER BY user_id"),
            [(1,), (2,)],
        )

        # A full export imported with --guild-id filters guild rows and skips others.
        full_export = core.export_data(source, "all", guild_id=None)
        plan = core.plan_import(target, full_export, guild_id=1, replace=True)
        self.assertEqual(
            plan["counts"]["quotes"]["quotes"],
            {"imported": 2, "skipped": 2, "deleted": 2},
        )
        result = core.import_data(
            target, full_export, guild_id=1, replace=True,
            backup_dir=self.tmp / "filtered-backups",
        )
        self.assertEqual(
            table_rows(target / "quotes.db", "SELECT id FROM quotes ORDER BY id"),
            [(1,), (2,), (11,), (12,)],
        )
        self.assertTrue(result["totals"]["skipped"] >= 3)

    def test_reset_dry_run_backup_scope_guild_and_preservation(self):
        self.seed()
        with closing(sqlite3.connect(self.client / "xp_users.db")) as conn, conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS level_roles (level INTEGER PRIMARY KEY, "
                "role_id INTEGER NOT NULL, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
            )
            conn.execute("INSERT INTO level_roles(level, role_id) VALUES (10, 77)")
        with closing(sqlite3.connect(self.client / "metrics.db")) as conn, conn:
            conn.execute("CREATE TABLE bot_usage (id INTEGER PRIMARY KEY, name TEXT)")
            conn.execute("INSERT INTO bot_usage(name) VALUES ('keep')")

        backup_root = self.tmp / "reset-backups"
        preview = core.reset_data(
            self.client, "xp", dry_run=True, backup_dir=backup_root
        )
        self.assertEqual(preview["counts"]["xp"]["user_xp"], 2)
        self.assertFalse(backup_root.exists())
        self.assertEqual(
            table_rows(self.client / "xp_users.db", "SELECT COUNT(*) FROM user_xp"),
            [(2,)],
        )

        result = core.reset_data(
            self.client, "xp", backup_dir=backup_root
        )
        self.assertEqual(result["totals"]["deleted"], 2)
        self.assertTrue((backup_root / "manifest.json").is_file())
        self.assertEqual(
            result["backups"], [str(backup_root / "xp_users.db")]
        )
        self.assertEqual(
            table_rows(backup_root / "xp_users.db", "SELECT COUNT(*) FROM user_xp"),
            [(2,)],
        )
        self.assertEqual(
            table_rows(self.client / "xp_users.db", "SELECT COUNT(*) FROM user_xp"),
            [(0,)],
        )
        self.assertEqual(
            table_rows(self.client / "xp_users.db", "SELECT role_id FROM level_roles"),
            [(77,)],
        )
        self.assertEqual(
            table_rows(self.client / "metrics.db", "SELECT name FROM bot_usage"),
            [("keep",)],
        )

        # Guild-filtered reset only removes that guild's rows.
        core.reset_data(
            self.client, ["quotes", "macros"], guild_id=1,
            backup_dir=self.tmp / "guild-reset",
        )
        self.assertEqual(
            table_rows(
                self.client / "quotes.db", "SELECT id, guild_id FROM quotes ORDER BY id"
            ),
            [(3, 2), (4, None)],
        )
        self.assertEqual(
            table_rows(
                self.client / "macros.db", "SELECT id, guild_id FROM macros ORDER BY id"
            ),
            [(2, 2), (3, None)],
        )

        # Emoji and factions reset all scoped tables; unrelated DBs stay.
        core.reset_data(self.client, ["emoji", "factions"], backup_dir=self.tmp / "ef")
        for db_name, tables in (
            (
                "emojis.db",
                ["emoji_usage", "emoji_daily", "emoji_daily_user"],
            ),
            (
                "faction_data.db",
                [
                    "factions", "user_factions", "faction_scores", "war_history",
                    "war_state", "war_announcements", "war_matches", "faction_optouts",
                ],
            ),
        ):
            for table in tables:
                self.assertEqual(
                    table_rows(self.client / db_name, f'SELECT COUNT(*) FROM "{table}"'),
                    [(0,)],
                    f"{db_name}.{table}",
                )
        self.assertEqual(
            table_rows(self.client / "metrics.db", "SELECT name FROM bot_usage"),
            [("keep",)],
        )

    def test_backup_failure_blocks_reset_and_import(self):
        self.seed()
        before = core.export_data(self.client, "all", source="test")
        with mock.patch.object(core, "_snapshot_sqlite", side_effect=OSError("disk")):
            with self.assertRaises(core.DataAdminBackupError):
                core.reset_data(
                    self.client, "quotes", backup_dir=self.tmp / "fail-reset"
                )
            with self.assertRaises(core.DataAdminBackupError):
                core.import_data(
                    self.client,
                    chmod_payload(before),
                    replace=True,
                    backup_dir=self.tmp / "fail-import",
                )
        after = core.export_data(self.client, "all", source="test")
        self.assertEqual(before["datasets"], after["datasets"])

    def test_import_rollback_across_databases_and_cleanup_new_files(self):
        self.seed()
        before = core.export_data(self.client, "all", source="test")
        bad = chmod_payload(before)
        # Force a foreign-key failure in factions after xp was already written.
        bad["datasets"]["factions"]["tables"]["user_factions"]["rows"] = [
            [999, 999, "2026-01-01"]
        ]
        with self.assertRaises(core.DataAdminError):
            core.import_data(
                self.client,
                bad,
                replace=True,
                backup_dir=self.tmp / "rollback",
            )
        after = core.export_data(self.client, "all", source="test")
        self.assertEqual(before["datasets"], after["datasets"])
        self.assertTrue((self.tmp / "rollback" / "manifest.json").is_file())

        # Failure into a fresh client leaves no DB files behind.
        fresh = self.tmp / "fresh"
        fresh.mkdir()
        with self.assertRaises(core.DataAdminError):
            core.import_data(fresh, bad, backup_dir=self.tmp / "fresh-backups")
        self.assertFalse((fresh / "xp_users.db").exists())
        self.assertFalse((fresh / "faction_data.db").exists())

    def test_missing_dbs_legacy_schemas_and_status(self):
        empty = self.tmp / "empty"
        empty.mkdir()
        exported = core.export_data(empty, "all", source="test")
        self.assertEqual(len(exported["warnings"]), 5)
        self.assertTrue(
            all(
                table["present"] is False
                for dataset in exported["datasets"].values()
                for table in dataset["tables"].values()
            )
        )
        self.assertEqual(
            exported["datasets"]["xp"]["tables"]["user_xp"]["columns"][0], "user_id"
        )
        status = core.status(empty, "all")
        self.assertFalse(status["scopes"]["xp"]["exists"])
        self.assertEqual(status["scopes"]["xp"]["schema"]["applied"], 0)
        self.assertGreater(status["scopes"]["xp"]["schema"]["pending"], 0)
        reset = core.reset_data(empty, "all")
        self.assertEqual(reset["totals"]["deleted"], 0)
        self.assertEqual(reset["backups"], [])
        self.assertTrue(not any(empty.glob("*.db")))

        # Legacy quotes table (v1 schema, no guild_id/pinned).
        legacy_dir = self.tmp / "legacy"
        legacy_dir.mkdir()
        with closing(sqlite3.connect(legacy_dir / "quotes.db")) as conn, conn:
            conn.execute(
                "CREATE TABLE quotes (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "author TEXT, quote_text TEXT NOT NULL, added_by TEXT, "
                "added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, source TEXT)"
            )
            conn.execute(
                "INSERT INTO quotes(author, quote_text) VALUES ('A', 'legacy quote')"
            )
        legacy_export = core.export_data(legacy_dir, "quotes", source="test")
        legacy_table = legacy_export["datasets"]["quotes"]["tables"]["quotes"]
        self.assertNotIn("guild_id", legacy_table["columns"])
        self.assertEqual(len(legacy_table["rows"]), 1)
        guild_export = core.export_data(legacy_dir, "quotes", guild_id=1)
        self.assertEqual(
            guild_export["datasets"]["quotes"]["tables"]["quotes"]["rows"], []
        )
        self.assertTrue(guild_export["warnings"])
        guild_reset = core.reset_data(legacy_dir, "quotes", guild_id=1)
        self.assertEqual(guild_reset["totals"]["deleted"], 0)
        self.assertEqual(
            table_rows(legacy_dir / "quotes.db", "SELECT COUNT(*) FROM quotes"),
            [(1,)],
        )
        legacy_status = core.status(legacy_dir, "quotes", guild_id=1)
        self.assertEqual(
            legacy_status["scopes"]["quotes"]["row_counts"]["quotes"], 0
        )

        # Import legacy export migrates and preserves legacy row as unscoped.
        upgraded = self.tmp / "upgraded"
        upgraded.mkdir()
        core.import_data(upgraded, legacy_export)
        row = table_rows(
            upgraded / "quotes.db",
            "SELECT id, quote_text, guild_id, pinned FROM quotes",
        )
        self.assertEqual(row, [(1, "legacy quote", None, 0)])
        # Guild-filtered import of a legacy payload skips rows without guild_id.
        filtered = self.tmp / "filtered"
        filtered.mkdir()
        plan = core.plan_import(filtered, legacy_export, guild_id=1)
        self.assertEqual(plan["totals"]["imported"], 0)
        self.assertEqual(plan["totals"]["skipped"], 1)
        core.import_data(filtered, legacy_export, guild_id=1)
        self.assertEqual(
            table_rows(filtered / "quotes.db", "SELECT COUNT(*) FROM quotes"),
            [(0,)],
        )

        # Missing table in an existing DB exports empty for that table.
        partial = self.tmp / "partial"
        partial.mkdir()
        with closing(sqlite3.connect(partial / "emojis.db")) as conn, conn:
            conn.execute(
                "CREATE TABLE emoji_usage (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "user_id INTEGER NOT NULL, emoji TEXT NOT NULL, "
                "usage_count INTEGER DEFAULT 1, last_used TIMESTAMP, "
                "UNIQUE(user_id, emoji))"
            )
            conn.execute(
                "INSERT INTO emoji_usage(user_id, emoji, usage_count) VALUES (1, '👍', 2)"
            )
        partial_export = core.export_data(partial, "emoji", source="test")
        tables = partial_export["datasets"]["emoji"]["tables"]
        self.assertEqual(tables["emoji_usage"]["rows"][0][1:4], [1, "👍", 2])
        self.assertFalse(tables["emoji_daily"]["present"])
        self.assertEqual(tables["emoji_daily"]["rows"], [])

    def test_no_secret_leak_in_cli_errors_backups_and_status(self):
        sentinel = "TOP-SECRET-QUOTE-VALUE-123"
        payload = sample_payload(self.client)
        payload["datasets"]["quotes"]["tables"]["quotes"]["rows"][0][2] = sentinel
        payload["datasets"]["macros"]["tables"]["macros"]["rows"][0][3] = sentinel
        self.seed(self.client, payload)

        out = self.tmp / "secret-export.json"
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = cli.main([
                "--client-dir", str(self.client), "export", "--out", str(out),
            ])
        self.assertEqual(code, 0)
        self.assertNotIn(sentinel, stdout.getvalue())
        self.assertNotIn(sentinel, stderr.getvalue())
        self.assertIn(sentinel, out.read_text(encoding="utf-8"))

        backup_dir = self.tmp / "secret-backups"
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            cli.main([
                "--client-dir", str(self.client), "reset", "quotes", "--yes",
                "--backup-dir", str(backup_dir),
            ])
        manifest = (backup_dir / "manifest.json").read_text(encoding="utf-8")
        self.assertNotIn(sentinel, manifest)

        # Invalid typed payload must not echo the stored value.
        bad_payload = json.loads(out.read_text(encoding="utf-8"))
        bad_payload["datasets"]["xp"]["tables"]["user_xp"]["rows"][0][0] = sentinel
        bad_file = self.tmp / "bad.json"
        bad_file.write_text(json.dumps(bad_payload), encoding="utf-8")
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = cli.main([
                "--client-dir", str(self.client), "import", "--in", str(bad_file),
                "--yes",
            ])
        self.assertEqual(code, 2)
        self.assertNotIn(sentinel, stdout.getvalue())
        self.assertNotIn(sentinel, stderr.getvalue())

        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            cli.main(["--client-dir", str(self.client), "status"])
        self.assertNotIn(sentinel, stdout.getvalue())
        self.assertNotIn(sentinel, stderr.getvalue())

    def test_cli_exit_codes_confirmation_and_root_execution(self):
        self.seed()
        # Non-interactive reset/import without --yes refuse and change nothing.
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = cli.main(["--client-dir", str(self.client), "reset", "xp"])
        self.assertEqual(code, 1)
        self.assertIn("--yes", stderr.getvalue())
        self.assertEqual(
            table_rows(self.client / "xp_users.db", "SELECT COUNT(*) FROM user_xp"),
            [(2,)],
        )

        export_file = self.tmp / "all.json"
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(
                cli.main([
                    "--client-dir", str(self.client), "export", "--out", str(export_file),
                ]),
                0,
            )

        # Dry-run import/reset do not write or create backups.
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(
                cli.main([
                    "--client-dir", str(self.client), "import", "--in", str(export_file),
                    "--dry-run",
                ]),
                0,
            )
            self.assertEqual(
                cli.main([
                    "--client-dir", str(self.client), "reset", "xp", "--dry-run",
                ]),
                0,
            )
        self.assertFalse((self.client / "backups" / "pre-data-admin").exists())

        # --yes reset works and creates the default timestamped backup.
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = cli.main([
                "--client-dir", str(self.client), "reset", "xp", "--yes",
            ])
        self.assertEqual(code, 0)
        backup_dirs = list((self.client / "backups" / "pre-data-admin").iterdir())
        self.assertEqual(len(backup_dirs), 1)
        self.assertTrue((backup_dirs[0] / "xp_users.db").is_file())
        self.assertTrue((backup_dirs[0] / "manifest.json").is_file())

        # Import --yes restore works.
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = cli.main([
                "--client-dir", str(self.client), "import", "--in", str(export_file),
                "--yes",
            ])
        self.assertEqual(code, 0)
        self.assertEqual(
            table_rows(self.client / "xp_users.db", "SELECT COUNT(*) FROM user_xp"),
            [(2,)],
        )

        # Exit codes: validation 2, runtime 1.
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(
                cli.main(["--client-dir", str(self.client), "export", "--scope", "bogus"]),
                2,
            )
            self.assertEqual(
                cli.main([
                    "--client-dir", str(self.client), "import", "--in",
                    str(self.tmp / "missing.json"), "--yes",
                ]),
                1,
            )
            bad_json = self.tmp / "bad.json"
            bad_json.write_text("{not json", encoding="utf-8")
            self.assertEqual(
                cli.main([
                    "--client-dir", str(self.client), "import", "--in", str(bad_json),
                    "--yes",
                ]),
                2,
            )
            self.assertEqual(
                cli.main(["--client-dir", str(self.tmp / "nope"), "status"]),
                1,
            )
            self.assertEqual(
                cli.main(["--client-dir", str(self.client), "reset"]),
                2,
            )

        # Status JSON and help.
        stdout = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(io.StringIO()):
            code = cli.main([
                "--client-dir", str(self.client), "status", "--json",
            ])
        self.assertEqual(code, 0)
        parsed = json.loads(stdout.getvalue())
        self.assertEqual(parsed["scopes"]["xp"]["row_counts"]["user_xp"], 2)

        # Script executes from repo root without env credentials.
        script = REPO_ROOT / "scripts" / "data_admin.py"
        self.assertTrue(os.access(script, os.X_OK))
        self.assertTrue(script.read_text(encoding="utf-8").startswith("#!/usr/bin/env python3"))
        empty = self.tmp / "subprocess-client"
        empty.mkdir()
        completed = subprocess.run(
            [
                sys.executable,
                str(script),
                "--client-dir",
                str(empty),
                "status",
                "--json",
            ],
            cwd=str(REPO_ROOT),
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(json.loads(completed.stdout)["scopes"]["xp"]["exists"], False)


def chmod_payload(payload):
    """Deep-copy a payload and change xp user 1 so replace has something to write."""
    copied = json.loads(json.dumps(payload))
    rows = copied["datasets"]["xp"]["tables"]["user_xp"]
    id_index = rows["columns"].index("user_id")
    xp_index = rows["columns"].index("xp")
    for row in rows["rows"]:
        if row[id_index] == 1:
            row[xp_index] = 12345
    return copied


if __name__ == "__main__":
    unittest.main()
