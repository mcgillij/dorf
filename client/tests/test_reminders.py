"""Tests for reminders persistence, parsing, scheduler, commands, and tools."""

import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot import db, preferences, reminder_cog, reminders
from bot.migrations import apply_migrations, migration_status
from bot.tools import intents
from bot.tools import reminders as reminder_tools
from bot.tools.context import ToolContext, use_tool_context


UTC = timezone.utc


@pytest.fixture
def reminder_env(tmp_path, monkeypatch):
    reminders_db = tmp_path / "reminders.db"
    prefs_db = tmp_path / "preferences.db"
    monkeypatch.setenv("REMINDERS_DB", str(reminders_db))
    monkeypatch.setenv("PREFERENCES_DB", str(prefs_db))
    monkeypatch.setattr(reminders, "REMINDERS_DB", reminders_db)
    monkeypatch.setattr(preferences, "PREFERENCES_DB", prefs_db)
    monkeypatch.setattr(reminder_cog.tasks.Loop, "start", Mock())
    reminders.init_reminders_db(str(reminders_db))
    return reminders_db


def _dt(year, month, day, hour, minute=0, second=0):
    return datetime(year, month, day, hour, minute, second, tzinfo=UTC)


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, seconds",
    [
        ("10m", 600),
        ("1h30m", 5400),
        ("2d", 172800),
        ("in 10m", 600),
        ("45s", 45),
        ("1h 30m", 5400),
        ("1D", 86400),
    ],
)
def test_parse_duration_accepts_relative_forms(text, seconds):
    assert reminders.parse_duration(text) == seconds


@pytest.mark.parametrize(
    "text",
    ["", "   ", "0m", "4s", "abc", "10", "10x", "in", "10m 5", "366d", "1h-2m"],
)
def test_parse_duration_rejects_invalid_and_out_of_bounds(text):
    with pytest.raises(ValueError):
        reminders.parse_duration(text)


@pytest.mark.parametrize(
    "text, expected",
    [
        ("daily 09:30", (9, 30)),
        ("09:30 daily", (9, 30)),
        ("at 09:30 daily", (9, 30)),
        ("daily at 09:30", (9, 30)),
        ("9:05 daily", (9, 5)),
        ("DAILY 23:59", (23, 59)),
    ],
)
def test_parse_daily_time_accepts_forms(text, expected):
    assert reminders.parse_daily_time(text) == expected


@pytest.mark.parametrize(
    "text",
    ["daily 24:00", "daily 09:60", "daily 930", "09:30", "daily", "tomorrow 09:30"],
)
def test_parse_daily_time_rejects_invalid(text):
    with pytest.raises(ValueError):
        reminders.parse_daily_time(text)


@pytest.mark.parametrize(
    "text, schedule, message",
    [
        ("10m Take meds", "10m", "Take meds"),
        ("in 1h30m Call mom", "in 1h30m", "Call mom"),
        ("daily 09:30 Standup", "daily 09:30", "Standup"),
        ("09:30 daily Standup", "09:30 daily", "Standup"),
        ("at 09:30 daily Standup", "at 09:30 daily", "Standup"),
    ],
)
def test_split_schedule_and_message(text, schedule, message):
    assert reminders.split_schedule_and_message(text) == (schedule, message)


@pytest.mark.parametrize(
    "text",
    ["", "10m", "daily 09:30", "soon take meds", "daily late Standup"],
)
def test_split_schedule_and_message_rejects_bad_input(text):
    with pytest.raises(ValueError):
        reminders.split_schedule_and_message(text)


# ---------------------------------------------------------------------------
# Timezone / DST
# ---------------------------------------------------------------------------


def test_next_daily_run_keeps_local_time_across_spring_forward():
    # 2026-03-08 US DST starts: 09:30 local is 13:30 UTC (EDT), not 14:30.
    after = datetime(2026, 3, 7, 15, 0, tzinfo=UTC)  # 10:00 EST, past 09:30
    result = reminders.next_daily_run(9, 30, "America/New_York", after)
    assert result == datetime(2026, 3, 8, 13, 30, tzinfo=UTC)


