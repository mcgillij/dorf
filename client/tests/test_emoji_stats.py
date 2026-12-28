import asyncio
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot import config, emoji, metrics
from bot.migrations import EMOJI_MIGRATIONS, migrate_database, migration_status


@pytest.fixture
def emoji_cog(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "GUILD_ID", "1")
    monkeypatch.setattr(emoji, "EMOJI_DB", tmp_path / "emojis.db")
    monkeypatch.setattr(metrics, "EMOJI_DB", emoji.EMOJI_DB)
    monkeypatch.setattr(metrics, "METRICS_DB", tmp_path / "metrics.db")
    monkeypatch.setattr(metrics.tasks.Loop, "start", Mock())
    return emoji.EmojiUsageCog(None)


def make_ctx(author_id=1, display_name="Alex", guild=None):
    return SimpleNamespace(
        author=SimpleNamespace(id=author_id, display_name=display_name),
        guild=guild,
        send=AsyncMock(),
    )


def sent_text(ctx):
    return ctx.send.await_args.args[0]


def insert_usage(path, rows):
    with closing(emoji.open_db(path)) as db, db:
        db.executemany(
            "INSERT INTO emoji_usage(user_id, emoji, usage_count) VALUES (?, ?, ?)",
            rows,
        )


def insert_daily_user(path, rows):
    with closing(emoji.open_db(path)) as db, db:
        db.executemany(
            "INSERT INTO emoji_daily_user(user_id, emoji, day, usage_count) "
            "VALUES (?, ?, ?, ?)",
            rows,
        )


def set_day(monkeypatch, day):
    clock = Mock()
    monkeypatch.setattr(emoji, "datetime", clock)
    clock.now.return_value = datetime(
        day.year, day.month, day.day, 12, tzinfo=timezone.utc
    )
    return clock


def test_migration_v3_creates_per_user_daily_table_without_backfill(tmp_path):
    path = tmp_path / "emojis.db"
    migrate_database(path, EMOJI_MIGRATIONS[:2], "emojis.db")
    with closing(emoji.open_db(path)) as db, db:
        db.execute(
            "INSERT INTO emoji_usage(user_id, emoji, usage_count) VALUES (1, '👍', 7)"
        )
        db.execute(
            "INSERT INTO emoji_daily(emoji, day, usage_count) "
            "VALUES ('👍', '2025-12-01', 7)"
        )

    result = migrate_database(path, EMOJI_MIGRATIONS, "emojis.db")
    assert [migration.version for migration in result.applied] == [3]

    with closing(emoji.open_db(path)) as db:
        info = list(db.execute("PRAGMA table_info(emoji_daily_user)"))
        assert [row[1] for row in info] == [
            "user_id",
            "emoji",
            "day",
            "usage_count",
        ]
        pk = [
            row[1]
            for row in sorted(
                (row for row in info if row[5]), key=lambda row: row[5]
            )
        ]
        assert pk == ["user_id", "emoji", "day"]
        indexes = {
            row[1]
            for row in db.execute("PRAGMA index_list(emoji_daily_user)").fetchall()
        }
        assert {"emoji_daily_user_user_day", "emoji_daily_user_day_emoji"} <= indexes
        # Existing legacy rows are untouched and no fake daily breakdown is made.
        assert db.execute("SELECT COUNT(*) FROM emoji_daily_user").fetchone() == (0,)
        assert db.execute("SELECT usage_count FROM emoji_usage").fetchone() == (7,)
        assert db.execute("SELECT usage_count FROM emoji_daily").fetchone() == (7,)
        ledger = db.execute(
            "SELECT version, name FROM schema_migrations ORDER BY version"
        ).fetchall()
        assert ledger == [
            (1, "create_emoji_usage"),
            (2, "create_emoji_daily"),
            (3, "create_emoji_daily_user"),
        ]

    status = migration_status(path, EMOJI_MIGRATIONS, db_name="emojis.db")
    assert status.up_to_date
    assert status.latest_backup  # populated DB got a pre-migration backup


def test_record_usage_updates_all_tables_once_per_sequence(emoji_cog, monkeypatch):
    set_day(monkeypatch, datetime(2026, 1, 2, tzinfo=timezone.utc).date())
    tokens = ["🇨🇦", "👨‍👨‍👦", "👍🏿", "<:tea:22>", "<a:coffee:23>", "👍"]
    emoji.record_usage(2, tokens + ["👍"])
    emoji.record_usage(2, ["👍"])
    emoji.record_usage(3, ["👍"])

    with closing(emoji.open_db(emoji.EMOJI_DB)) as db:
        user_two = dict(
            db.execute(
                "SELECT emoji, usage_count FROM emoji_usage WHERE user_id = 2"
            ).fetchall()
        )
        assert user_two == {**dict.fromkeys(tokens, 1), "👍": 3}
        server_daily = dict(
            db.execute(
                "SELECT emoji, usage_count FROM emoji_daily "
                "WHERE day = '2026-01-02'"
            ).fetchall()
        )
        assert server_daily == {**dict.fromkeys(tokens, 1), "👍": 4}
        user_daily = dict(
            db.execute(
                "SELECT emoji, usage_count FROM emoji_daily_user "
                "WHERE user_id = 2 AND day = '2026-01-02'"
            ).fetchall()
        )
        assert user_daily == {**dict.fromkeys(tokens, 1), "👍": 3}


