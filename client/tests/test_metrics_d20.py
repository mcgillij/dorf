import asyncio
import json
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot import metrics
from bot.db import open_db
from bot.migrations import METRICS_MIGRATIONS, migrate_database
from bot.workers import process_response_worker as worker


def test_migration_adds_metric_events_table_and_indexes(tmp_path):
    path = tmp_path / "metrics.db"
    result = migrate_database(path, METRICS_MIGRATIONS, "metrics.db")
    assert any(record.name == "create_metric_events" for record in result.applied)
    with closing(sqlite3.connect(path)) as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert "metric_events" in tables
        columns = [row[1] for row in conn.execute("PRAGMA table_info(metric_events)")]
        assert columns == [
            "id", "kind", "name", "outcome", "duration_ms", "user_id",
            "channel_id", "guild_id", "source", "error_type", "timestamp",
        ]
        indexes = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            )
        }
        assert {"metric_events_scope", "metric_events_kind_time"} <= indexes
        versions = {
            row[0] for row in conn.execute("SELECT version FROM schema_migrations")
        }
        assert 5 in versions


def test_record_event_metadata_validation_and_async_write():
    assert metrics.record_event(
        "voice",
        "response",
        outcome="failure",
        duration_ms=123.4567,
        user_id=1,
        channel_id=2,
        guild_id=3,
        source="voice",
        error_type="TimeoutError",
        timestamp="2026-01-10 12:00:00",
    )
    assert metrics.record_event(
        "llm",
        "chat",
        outcome="ok",
        duration_ms=float("nan"),
    )
    assert metrics.record_event("bogus", "chat") is False
    assert metrics.record_event("voice", "bad name") is False
    assert metrics.record_event("voice", "response", outcome="weird") is True
    assert asyncio.run(
        metrics.record_event_async(
            "image",
            "img",
            outcome="cancelled",
            duration_ms=50,
            guild_id=3,
            source="discord",
        )
    )
    with closing(open_db(metrics.METRICS_DB)) as conn:
        rows = conn.execute(
            "SELECT kind, name, outcome, duration_ms, user_id, channel_id, "
            "guild_id, source, error_type, timestamp FROM metric_events ORDER BY id"
        ).fetchall()
        columns = [row[1] for row in conn.execute("PRAGMA table_info(metric_events)")]
    assert rows[0] == (
        "voice", "response", "failure", 123.457, 1, 2, 3, "voice",
        "TimeoutError", "2026-01-10 12:00:00",
    )
    assert rows[1][0:4] == ("llm", "chat", "success", None)
    assert rows[2][2] == "failure"
    assert rows[3][0:4] == ("image", "img", "cancelled", 50.0)
    for forbidden in ("prompt", "message", "answer", "attachment", "text"):
        assert forbidden not in columns


def test_parse_report_filters_timezone_and_bounds():
    now = datetime(2026, 1, 15, 12, 0, tzinfo=timezone.utc)
    parsed = metrics.parse_report_filters(
        "type=voice,image from=2026-01-10 to=2026-01-11",
        allowed_types=("voice", "image"),
        timezone_name="America/New_York",
        now=now,
    )
    assert parsed.types == ("voice", "image")
    assert parsed.timezone_name == "America/New_York"
    assert parsed.start_utc == "2026-01-10 05:00:00"
    assert parsed.end_utc == "2026-01-12 05:00:00"
    clauses, params = parsed.conditions(type_column="kind")
    assert clauses[0] == "kind IN (?,?)"
    assert params == ["voice", "image", "2026-01-10 05:00:00", "2026-01-12 05:00:00"]

    days = metrics.parse_report_filters(
        "--type voice --days 3",
        allowed_types=("voice",),
        timezone_name="America/New_York",
        now=now,
    )
    assert days.start_date.isoformat() == "2026-01-13"
    assert days.end_date.isoformat() == "2026-01-15"
    assert days.start_utc == "2026-01-13 05:00:00"
    assert days.end_utc == "2026-01-16 05:00:00"

    bare = metrics.parse_report_filters(
        "voice", allowed_types=("voice",), timezone_name="UTC", now=now
    )
    assert bare.types == ("voice",)
    assert bare.start_utc is None
    assert bare.end_utc is None

    for raw, match in (
        ("type=message", "Unknown type"),
        ("from=bad", "from must be YYYY-MM-DD"),
        ("from=2026-02-30", "from must be a valid date"),
        ("from=2026-01-10 to=2026-01-01", "on or before"),
        ("from=2024-01-01 to=2026-01-10", "at most"),
        ("days=0", "days must be between"),
        ("unknown=1", "Unknown filter"),
        ("--from", "needs a value"),
    ):
        with pytest.raises(ValueError, match=match):
            metrics.parse_report_filters(raw, allowed_types=("voice",), now=now)