def test_next_daily_run_keeps_local_time_across_fall_back():
    # 2026-11-01 US DST ends: 09:30 local is 14:30 UTC (EST), not 13:30.
    after = datetime(2026, 10, 31, 15, 0, tzinfo=UTC)  # 11:00 EDT, past 09:30
    result = reminders.next_daily_run(9, 30, "America/New_York", after)
    assert result == datetime(2026, 11, 1, 14, 30, tzinfo=UTC)


def test_next_daily_run_is_strictly_future():
    after = datetime(2026, 1, 1, 9, 30, tzinfo=UTC)
    result = reminders.next_daily_run(9, 30, "UTC", after)
    assert result == datetime(2026, 1, 2, 9, 30, tzinfo=UTC)


def test_create_daily_reminder_converts_user_timezone(reminder_env):
    reminder = reminders.create_reminder(
        5,
        10,
        100,
        "daily 09:30",
        "Standup",
        timezone_name="America/New_York",
        now=_dt(2026, 1, 1, 12, 0),
    )
    assert reminder.kind == "daily"
    assert reminder.timezone == "America/New_York"
    assert reminder.hour == 9 and reminder.minute == 30
    # 09:30 EST on 2026-01-01 is 14:30 UTC; 12:00 UTC is 07:00 local, still ahead.
    assert reminder.run_at == "2026-01-01 14:30:00"


def test_create_uses_saved_user_timezone_preference(reminder_env):
    preferences.set_preferences(7, timezone="Asia/Kolkata")
    reminder = reminders.create_reminder(
        7, 10, 100, "daily 09:30", "Chai", now=_dt(2026, 1, 1, 0, 0)
    )
    assert reminder.timezone == "Asia/Kolkata"
    # 09:30 IST is 04:00 UTC.
    assert reminder.run_at == "2026-01-01 04:00:00"
    assert "(Asia/Kolkata)" in reminders.format_local_time(
        reminder.run_at_datetime, reminder.timezone
    )


# ---------------------------------------------------------------------------
# Migrations
# ---------------------------------------------------------------------------


def test_reminders_migrations_and_startup_spec(reminder_env):
    status = migration_status(
        reminder_env, reminders.REMINDERS_MIGRATIONS, db_name="reminders.db"
    )
    assert status.up_to_date
    assert status.applied_count == len(reminders.REMINDERS_MIGRATIONS)
    specs = {spec.name: spec for spec in db.startup_database_specs()}
    assert "reminders.db" in specs
    assert specs["reminders.db"].migrations == reminders.REMINDERS_MIGRATIONS
    assert any(str(path).endswith("reminders.db") for path in db.SQLITE_FILES)


def test_legacy_reminders_table_is_upgraded_with_backup(tmp_path, monkeypatch):
    path = tmp_path / "legacy-reminders.db"
    backup_dir = tmp_path / "backups"
    monkeypatch.setenv("DORF_MIGRATION_BACKUP_DIR", str(backup_dir))
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "CREATE TABLE reminders (id INTEGER PRIMARY KEY, user_id INTEGER, message TEXT)"
        )
        conn.execute(
            "INSERT INTO reminders(id, user_id, message) VALUES (1, 42, 'legacy note')"
        )
    with closing(db.open_db(str(path))) as conn:
        result = apply_migrations(
            conn,
            reminders.REMINDERS_MIGRATIONS,
            "reminders.db",
            path=path,
        )
    assert result.applied_count == len(reminders.REMINDERS_MIGRATIONS)
    assert result.backup_path is not None
    assert any(backup_dir.iterdir())
    with closing(sqlite3.connect(path)) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(reminders)")}
        row = conn.execute(
            "SELECT user_id, message, kind, status, attempts, max_attempts "
            "FROM reminders WHERE id = 1"
        ).fetchone()
    assert {
        "guild_id",
        "channel_id",
        "kind",
        "run_at",
        "timezone",
        "status",
        "attempts",
        "max_attempts",
        "delivery_status",
        "created_at",
        "updated_at",
    } <= columns
    assert row == (42, "legacy note", "once", "pending", 0, 3)
    rerun = reminders.init_reminders_db(str(path))
    assert rerun is None
    assert not list(backup_dir.glob("*.bak"))[1:]