def test_record_usage_is_atomic_across_tables(emoji_cog):
    with closing(emoji.open_db(emoji.EMOJI_DB)) as db, db:
        db.execute(
            """
            CREATE TRIGGER fail_daily_user BEFORE INSERT ON emoji_daily_user
            WHEN NEW.emoji = '💥'
            BEGIN SELECT RAISE(ABORT, 'boom'); END
            """
        )
    with pytest.raises(sqlite3.IntegrityError):
        emoji.record_usage(1, ["👍", "💥"])
    with closing(emoji.open_db(emoji.EMOJI_DB)) as db:
        assert db.execute("SELECT COUNT(*) FROM emoji_usage").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM emoji_daily").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM emoji_daily_user").fetchone() == (0,)


def test_emojitop_ranks_shares_paginates_and_clamps_bounds(emoji_cog):
    extra = [chr(0x1F600 + offset) for offset in range(9)]
    rows = [
        (1, "👍", 60),
        (2, "👍", 40),
        (1, "🐕", 30),
        (2, "🐕", 20),
        (1, "🔥", 10),
        *[(3, item, 1) for item in extra],
    ]
    insert_usage(emoji.EMOJI_DB, rows)
    # 100 + 50 + 10 + 9 = 169 total uses across all users.
    ctx = make_ctx()
    asyncio.run(emoji_cog.emojitop.callback(emoji_cog, ctx))
    page_one = sent_text(ctx)
    assert "Page 1/2" in page_one
    assert "169 total uses across all users" in page_one
    assert "1. 👍 — 100 times (59.2% of server total)" in page_one
    assert "2. 🐕 — 50 times (29.6% of server total)" in page_one
    assert "#11" not in page_one
    assert len(page_one) <= 2000

    ctx = make_ctx()
    asyncio.run(emoji_cog.emojitop.callback(emoji_cog, ctx, 2))
    page_two = sent_text(ctx)
    assert "Page 2/2" in page_two
    assert "11. " in page_two
    assert "(0.6% of server total)" in page_two  # 1 / 169

    for requested, expected in ((0, "Page 1/2"), (-5, "Page 1/2"), (999, "Page 2/2")):
        ctx = make_ctx()
        asyncio.run(emoji_cog.emojitop.callback(emoji_cog, ctx, requested))
        assert expected in sent_text(ctx)


def test_emojitop_empty_and_tie_ordering(emoji_cog):
    ctx = make_ctx()
    asyncio.run(emoji_cog.emojitop.callback(emoji_cog, ctx))
    assert "No emoji data yet" in sent_text(ctx)

    insert_usage(emoji.EMOJI_DB, [(1, "🐕", 2), (2, "👍", 2)])
    ctx = make_ctx()
    asyncio.run(emoji_cog.emojitop.callback(emoji_cog, ctx))
    text = sent_text(ctx)
    # Ties break by emoji code point ascending (🐕 U+1F415 < 👍 U+1F44D).
    assert text.index("🐕") < text.index("👍")