def _seed_metric_events():
    metrics.Metrics.ensure_tables(None)
    with closing(open_db(metrics.METRICS_DB)) as conn, conn:
        conn.executemany(
            """
            INSERT INTO metric_events
                (kind, name, outcome, duration_ms, guild_id, timestamp)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                ("voice", "response", "success", 100, 1, "2026-01-10 12:00:00"),
                ("voice", "response", "success", 300, 1, "2026-01-10 13:00:00"),
                ("voice", "response", "failure", 400, 1, "2026-01-10 14:00:00"),
                ("image", "img", "failure", 50, 1, "2026-01-10 12:00:00"),
                ("voice", "response", "success", 999, 2, "2026-01-10 12:00:00"),
                ("voice", "response", "success", 10, 1, "2026-01-12 12:00:00"),
            ],
        )


def test_metrics_command_filters_guild_type_and_date():
    _seed_metric_events()
    cog = metrics.Metrics.__new__(metrics.Metrics)
    ctx = SimpleNamespace(guild=SimpleNamespace(id=1), author=SimpleNamespace(id=42), send=AsyncMock())
    asyncio.run(
        cog.metrics_summary.callback(
            cog, ctx, filters="type=voice from=2026-01-10 to=2026-01-10"
        )
    )
    text = ctx.send.await_args.args[0]
    assert "Operational metrics" in text
    assert "`voice/response` success: 2" in text
    assert "`voice/response` failure: 1" in text
    assert "avg 200ms" in text
    assert "image/" not in text
    assert "999" not in text

    asyncio.run(
        cog.metrics_summary.callback(
            cog, ctx, filters="type=image from=2026-01-10 to=2026-01-10"
        )
    )
    text = ctx.send.await_args.args[0]
    assert "`image/img` failure: 1" in text
    assert "voice/" not in text

    asyncio.run(cog.metrics_summary.callback(cog, ctx, filters="from=2026-01-12 to=2026-01-12"))
    text = ctx.send.await_args.args[0]
    assert "`voice/response` success: 1" in text
    assert "avg 10ms" in text

    asyncio.run(cog.metrics_summary.callback(cog, ctx, filters="type=message"))
    assert "Invalid filter" in ctx.send.await_args.args[0]
    asyncio.run(cog.metrics_summary.callback(cog, ctx, filters="from=2026-02-01 to=2026-01-01"))
    assert "Invalid filter" in ctx.send.await_args.args[0]


def test_bot_usage_reports_support_type_and_date_filters_with_timezone(monkeypatch):
    monkeypatch.setattr(metrics.tasks.Loop, "start", Mock())
    metrics.Metrics.ensure_tables(None)
    cog = metrics.Metrics(None)
    cog.create_plot_and_send = AsyncMock()
    monkeypatch.setattr(metrics, "_user_timezone_name", lambda ctx: "Asia/Tokyo")
    with closing(open_db(metrics.METRICS_DB)) as conn, conn:
        conn.executemany(
            "INSERT INTO bot_usage (type, name, user_id, channel_id, guild_id, timestamp) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("message", None, 10, 100, 1, "2026-01-10 20:00:00"),
                ("command", "derf", 10, 100, 1, "2026-01-10 10:00:00"),
                ("message", None, 11, 101, 1, "2026-01-10 10:00:00"),
                ("message", None, 10, 100, 2, "2026-01-11 01:00:00"),
            ],
        )
    ctx = SimpleNamespace(
        guild=SimpleNamespace(id=1, get_member=lambda uid: SimpleNamespace(display_name=f"u{uid}")),
        author=SimpleNamespace(id=10),
        send=AsyncMock(),
    )
    asyncio.run(
        cog.activity_over_time.callback(
            cog, ctx, filters="type=message from=2026-01-11 to=2026-01-11"
        )
    )
    df = cog.create_plot_and_send.await_args.args[1]
    # Tokyo Jan 11 includes the 2026-01-10 20:00 UTC row (Jan 11 05:00 local)
    # but not the 2026-01-10 10:00 UTC row or other guild.
    assert df["message"].sum() == 1

    asyncio.run(
        cog.activity_over_time.callback(
            cog, ctx, filters="type=command from=2026-01-10 to=2026-01-10"
        )
    )
    df = cog.create_plot_and_send.await_args.args[1]
    assert list(df.columns) == ["command"]
    assert df["command"].sum() == 1

    asyncio.run(
        cog.top_users.callback(cog, ctx, filters="type=command from=2026-01-10 to=2026-01-10")
    )
    top = cog.create_plot_and_send.await_args.args[1]
    assert top.sum() == 1

    asyncio.run(
        cog.command_usage.callback(cog, ctx, filters="from=2026-01-10 to=2026-01-10")
    )
    usage = cog.create_plot_and_send.await_args.args[1]
    assert usage["count"].to_dict() == {"derf": 1}

    asyncio.run(
        cog.command_trends.callback(
            cog, ctx, "derf", filters="from=2026-01-10 to=2026-01-10"
        )
    )
    trends = cog.create_plot_and_send.await_args.args[1]
    assert trends["count"].sum() == 1

    asyncio.run(cog.activity_over_time.callback(cog, ctx, filters="type=nope"))
    assert "Invalid filter" in ctx.send.await_args.args[0]
    asyncio.run(
        cog.activity_over_time.callback(cog, ctx, filters="from=2026-02-01 to=2026-01-01")
    )
    assert "Invalid filter" in ctx.send.await_args.args[0]

    # Guild scoping remains enforced for every report command.
    with closing(open_db(metrics.METRICS_DB)) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM bot_usage WHERE guild_id = 2"
        ).fetchone() == (1,)


class WorkerRedis:
    def __init__(self):
        self.data = {}

    async def exists(self, key):
        return int(key in self.data)

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value, ex=None, nx=False):
        if nx and key in self.data:
            return None
        self.data[key] = value
        return True

    async def delete(self, *keys):
        for key in keys:
            self.data.pop(key, None)
        return len(keys)

    async def mget(self, keys):
        return [self.data.get(key) for key in keys]

    async def eval(self, script, count, *args):
        return 1


def _worker_queue(fake, name="response_queue"):
    return SimpleNamespace(
        name=name, redis=fake, inflight=f"{name}:inflight", settle=AsyncMock()
    )


def test_worker_records_pet_and_llm_events_for_success_failure_and_cancel(monkeypatch):
    metrics.Metrics.ensure_tables(None)

    async def scenario():
        success_fake = WorkerRedis()
        success_fake.data["request_stage:ok-id"] = json.dumps({
            "request_id": "ok-id", "stage": "queued", "source": "android",
            "queued_at": time.time(),
        })
        publish = AsyncMock(return_value=1)
        monkeypatch.setattr(worker, "_publish_result", publish)
        bot = SimpleNamespace(
            llm=SimpleNamespace(get_response=AsyncMock(return_value="answer")),
            persona="derf",
        )
        await worker._answer_request(
            _worker_queue(success_fake),
            json.dumps({"unique_id": "ok-id", "message": "hi", "source": "android"}),
            "response",
            bot,
        )

        fail_fake = WorkerRedis()
        fail_fake.data["request_stage:bad-id"] = json.dumps({
            "request_id": "bad-id", "stage": "queued", "source": "godot",
            "queued_at": time.time(),
        })
        fail_bot = SimpleNamespace(
            llm=SimpleNamespace(get_response=AsyncMock(side_effect=RuntimeError("down"))),
            persona="derf",
        )
        await worker._answer_request(
            _worker_queue(fail_fake),
            json.dumps({"unique_id": "bad-id", "message": "hi", "source": "godot"}),
            "response",
            fail_bot,
        )

        cancel_fake = WorkerRedis()
        cancel_fake.data["request_stage:cancel-id"] = json.dumps({
            "request_id": "cancel-id", "stage": "queued", "source": "android",
            "queued_at": time.time(),
        })
        cancel_fake.data["request_cancel:cancel-id"] = "1"
        cancel_bot = SimpleNamespace(
            llm=SimpleNamespace(get_response=AsyncMock(return_value="never")),
            persona="derf",
        )
        await worker._answer_request(
            _worker_queue(cancel_fake),
            json.dumps({"unique_id": "cancel-id", "message": "hi", "source": "android"}),
            "response",
            cancel_bot,
        )

    asyncio.run(scenario())
    with closing(open_db(metrics.METRICS_DB)) as conn:
        rows = conn.execute(
            "SELECT kind, name, outcome, duration_ms, error_type "
            "FROM metric_events ORDER BY id"
        ).fetchall()
    llm_rows = [row for row in rows if row[0] == "llm"]
    pet_rows = [row for row in rows if row[0] == "pet"]
    assert ("llm", "chat", "success") in [row[:3] for row in llm_rows]
    assert any(
        row[0:3] == ("llm", "chat", "failure") and row[4] == "RuntimeError"
        for row in llm_rows
    )
    assert all(row[3] is not None and row[3] >= 0 for row in llm_rows)
    outcomes = {row[2] for row in pet_rows}
    assert {"success", "failure", "cancelled"} <= outcomes
    assert all(row[3] is not None for row in pet_rows)