# ---------------------------------------------------------------------------
# CRUD, limits, permissions, guild scope
# ---------------------------------------------------------------------------


def test_create_list_get_and_validation(reminder_env):
    now = _dt(2026, 1, 1, 12, 0)
    created = reminders.create_reminder(
        5, 10, 100, "10m", "Take meds", timezone_name="UTC", now=now
    )
    assert created.id > 0
    assert created.run_at == "2026-01-01 12:10:00"
    assert created.status == "pending"
    assert created.kind == "once"
    assert created.timezone == "UTC"
    assert created.attempts == 0 and created.max_attempts == 3
    assert created.guild_id == 10 and created.channel_id == 100
    assert reminders.get_reminder(created.id).message == "Take meds"
    listed = reminders.list_reminders(5)
    assert [row.id for row in listed] == [created.id]

    with pytest.raises(ValueError, match="empty"):
        reminders.create_reminder(5, 10, 100, "10m", "   ", now=now)
    with pytest.raises(ValueError, match="too long"):
        reminders.create_reminder(
            5, 10, 100, "10m", "x" * 501, now=now
        )
    with pytest.raises(ValueError, match="Discord user"):
        reminders.create_reminder(None, 10, 100, "10m", "msg", now=now)
    with pytest.raises(ValueError):
        reminders.create_reminder(5, 10, 100, "nonsense", "msg", now=now)


def test_per_user_active_limit_policy(reminder_env):
    now = _dt(2026, 1, 1, 12, 0)
    for index in range(reminders.MAX_REMINDERS_PER_USER):
        reminders.create_reminder(
            5, 10, 100, "10m", f"note {index}", timezone_name="UTC", now=now
        )
    with pytest.raises(reminders.ReminderLimitError):
        reminders.create_reminder(
            5, 10, 100, "10m", "one too many", timezone_name="UTC", now=now
        )
    first = reminders.list_reminders(5)[0]
    reminders.cancel_reminder(first.id, user_id=5, guild_id=10)
    reminders.create_reminder(
        5, 10, 100, "10m", "room again", timezone_name="UTC", now=now
    )


def test_cancel_permissions_guild_scope_and_inactive_listing(reminder_env):
    now = _dt(2026, 1, 1, 12, 0)
    reminder = reminders.create_reminder(
        5, 10, 100, "10m", "secret", timezone_name="UTC", now=now
    )
    with pytest.raises(reminders.ReminderPermissionError):
        reminders.cancel_reminder(reminder.id, user_id=6, guild_id=10)
    with pytest.raises(reminders.ReminderNotFound):
        reminders.cancel_reminder(reminder.id, user_id=5, guild_id=99)
    with pytest.raises(reminders.ReminderNotFound):
        reminders.cancel_reminder(
            reminder.id, user_id=5, guild_id=99, is_moderator=True
        )
    cancelled = reminders.cancel_reminder(
        reminder.id, user_id=5, guild_id=10, now=now
    )
    assert cancelled.status == "cancelled"
    # Idempotent cancel.
    assert (
        reminders.cancel_reminder(reminder.id, user_id=5, guild_id=10).status
        == "cancelled"
    )
    assert reminders.list_reminders(5) == []
    inactive = reminders.list_reminders(5, include_inactive=True)
    assert [row.id for row in inactive] == [reminder.id]
    assert reminders.list_reminders(5, guild_id=99) == []

    second = reminders.create_reminder(
        6, 10, 100, "10m", "mod target", timezone_name="UTC", now=now
    )
    moderated = reminders.cancel_reminder(
        second.id, user_id=5, guild_id=10, is_moderator=True
    )
    assert moderated.status == "cancelled"
    done = reminders.create_reminder(
        5, 10, 100, "10m", "already sent", timezone_name="UTC", now=now
    )
    claimed = reminders.claim_due(now=_dt(2026, 1, 1, 12, 10), publish=False)
    assert claimed[0].id == done.id
    reminders.record_delivery(done.id, delivered=True, publish=False, now=now)
    with pytest.raises(reminders.ReminderNotActive):
        reminders.cancel_reminder(done.id, user_id=5, guild_id=10)