def test_emojidaily_filters_user_and_period_with_exact_denominator(
    emoji_cog, monkeypatch
):
    from datetime import date

    def record(day, user_id, values):
        set_day(monkeypatch, day)
        emoji.record_usage(user_id, values)

    record(date(2026, 1, 7), 1, ["👍"] * 5)  # outside the last 3 days
    record(date(2026, 1, 8), 1, ["👍", "👍", "🐕"])
    record(date(2026, 1, 9), 1, ["👍"])
    record(date(2026, 1, 10), 1, ["👍"])
    record(date(2026, 1, 9), 2, ["👍"] * 10)  # other user

    set_day(monkeypatch, date(2026, 1, 10))
    author = SimpleNamespace(id=1, display_name="Alex")
    ctx = SimpleNamespace(author=author, guild=None, send=AsyncMock())
    asyncio.run(emoji_cog.emojidaily.callback(emoji_cog, ctx, None, 3, 1))
    text = sent_text(ctx)
    assert "Daily emojis for Alex" in text
    assert "2026-01-08 to 2026-01-10" in text
    assert "last 3 days" in text
    assert "5 total uses in period" in text
    assert "2026-01-10 👍 — 1 times (20.0% of period)" in text
    assert "2026-01-08 👍 — 2 times (40.0% of period)" in text
    assert "2026-01-08 🐕 — 1 times (20.0% of period)" in text
    assert "2026-01-07" not in text
    assert "10 times" not in text

    # A shorter window recalculates the denominator against only that period.
    ctx = SimpleNamespace(author=author, guild=None, send=AsyncMock())
    asyncio.run(emoji_cog.emojidaily.callback(emoji_cog, ctx, None, 2, 1))
    text = sent_text(ctx)
    assert "2 total uses in period" in text
    assert "2026-01-10 👍 — 1 times (50.0% of period)" in text

    for invalid in (0, 400):
        ctx = SimpleNamespace(author=author, guild=None, send=AsyncMock())
        asyncio.run(emoji_cog.emojidaily.callback(emoji_cog, ctx, None, invalid, 1))
        assert "Days must be between 1 and 365" in sent_text(ctx)


def test_emojidaily_paginates_with_full_period_denominator(emoji_cog, monkeypatch):
    from datetime import date

    set_day(monkeypatch, date(2026, 1, 2))
    rows = [
        (
            1,
            chr(0x1F600 + offset),
            (date(2026, 1, 1) if offset < 9 else date(2026, 1, 2)).isoformat(),
            12 - offset,
        )
        for offset in range(12)
    ]
    insert_daily_user(emoji.EMOJI_DB, rows)
    user = SimpleNamespace(id=1, display_name="Alex")

    ctx = make_ctx()
    asyncio.run(emoji_cog.emojidaily.callback(emoji_cog, ctx, user, 365, 2))
    page_two = sent_text(ctx)
    assert "Page 2/2" in page_two
    assert "78 total uses in period" in page_two
    # Page two's 5 and 4 uses still divide by the full 78-use period total.
    assert "(6.4% of period)" in page_two  # 5 / 78
    assert "(5.1% of period)" in page_two  # 4 / 78

    for requested, expected in ((0, "Page 1/2"), (999, "Page 2/2")):
        ctx = make_ctx()
        asyncio.run(
            emoji_cog.emojidaily.callback(emoji_cog, ctx, user, 365, requested)
        )
        assert expected in sent_text(ctx)


def test_emojirange_aggregates_bounds_and_uses_exact_range_denominator(emoji_cog):
    extra = [chr(0x1F600 + offset) for offset in range(9)]
    rows = [
        (1, "👍", "2026-01-01", 60),
        (1, "🐕", "2026-01-01", 30),
        (1, "👍", "2026-01-02", 40),
        (1, "🐕", "2026-01-02", 20),
        (1, "🔥", "2026-01-03", 10),
        (1, "🔥", "2026-01-04", 100),  # outside range
        (2, "👍", "2026-01-02", 100),  # other user
        *[(1, item, "2026-01-01", 1) for item in extra],
    ]
    insert_daily_user(emoji.EMOJI_DB, rows)
    user = SimpleNamespace(id=1, display_name="Alex")

    ctx = make_ctx()
    asyncio.run(
        emoji_cog.emojirange.callback(
            emoji_cog, ctx, user, "2026-01-01", "2026-01-03", 1
        )
    )
    page_one = sent_text(ctx)
    assert "Emojis for Alex" in page_one
    assert "(2026-01-01 to 2026-01-03)" in page_one
    assert "Page 1/2" in page_one
    assert "169 total uses in range" in page_one
    assert "👍 — 100 times (59.2% of range)" in page_one
    assert "🐕 — 50 times (29.6% of range)" in page_one

    ctx = make_ctx()
    asyncio.run(
        emoji_cog.emojirange.callback(
            emoji_cog, ctx, user, "2026-01-01", "2026-01-03", 2
        )
    )
    page_two = sent_text(ctx)
    assert "Page 2/2" in page_two
    assert "(0.6% of range)" in page_two  # 1 / 169, not the page subtotal

    # Empty valid range for a user who has daily history elsewhere.
    ctx = make_ctx()
    asyncio.run(
        emoji_cog.emojirange.callback(
            emoji_cog, ctx, user, "2025-01-01", "2025-12-31", 1
        )
    )
    text = sent_text(ctx)
    assert "No emoji usage for Alex between 2025-01-01 and 2025-12-31" in text