# ---------------------------------------------------------------------------
# Atomic claim / restart recovery
# ---------------------------------------------------------------------------


def test_claim_due_is_due_only_and_single_claim(reminder_env):
    now = _dt(2026, 1, 1, 12, 0)
    reminder = reminders.create_reminder(
        5, 10, 100, "10m", "Take meds", timezone_name="UTC", now=now
    )
    assert reminders.claim_due(now=_dt(2026, 1, 1, 12, 9), publish=False) == []
    claimed = reminders.claim_due(
        now=_dt(2026, 1, 1, 12, 10), publish=False
    )
    assert [row.id for row in claimed] == [reminder.id]
    assert claimed[0].status == "running"
    assert claimed[0].attempts == 1
    assert claimed[0].delivery_status == "sending"
    assert claimed[0].last_attempt == "2026-01-01 12:10:00"
    assert reminders.claim_due(now=_dt(2026, 1, 1, 12, 11), publish=False) == []


def test_concurrent_claimers_never_duplicate_a_reminder(reminder_env):
    now = _dt(2026, 1, 1, 12, 0)
    reminder = reminders.create_reminder(
        5, 10, 100, "10m", "Only once", timezone_name="UTC", now=now
    )
    due = _dt(2026, 1, 1, 12, 10)
    path = str(reminder_env)

    def claim():
        return reminders.claim_due(now=due, limit=5, publish=False, db_path=path)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: claim(), range(2)))
    ids = [row.id for batch in results for row in batch]
    assert ids == [reminder.id]
    assert reminders.get_reminder(reminder.id).attempts == 1


def test_restart_recovery_resets_stale_running(reminder_env):
    now = _dt(2026, 1, 1, 12, 0)
    reminder = reminders.create_reminder(
        5, 10, 100, "10m", "Interrupted", timezone_name="UTC", now=now
    )
    reminders.claim_due(now=_dt(2026, 1, 1, 12, 10), publish=False)
    assert reminders.recover_stale_running(now=now) == 1
    recovered = reminders.get_reminder(reminder.id)
    assert recovered.status == "pending"
    assert recovered.delivery_status == "interrupted"
    assert recovered.attempts == 1
    assert reminders.recover_stale_running(now=now) == 0


# ---------------------------------------------------------------------------
# Delivery
# ---------------------------------------------------------------------------


class FakeChannel:
    def __init__(self, guild_id=10, error=None):
        self.guild = SimpleNamespace(id=guild_id) if guild_id is not None else None
        self.error = error
        self.sent = []

    async def send(self, text):
        if self.error is not None:
            raise self.error
        self.sent.append(text)


class FakeUser:
    def __init__(self, error=None):
        self.error = error
        self.sent = []

    async def send(self, text):
        if self.error is not None:
            raise self.error
        self.sent.append(text)


class FakeBot:
    def __init__(self, channel=None, user=None, fetch_user=None, fetch_error=None):
        self.channel = channel
        self.user = user
        self.fetch_user_target = fetch_user
        self.fetch_error = fetch_error

    def get_channel(self, channel_id):
        return self.channel

    def get_user(self, user_id):
        return self.user

    async def fetch_user(self, user_id):
        if self.fetch_error is not None:
            raise self.fetch_error
        return self.fetch_user_target


def _claim_at(reminder_id, when):
    claimed = reminders.claim_due(now=when, publish=False)
    assert [row.id for row in claimed] == [reminder_id]
    return claimed[0]


def test_delivery_success_mentions_user_and_marks_done(reminder_env):
    now = _dt(2026, 1, 1, 12, 0)
    reminder = reminders.create_reminder(
        5, 10, 100, "10m", "Take meds", timezone_name="UTC", now=now
    )
    channel = FakeChannel(guild_id=10)
    bot = FakeBot(channel=channel)
    due = _dt(2026, 1, 1, 12, 10)
    claimed = _claim_at(reminder.id, due)
    updated = asyncio.run(
        reminder_cog.deliver_reminder(bot, claimed, now=due)
    )
    assert len(channel.sent) == 1
    assert "<@5>" in channel.sent[0]
    assert "Take meds" in channel.sent[0]
    assert updated.status == "done"
    assert updated.delivery_status == "delivered"
    assert updated.last_run == "2026-01-01 12:10:00"


def test_delivery_falls_back_to_dm_for_missing_or_wrong_guild_channel(reminder_env):
    now = _dt(2026, 1, 1, 12, 0)
    reminder = reminders.create_reminder(
        5, 10, 100, "10m", "DM me", timezone_name="UTC", now=now
    )
    wrong_channel = FakeChannel(guild_id=99)
    user = FakeUser()
    bot = FakeBot(channel=wrong_channel, user=user)
    due = _dt(2026, 1, 1, 12, 10)
    claimed = _claim_at(reminder.id, due)
    updated = asyncio.run(
        reminder_cog.deliver_reminder(bot, claimed, now=due)
    )
    assert wrong_channel.sent == []
    assert len(user.sent) == 1 and "DM me" in user.sent[0]
    assert updated.status == "done"

    # Missing channel and get_user -> fetch_user fallback.
    second = reminders.create_reminder(
        6, 10, 100, "10m", "Fetch user", timezone_name="UTC", now=now
    )
    fetched = FakeUser()
    bot2 = FakeBot(
        channel=None, user=None, fetch_user=fetched
    )
    claimed2 = _claim_at(second.id, due)
    asyncio.run(reminder_cog.deliver_reminder(bot2, claimed2, now=due))
    assert len(fetched.sent) == 1 and "Fetch user" in fetched.sent[0]
    assert reminders.get_reminder(second.id).status == "done"


def test_delivery_failure_retries_with_backoff_then_fails(reminder_env):
    now = _dt(2026, 1, 1, 12, 0)
    reminder = reminders.create_reminder(
        5, 10, 100, "10m", "Retry me", timezone_name="UTC", now=now
    )
    bot = FakeBot(
        channel=FakeChannel(guild_id=10, error=RuntimeError("down")),
        user=FakeUser(error=RuntimeError("closed")),
    )
    due = _dt(2026, 1, 1, 12, 10)

    claimed = _claim_at(reminder.id, due)
    first = asyncio.run(
        reminder_cog.deliver_reminder(bot, claimed, now=due)
    )
    assert first.status == "pending"
    assert first.delivery_status == "failed"
    assert first.attempts == 1
    assert first.run_at == "2026-01-01 12:10:30"

    claimed = _claim_at(reminder.id, _dt(2026, 1, 1, 12, 10, 30))
    second = asyncio.run(
        reminder_cog.deliver_reminder(
            bot, claimed, now=_dt(2026, 1, 1, 12, 10, 30)
        )
    )
    assert second.status == "pending"
    assert second.attempts == 2
    assert second.run_at == "2026-01-01 12:11:30"

    final_at = _dt(2026, 1, 1, 12, 11, 30)
    claimed = _claim_at(reminder.id, final_at)
    final = asyncio.run(
        reminder_cog.deliver_reminder(bot, claimed, now=final_at)
    )
    assert final.status == "failed"
    assert final.delivery_status == "failed"
    assert final.attempts == 3
    assert reminders.claim_due(now=_dt(2026, 1, 2, 0, 0), publish=False) == []