def test_emojirange_validates_dates_and_range_bounds(emoji_cog):
    user = SimpleNamespace(id=1, display_name="Alex")
    insert_daily_user(emoji.EMOJI_DB, [(1, "👍", "2026-01-01", 1)])

    cases = [
        ((user, None, None), "Usage: `emojirange"),
        ((user, "2026-1-1", "2026-01-02"), "valid ISO dates"),
        ((user, "2026-02-30", "2026-03-01"), "valid ISO dates"),
        ((user, "2026-01-03", "2026-01-01"), "Start date must be on or before"),
        ((user, "2025-01-01", "2026-01-01"), "365 days or fewer"),
    ]
    for args, expected in cases:
        ctx = make_ctx()
        asyncio.run(emoji_cog.emojirange.callback(emoji_cog, ctx, *args))
        assert expected in sent_text(ctx)

    # Exactly 365 inclusive days is allowed.
    ctx = make_ctx()
    asyncio.run(
        emoji_cog.emojirange.callback(
            emoji_cog, ctx, user, "2025-01-01", "2025-12-31", 1
        )
    )
    assert "365 days or fewer" not in sent_text(ctx)


def test_legacy_lifetime_only_data_has_graceful_daily_fallback(
    emoji_cog, monkeypatch
):
    insert_usage(emoji.EMOJI_DB, [(1, "👍", 77)])
    user = SimpleNamespace(id=1, display_name="Alex")

    ctx = make_ctx()
    asyncio.run(emoji_cog.emojistats.callback(emoji_cog, ctx, user, 1))
    stats = sent_text(ctx)
    assert "77 total uses" in stats
    assert "👍 — 77 times (100.0% of your usage)" in stats

    for command, extra_args in (
        (emoji_cog.emojidaily, (user, 7, 1)),
        (emoji_cog.emojirange, (user, "2026-01-01", "2026-01-05", 1)),
    ):
        ctx = make_ctx()
        asyncio.run(command.callback(emoji_cog, ctx, *extra_args))
        text = sent_text(ctx)
        assert "No per-user daily emoji history for Alex yet" in text
        assert "lifetime total is 77 uses" in text

    # New events populate only per-user daily data; no fake legacy backfill.
    set_day(monkeypatch, datetime(2026, 1, 5, tzinfo=timezone.utc).date())
    emoji.record_usage(1, ["🐕"])
    with closing(emoji.open_db(emoji.EMOJI_DB)) as db:
        rows = db.execute(
            "SELECT emoji, day, usage_count FROM emoji_daily_user"
        ).fetchall()
    assert rows == [("🐕", "2026-01-05", 1)]

    ctx = make_ctx()
    asyncio.run(
        emoji_cog.emojirange.callback(
            emoji_cog, ctx, user, "2026-01-05", "2026-01-05", 1
        )
    )
    text = sent_text(ctx)
    assert "1 total uses in range" in text
    assert "🐕 — 1 times (100.0% of range)" in text


def test_mention_safe_and_bounded_output(emoji_cog):
    long_name = "@everyone <@123> " + "x" * 200
    insert_usage(emoji.EMOJI_DB, [(1, "👍", 2), (1, "@everyone", 1)])
    user = SimpleNamespace(id=1, display_name=long_name)
    guild = Mock()
    guild.get_member.return_value = user

    ctx = make_ctx(1, long_name)
    asyncio.run(emoji_cog.emojistats.callback(emoji_cog, ctx, user, 1))
    text = sent_text(ctx)
    assert "@everyone" not in text
    assert "<@123>" not in text
    assert "…" in text  # long display name is bounded
    assert len(text) <= 2000

    ctx = make_ctx(1, long_name)
    asyncio.run(emoji_cog.emojitop.callback(emoji_cog, ctx, 1))
    text = sent_text(ctx)
    assert "@everyone" not in text
    assert "@\u200beveryone" in text

    leaderboard_ctx = SimpleNamespace(guild=guild, send=AsyncMock())
    asyncio.run(emoji_cog.emoji_leaderboard.callback(emoji_cog, leaderboard_ctx, 25))
    embed = leaderboard_ctx.send.await_args.kwargs["embed"]
    assert "@everyone" not in embed.description
    assert "<@123>" not in embed.description
    assert "…" in embed.description
    assert len(embed.description) <= 4096


def test_emoji_trends_metrics_still_reads_server_daily(emoji_cog, monkeypatch):
    for day, count in ((1, 2), (2, 3)):
        set_day(monkeypatch, datetime(2026, 1, day, tzinfo=timezone.utc).date())
        emoji.record_usage(1, ["👍"] * count)
    cog = metrics.Metrics(None)
    cog.create_plot_and_send = AsyncMock()
    ctx = make_ctx()
    asyncio.run(cog.emoji_trends.callback(cog, ctx, "👍"))
    assert cog.create_plot_and_send.await_args.args[1]["count"].to_dict() == {
        "2026-01-01": 2,
        "2026-01-02": 3,
    }