def test_daily_delivery_rolls_over_and_failure_still_advances(reminder_env):
    now = _dt(2026, 1, 1, 8, 0)
    good = reminders.create_reminder(
        5, 10, 100, "daily 09:30", "Standup", timezone_name="UTC", now=now
    )
    bad = reminders.create_reminder(
        6, 10, 100, "daily 09:30", "Broken", timezone_name="UTC", now=now
    )
    due = _dt(2026, 1, 1, 9, 30, 5)

    claimed_good = _claim_at(good.id, due)
    channel = FakeChannel(guild_id=10)
    done = asyncio.run(
        reminder_cog.deliver_reminder(
            FakeBot(channel=channel), claimed_good, now=due
        )
    )
    assert done.status == "pending"
    assert done.attempts == 0
    assert done.delivery_status == "delivered"
    assert done.run_at == "2026-01-02 09:30:00"
    assert done.last_run == "2026-01-01 09:30:05"

    claimed_bad = _claim_at(bad.id, due)
    failed = asyncio.run(
        reminder_cog.deliver_reminder(
            FakeBot(channel=None, user=None), claimed_bad, now=due
        )
    )
    assert failed.status == "pending"
    assert failed.attempts == 0
    assert failed.delivery_status == "failed"
    assert failed.run_at == "2026-01-02 09:30:00"
    assert failed.last_run is None
    reminders.cancel_reminder(good.id, user_id=5, guild_id=10)
    reminders.cancel_reminder(bad.id, user_id=6, guild_id=10)

    # An overdue daily reminder is delivered once then advances past now.
    overdue = reminders.create_reminder(
        7, 10, 100, "daily 09:30", "Overdue", timezone_name="UTC", now=now
    )
    late = _dt(2026, 1, 5, 12, 0)
    claimed_overdue = _claim_at(overdue.id, late)
    rolled = asyncio.run(
        reminder_cog.deliver_reminder(
            FakeBot(channel=channel), claimed_overdue, now=late
        )
    )
    assert rolled.run_at == "2026-01-06 09:30:00"
    assert reminders.claim_due(now=late, publish=False) == []


def test_process_due_delivers_once_and_records_events(reminder_env):
    now = _dt(2026, 1, 1, 12, 0)
    reminder = reminders.create_reminder(
        5, 10, 100, "10m", "Tick me", timezone_name="UTC", now=now
    )
    fake_redis = reminders.redis_client
    fake_redis.delete(reminders.REMINDER_EVENTS_KEY)
    channel = FakeChannel(guild_id=10)
    bot = FakeBot(channel=channel)
    due = _dt(2026, 1, 1, 12, 10)
    processed = asyncio.run(reminder_cog.process_due(bot, now=due))
    assert processed == 1
    assert len(channel.sent) == 1
    assert reminders.get_reminder(reminder.id).status == "done"
    assert asyncio.run(reminder_cog.process_due(bot, now=due)) == 0
    events = [
        json.loads(raw)
        for raw in fake_redis.lrange(reminders.REMINDER_EVENTS_KEY, 0, -1)
    ]
    event_types = {event["event"] for event in events}
    assert {"attempt", "delivery"} <= event_types
    assert all(event["reminder_id"] == reminder.id for event in events)
    assert all(len(event["message_preview"]) <= 120 for event in events)


# ---------------------------------------------------------------------------
# Redis event hook
# ---------------------------------------------------------------------------


def test_publish_event_is_bounded_trimmed_and_tolerant(reminder_env, monkeypatch):
    fake_redis = reminders.redis_client
    fake_redis.delete(reminders.REMINDER_EVENTS_KEY)
    assert reminders.REMINDER_EVENTS_KEY == "reminder_events"
    monkeypatch.setattr(reminders, "REMINDER_EVENTS_MAX", 5)
    for index in range(12):
        assert reminders.publish_reminder_event(
            {"event": "attempt", "reminder_id": index, "message_preview": "x" * 500}
        )
    entries = fake_redis.lrange(reminders.REMINDER_EVENTS_KEY, 0, -1)
    assert len(entries) == 5
    newest = json.loads(entries[0])
    assert newest["reminder_id"] == 11
    assert len(newest["message_preview"]) <= 120

    class BrokenRedis:
        def lpush(self, *_args, **_kwargs):
            raise RuntimeError("redis down")

    assert reminders.publish_reminder_event({"event": "x"}, redis=BrokenRedis()) is False

    monkeypatch.setattr(reminders, "redis_client", BrokenRedis())
    now = _dt(2026, 1, 1, 12, 0)
    reminder = reminders.create_reminder(
        5, 10, 100, "10m", "Still delivers", timezone_name="UTC", now=now
    )
    claimed = _claim_at(reminder.id, _dt(2026, 1, 1, 12, 10))
    updated = asyncio.run(
        reminder_cog.deliver_reminder(
            FakeBot(channel=FakeChannel(guild_id=10)),
            claimed,
            now=_dt(2026, 1, 1, 12, 10),
        )
    )
    assert updated.status == "done"


# ---------------------------------------------------------------------------
# Model tools and intents
# ---------------------------------------------------------------------------


def test_tool_context_create_list_cancel(reminder_env):
    context = ToolContext(
        user_id=5, guild_id=10, channel_id=100, timezone="UTC", source="discord"
    )
    with use_tool_context(context):
        created = reminder_tools.create_reminder("10m", "Take meds")
        assert "Reminder #" in created
        assert "Take meds" in created
        stored = reminders.list_reminders(5)
        assert len(stored) == 1
        reminder_id = stored[0].id
        listed = reminder_tools.list_reminders()
        assert f"#{reminder_id}" in listed
        assert "Take meds" in listed
        assert "once" in listed
        cancelled = reminder_tools.cancel_reminder(reminder_id)
        assert f"#{reminder_id}" in cancelled
        assert "cancelled" in cancelled.lower()
    assert reminders.get_reminder(reminder_id).status == "cancelled"
    with use_tool_context(context):
        assert reminder_tools.list_reminders() == "You have no active reminders."
        too_long = reminder_tools.create_reminder("10m", "x" * 501)
        assert "too long" in too_long
        assert reminder_tools.cancel_reminder(999) == "No reminder with ID 999 in this server."


@pytest.mark.parametrize(
    "context",
    [
        ToolContext(),
        ToolContext(user_id=5),
        ToolContext(user_id=5, guild_id=10),
        ToolContext(source="godot"),
    ],
)
def test_tool_refuses_missing_discord_identity(reminder_env, context):
    with use_tool_context(context):
        created = reminder_tools.create_reminder("10m", "Unowned")
        listed = reminder_tools.list_reminders()
        cancelled = reminder_tools.cancel_reminder(1)
    for output in (created, listed, cancelled):
        assert "Discord" in output
    assert reminders.list_reminders(include_inactive=True) == []


def test_reminder_intents_route_to_tools():
    for message in (
        "remind me in 10m to take meds",
        "set a reminder for 09:30",
        "what are my reminders",
        "cancel reminder 3",
        "reminders",
    ):
        assert intents.uses_tools(message), message
    for message in ("thank you for your help", "what's a good recipe for chili"):
        assert not intents.uses_tools(message), message


# ---------------------------------------------------------------------------
# Discord commands and cog lifecycle
# ---------------------------------------------------------------------------


def _ctx(
    user_id=5,
    guild_id=10,
    channel_id=100,
    *,
    prefix="!",
    manage_messages=False,
    manage_guild=False,
):
    author = SimpleNamespace(
        id=user_id,
        display_name="Tester",
        guild_permissions=SimpleNamespace(
            manage_messages=manage_messages,
            manage_guild=manage_guild,
        ),
    )
    guild = SimpleNamespace(id=guild_id)
    channel = SimpleNamespace(id=channel_id)
    sent = []

    async def send(message):
        sent.append(message)

    ctx = SimpleNamespace(
        prefix=prefix,
        author=author,
        guild=guild,
        channel=channel,
        send=AsyncMock(side_effect=send),
        sent=sent,
    )
    return ctx


def test_remind_list_and_cancel_commands(reminder_env):
    bot = SimpleNamespace(wait_until_ready=AsyncMock())
    cog = reminder_cog.ReminderCog(bot)
    assert "remindlist" in cog.reminders.aliases
    assert "remindcancel" in cog.unremind.aliases

    ctx = _ctx(prefix="!")
    asyncio.run(cog.remind.callback(cog, ctx, args="10m Take meds"))
    assert "Reminder #1" in ctx.sent[-1]
    assert "Take meds" in ctx.sent[-1]
    assert "set for" in ctx.sent[-1]

    asyncio.run(cog.remind.callback(cog, ctx, args="daily 09:30 Standup"))
    assert "Daily reminder #2" in ctx.sent[-1]
    asyncio.run(cog.remind.callback(cog, ctx, args="09:30 daily Standup"))
    assert "Daily reminder #3" in ctx.sent[-1]

    ctx.sent.clear()
    asyncio.run(cog.reminders.callback(cog, ctx))
    listing = "\n".join(ctx.sent)
    assert "#1" in listing and "Take meds" in listing
    assert "daily 09:30" in listing

    other = _ctx(user_id=6)
    asyncio.run(cog.reminders.callback(cog, other))
    assert other.sent[-1] == "No active reminders."
    mod = _ctx(user_id=9, manage_messages=True)
    asyncio.run(cog.reminders.callback(cog, mod))
    assert "#1" in "\n".join(mod.sent) and "<@5>" in "\n".join(mod.sent)

    asyncio.run(cog.unremind.callback(cog, other, "1"))
    assert "only cancel your own" in other.sent[-1]
    asyncio.run(cog.unremind.callback(cog, mod, "1"))
    assert "cancelled" in mod.sent[-1]
    assert reminders.get_reminder(1).status == "cancelled"


def test_remind_command_validation_and_guild_scope(reminder_env):
    bot = SimpleNamespace(wait_until_ready=AsyncMock())
    cog = reminder_cog.ReminderCog(bot)
    ctx = _ctx(prefix="!")
    asyncio.run(cog.remind.callback(cog, ctx, args=""))
    assert "Usage" in ctx.sent[-1]
    asyncio.run(cog.remind.callback(cog, ctx, args="soon take meds"))
    assert "Could not understand" in ctx.sent[-1]
    asyncio.run(cog.remind.callback(cog, ctx, args="10m"))
    assert "Add a message" in ctx.sent[-1]

    asyncio.run(cog.remind.callback(cog, ctx, args="10m Guild one"))
    other_guild = _ctx(user_id=5, guild_id=20)
    asyncio.run(cog.unremind.callback(cog, other_guild, "1"))
    assert "No reminder with ID 1" in other_guild.sent[-1]
    asyncio.run(cog.unremind.callback(cog, other_guild, "not-an-id"))
    assert "Usage" in other_guild.sent[-1]
    assert reminders.get_reminder(1).status == "pending"


def test_cog_startup_recovers_interrupted_reminders(reminder_env):
    now = _dt(2026, 1, 1, 12, 0)
    reminder = reminders.create_reminder(
        5, 10, 100, "10m", "Interrupted", timezone_name="UTC", now=now
    )
    reminders.claim_due(now=_dt(2026, 1, 1, 12, 10), publish=False)
    bot = SimpleNamespace(
        wait_until_ready=AsyncMock(),
        get_channel=Mock(return_value=None),
        get_user=Mock(return_value=None),
    )
    cog = reminder_cog.ReminderCog(bot)
    asyncio.run(cog._before_check_reminders_tick())
    recovered = reminders.get_reminder(reminder.id)
    assert recovered.status == "pending"
    assert recovered.delivery_status == "interrupted"
    asyncio.run(cog.cog_unload())
