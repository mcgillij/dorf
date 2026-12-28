import asyncio
import logging
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot import config, db, emoji, faction, leveling, macro, metrics, quotes, server_config
from bot.migrations import (
    EMOJI_MIGRATIONS,
    MACROS_MIGRATIONS,
    METRICS_MIGRATIONS,
    QUOTES_MIGRATIONS,
    migrate_database,
    migration_status,
)


# ---------------------------------------------------------------------------
# Schema / registration / cache
# ---------------------------------------------------------------------------


def test_migrations_register_startup_spec_and_preserve_legacy_tables(tmp_path):
    path = tmp_path / "server_config.db"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE legacy_notes (id INTEGER PRIMARY KEY, body TEXT)")
        conn.execute("INSERT INTO legacy_notes(id, body) VALUES (1, 'keep me')")

    server_config.init_server_config_db(str(path))
    status = migration_status(
        path, server_config.SERVER_CONFIG_MIGRATIONS, db_name="server_config.db"
    )
    assert status.up_to_date
    assert [record.version for record in status.applied] == [1, 2, 3, 4, 5]
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT body FROM legacy_notes WHERE id = 1").fetchone() == (
            "keep me",
        )
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert {
            "ignore_rules",
            "user_optouts",
            "retention_settings",
            "guild_settings",
            "guild_config",
            "config_state",
        } <= tables

    specs = {spec.name: spec for spec in db.startup_database_specs()}
    assert "server_config.db" in specs
    assert specs["server_config.db"].migrations == server_config.SERVER_CONFIG_MIGRATIONS
    assert any(str(p).endswith("server_config.db") for p in db.SQLITE_FILES)


def test_ignore_rules_channel_category_features_and_guild_scope():
    channel = SimpleNamespace(id=10, category_id=5)
    other_channel = SimpleNamespace(id=11, category_id=6)

    assert server_config.set_ignore_rule(1, "channel", 10, "xp", created_by=99)
    assert not server_config.set_ignore_rule(1, "channel", 10, "xp")
    assert server_config.is_feature_ignored(1, channel, "xp")
    assert not server_config.is_feature_ignored(1, channel, "emoji")
    assert server_config.is_feature_ignored(1, 10, "xp")
    assert not server_config.is_feature_ignored(2, channel, "xp")
    assert not server_config.is_feature_ignored(1, other_channel, "xp")

    assert server_config.set_ignore_rule(1, "category", 5, "all", created_by=99)
    for feature in ("xp", "emoji", "faction", "metrics"):
        assert server_config.is_feature_ignored(1, channel, feature)
    assert server_config.is_feature_ignored(1, channel, "xp", category_id=5)
    assert not server_config.is_feature_ignored(1, other_channel, "xp")

    rules = server_config.list_ignore_rules(1)
    assert [(r["scope_type"], r["scope_id"], r["feature"]) for r in rules] == [
        ("category", 5, "all"),
        ("channel", 10, "xp"),
    ]
    assert server_config.list_ignore_rules(2) == []
    assert len(server_config.list_ignore_rules()) == 2

    assert server_config.remove_ignore_rule(1, "channel", 10, "xp")
    assert not server_config.remove_ignore_rule(1, "channel", 10, "xp")
    # The category-wide rule still applies after the channel rule is removed.
    assert server_config.is_feature_ignored(1, channel, "xp")
    assert server_config.remove_ignore_rule(1, "category", 5, "all")
    assert not server_config.is_feature_ignored(1, channel, "xp")
    assert not server_config.is_feature_ignored(1, channel, "xp", category_id=5)

    assert server_config.set_ignore_rule(1, "channel", 10, "xp")
    assert server_config.clear_ignore_rules(1) == 1
    assert server_config.list_ignore_rules(1) == []


def test_ignore_rule_validation():
    with pytest.raises(ValueError, match="Feature"):
        server_config.set_ignore_rule(1, "channel", 10, "bogus")
    with pytest.raises(ValueError, match="Scope"):
        server_config.set_ignore_rule(1, "thread", 10, "xp")
    with pytest.raises(ValueError, match="positive"):
        server_config.set_ignore_rule(1, "channel", 0, "xp")
    with pytest.raises(ValueError, match="positive"):
        server_config.set_ignore_rule(1, "channel", 10, "xp", created_by=-1)
    assert server_config.list_ignore_rules(1) == []


def test_cache_invalidation_and_ttl_reload(tmp_path, monkeypatch):
    path = tmp_path / "server_config.db"
    clock = {"t": 100.0}
    monkeypatch.setattr(server_config.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(server_config, "CACHE_TTL_SECONDS", 5.0)
    channel = SimpleNamespace(id=10)

    server_config.set_ignore_rule(1, "channel", 10, "xp", db_path=path)
    assert server_config.is_feature_ignored(1, channel, "xp", db_path=path)

    # A direct external edit is invisible until the TTL expires.
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("DELETE FROM ignore_rules")
    clock["t"] += 1
    assert server_config.is_feature_ignored(1, channel, "xp", db_path=path)
    clock["t"] += 10
    assert not server_config.is_feature_ignored(1, channel, "xp", db_path=path)

    # API mutations invalidate immediately rather than waiting for the TTL.
    server_config.set_ignore_rule(1, "channel", 10, "xp", db_path=path)
    assert server_config.is_feature_ignored(1, channel, "xp", db_path=path)
    server_config.remove_ignore_rule(1, "channel", 10, "xp", db_path=path)
    assert not server_config.is_feature_ignored(1, channel, "xp", db_path=path)


def test_user_optouts_tracking_visibility_and_clearing():
    assert server_config.set_user_optout(7, 1, "xp")
    assert not server_config.set_user_optout(7, 1, "xp")
    assert server_config.is_user_opted_out(7, 1, "xp")
    assert server_config.is_user_opted_out(7, 1)
    assert not server_config.is_user_opted_out(7, 1, "emoji")
    assert not server_config.is_user_opted_out(7, 2, "xp")
    assert not server_config.is_user_opted_out(8, 1, "xp")

    server_config.set_user_optout(7, 1, "visibility")
    assert server_config.is_user_hidden(7, 1)
    assert server_config.hidden_user_ids(1) == frozenset({7})
    assert server_config.is_user_opted_out(7, 1, "visibility")
    assert not server_config.is_user_opted_out(7, 1, "all")
    assert server_config.user_optout_features(7, 1) == frozenset(
        {"xp", "visibility"}
    )

    # "all" covers every tracking feature and hides visibility.
    server_config.set_user_optout(8, 1, "all")
    for feature in ("xp", "emoji", "faction", "metrics", "visibility", "all"):
        assert server_config.is_user_opted_out(8, 1, feature)
    assert server_config.hidden_user_ids(1) == frozenset({7, 8})

    listed = server_config.list_user_optouts(user_id=7, guild_id=1)
    assert [item["feature"] for item in listed] == ["visibility", "xp"]
    assert server_config.list_user_optouts(user_id=8, guild_id=1)[0]["feature"] == "all"

    assert server_config.remove_user_optout(7, 1, "visibility")
    assert not server_config.remove_user_optout(7, 1, "visibility")
    assert server_config.hidden_user_ids(1) == frozenset({8})

    assert server_config.clear_user_optouts(7, 1) == 1
    assert server_config.list_user_optouts(user_id=7, guild_id=1) == []
    assert server_config.is_user_opted_out(8, 1, "xp")


def test_user_optout_validation():
    with pytest.raises(ValueError, match="Feature"):
        server_config.set_user_optout(7, 1, "bogus")
    with pytest.raises(ValueError, match="positive"):
        server_config.set_user_optout(0, 1, "xp")
    assert server_config.list_user_optouts() == []


# ---------------------------------------------------------------------------
# Listener suppression
# ---------------------------------------------------------------------------


@pytest.fixture
def activity_env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "GUILD_ID", "1")
    monkeypatch.setattr(leveling, "XP_DB", tmp_path / "xp.db")
    monkeypatch.setattr(emoji, "EMOJI_DB", tmp_path / "emoji.db")
    monkeypatch.setattr(metrics, "EMOJI_DB", emoji.EMOJI_DB)
    monkeypatch.setattr(metrics, "METRICS_DB", tmp_path / "metrics.db")
    monkeypatch.setattr(faction, "FACTION_DB", tmp_path / "faction.db")
    monkeypatch.setattr(faction, "redis_client", Mock())
    monkeypatch.setattr(faction.tasks.Loop, "start", Mock())
    monkeypatch.setattr(metrics.tasks.Loop, "start", Mock())

    levels = leveling.Leveling(None)
    emojis = emoji.EmojiUsageCog(None)
    war = faction.FactionCog(None)
    war._advance_war(start=True)
    activity = metrics.Metrics(None)
    return {
        "levels": levels,
        "emojis": emojis,
        "war": war,
        "metrics": activity,
        "xp": leveling.XP_DB,
        "emoji_db": emoji.EMOJI_DB,
        "faction": faction.FACTION_DB,
        "metrics_db": metrics.METRICS_DB,
    }


def _message(user_id, channel_id, category_id=None, content="👍", command=None):
    return SimpleNamespace(
        author=SimpleNamespace(id=user_id, bot=False),
        guild=SimpleNamespace(id=1),
        id=channel_id * 1000,
        channel=SimpleNamespace(id=channel_id, category_id=category_id),
        content=content,
        created_at=datetime.now(timezone.utc),
        command=SimpleNamespace(name=command or "derf"),
        prefix="!",
    )


async def _dispatch(env, message, *, reaction_user=None, command=False):
    for cog in (env["levels"], env["emojis"], env["war"]):
        await cog.on_message(message)
    if reaction_user is not None:
        reaction = SimpleNamespace(message=message, emoji="👍")
        for cog in (env["levels"], env["emojis"], env["war"], env["metrics"]):
            await cog.on_reaction_add(reaction, SimpleNamespace(id=reaction_user, bot=False))
    if command:
        await env["metrics"].on_command(message)
    await env["metrics"].on_message(message)


def _count(path, query, params=()):
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(query, params).fetchone()[0]


def test_listeners_respect_ignore_rules_optouts_and_metrics_commands(activity_env, caplog):
    env = activity_env
    caplog.set_level(logging.DEBUG)
    secret = "SECRET_MESSAGE_CONTENT_72"

    # Ignore xp in one channel: other features still record there.
    server_config.set_ignore_rule(1, "channel", 101, "xp", created_by=1)
    msg = _message(11, 101, content=f"👍 {secret}")
    asyncio.run(_dispatch(env, msg, reaction_user=12))
    assert _count(env["xp"], "SELECT COUNT(*) FROM user_xp WHERE user_id IN (11, 12)") == 0
    assert _count(env["emoji_db"], "SELECT COUNT(*) FROM emoji_usage WHERE user_id IN (11, 12)") == 2
    assert _count(env["metrics_db"], "SELECT COUNT(*) FROM bot_usage WHERE channel_id = 101") == 2
    assert _count(env["faction"], "SELECT SUM(usage_count) FROM faction_scores") == 2

    # Ignore a whole category for every feature.
    server_config.set_ignore_rule(1, "category", 5, "all", created_by=1)
    before_faction = _count(env["faction"], "SELECT SUM(usage_count) FROM faction_scores")
    msg = _message(13, 102, category_id=5, content="👍")
    asyncio.run(_dispatch(env, msg, reaction_user=14, command=True))
    for path, query in (
        (env["xp"], "SELECT COUNT(*) FROM user_xp WHERE user_id IN (13, 14)"),
        (env["emoji_db"], "SELECT COUNT(*) FROM emoji_usage WHERE user_id IN (13, 14)"),
        (env["metrics_db"], "SELECT COUNT(*) FROM bot_usage WHERE channel_id = 102"),
    ):
        assert _count(path, query) == 0
    assert (
        _count(env["faction"], "SELECT SUM(usage_count) FROM faction_scores")
        == before_faction
    )
    assert _count(env["faction"], "SELECT COUNT(*) FROM user_factions WHERE user_id IN (13, 14)") == 0

    # Feature opt-out suppresses only that feature.
    server_config.set_user_optout(15, 1, "emoji")
    asyncio.run(_dispatch(env, _message(15, 103)))
    assert _count(env["xp"], "SELECT COUNT(*) FROM user_xp WHERE user_id = 15") == 1
    assert _count(env["emoji_db"], "SELECT COUNT(*) FROM emoji_usage WHERE user_id = 15") == 0
    assert _count(env["metrics_db"], "SELECT COUNT(*) FROM bot_usage WHERE user_id = 15") == 1

    # "all" suppresses tracking everywhere, including reactions and commands.
    server_config.set_user_optout(16, 1, "all")
    before_faction = _count(env["faction"], "SELECT SUM(usage_count) FROM faction_scores")
    msg = _message(16, 104)
    asyncio.run(_dispatch(env, msg, reaction_user=16, command=True))
    for path, query in (
        (env["xp"], "SELECT COUNT(*) FROM user_xp WHERE user_id = 16"),
        (env["emoji_db"], "SELECT COUNT(*) FROM emoji_usage WHERE user_id = 16"),
        (env["metrics_db"], "SELECT COUNT(*) FROM bot_usage WHERE user_id = 16"),
        (env["faction"], "SELECT COUNT(*) FROM user_factions WHERE user_id = 16"),
    ):
        assert _count(path, query) == 0
    assert (
        _count(env["faction"], "SELECT SUM(usage_count) FROM faction_scores")
        == before_faction
    )

    # Visibility alone hides nothing from tracking.
    server_config.set_user_optout(17, 1, "visibility")
    asyncio.run(_dispatch(env, _message(17, 105)))
    assert _count(env["xp"], "SELECT COUNT(*) FROM user_xp WHERE user_id = 17") == 1
    assert _count(env["emoji_db"], "SELECT COUNT(*) FROM emoji_usage WHERE user_id = 17") == 1
    assert _count(env["metrics_db"], "SELECT COUNT(*) FROM bot_usage WHERE user_id = 17") == 1

    # Metrics command tracking respects ignores and opt-outs.
    server_config.set_ignore_rule(1, "channel", 106, "metrics", created_by=1)
    asyncio.run(_dispatch(env, _message(18, 106), command=True))
    assert _count(env["metrics_db"], "SELECT COUNT(*) FROM bot_usage WHERE user_id = 18") == 0

    server_config.set_user_optout(19, 1, "metrics")
    asyncio.run(_dispatch(env, _message(19, 107), command=True))
    assert _count(env["metrics_db"], "SELECT COUNT(*) FROM bot_usage WHERE user_id = 19") == 0

    asyncio.run(_dispatch(env, _message(20, 108), command=True))
    assert (
        _count(
            env["metrics_db"],
            "SELECT COUNT(*) FROM bot_usage WHERE user_id = 20 AND type = 'command'",
        )
        == 1
    )

    assert secret not in caplog.text


def test_faction_generic_optout_preserves_existing_assignment(activity_env):
    env = activity_env
    war = env["war"]
    war._score(77, ["🐺"], datetime.now(timezone.utc), 1)
    server_config.set_user_optout(77, 1, "faction")
    assert war._score(77, ["🐺"], datetime.now(timezone.utc), 1) is not None
    assert war._score(88, ["🐺"], datetime.now(timezone.utc), 1) is not None
    server_config.set_user_optout(89, 1, "faction")
    assert war._score(89, ["🐺"], datetime.now(timezone.utc), 1) is None
    with closing(sqlite3.connect(env["faction"])) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM user_factions WHERE user_id = 89"
        ).fetchone() == (0,)
        assert conn.execute(
            "SELECT COUNT(*) FROM user_factions WHERE user_id = 77"
        ).fetchone() == (1,)
        assert conn.execute(
            "SELECT COUNT(*) FROM user_factions WHERE user_id = 88"
        ).fetchone() == (1,)
        assert conn.execute(
            "SELECT SUM(usage_count) FROM faction_scores"
        ).fetchone() == (2,)


# ---------------------------------------------------------------------------
# Leaderboard visibility filtering
# ---------------------------------------------------------------------------


def test_leaderboards_and_top_users_exclude_hidden_users(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "GUILD_ID", "1")
    server_config.set_user_optout(1, 1, "visibility")
    names = {1: "user1", 2: "user2", 3: "user3"}

    # Leveling leaderboard + rank.
    monkeypatch.setattr(leveling, "XP_DB", tmp_path / "xp.db")
    levels = leveling.Leveling(None)
    with closing(sqlite3.connect(leveling.XP_DB)) as conn, conn:
        conn.executemany(
            "INSERT INTO user_xp(user_id, xp, level, prestige) VALUES (?, ?, 1, 0)",
            [(1, 100), (2, 50), (3, 25)],
        )
    guild = SimpleNamespace(id=1, get_member=lambda uid: SimpleNamespace(display_name=names[uid]))
    ctx = SimpleNamespace(
        guild=guild, author=SimpleNamespace(id=2, display_name="user2"), send=AsyncMock()
    )
    asyncio.run(levels.leaderboard.callback(levels, ctx))
    description = ctx.send.await_args.kwargs["embed"].description
    assert "user1" not in description
    assert "**1. user2**" in description and "66.7% of server XP" in description
    ctx.send.reset_mock()
    asyncio.run(levels.rank.callback(levels, ctx, SimpleNamespace(id=2, display_name="user2")))
    assert "#1" in ctx.send.await_args.args[0] and "out of 2" in ctx.send.await_args.args[0]

    # Emoji leaderboard excludes hidden totals and users.
    monkeypatch.setattr(emoji, "EMOJI_DB", tmp_path / "emoji.db")
    emoji_cog = emoji.EmojiUsageCog(None)
    emoji.record_usage(1, ["👍"] * 100)
    emoji.record_usage(2, ["🐕"] * 30)
    emoji.record_usage(3, ["🐕"] * 6)
    emoji_ctx = SimpleNamespace(
        guild=SimpleNamespace(id=1, get_member=lambda uid: SimpleNamespace(display_name=names[uid])),
        send=AsyncMock(),
    )
    asyncio.run(emoji_cog.emoji_leaderboard.callback(emoji_cog, emoji_ctx))
    description = emoji_ctx.send.await_args.kwargs["embed"].description
    assert "user1" not in description
    assert "**user2** - 30 uses" in description
    assert "83.3%" in description  # 30 of 36 visible uses

    # Faction leaderboard hides hidden members from rosters and counts.
    monkeypatch.setattr(faction, "FACTION_DB", tmp_path / "faction.db")
    monkeypatch.setattr(faction.tasks.Loop, "start", Mock())
    bot = SimpleNamespace(
        get_channel=Mock(return_value=None),
        get_user=Mock(side_effect=lambda uid: SimpleNamespace(display_name=f"Member{uid}")),
        fetch_user=AsyncMock(),
    )
    war = faction.FactionCog(bot)
    with closing(sqlite3.connect(faction.FACTION_DB)) as conn, conn:
        conn.execute(
            "INSERT INTO faction_scores(faction_id, emoji, usage_count) VALUES (1, '🐺', 10)"
        )
        conn.executemany(
            "INSERT INTO user_factions(user_id, faction_id) VALUES (?, 1)",
            [(1,), (2,), (3,)],
        )
    faction_ctx = SimpleNamespace(guild=SimpleNamespace(id=1), send=AsyncMock())
    asyncio.run(war.factionleaderboard.callback(war, faction_ctx))
    field = faction_ctx.send.await_args.kwargs["embed"].fields[0]
    assert "Members (2)" in field.value
    assert "Member1" not in field.value
    assert "Member2" in field.value and "Member3" in field.value

    # Metrics top_users excludes hidden user activity.
    monkeypatch.setattr(metrics, "METRICS_DB", tmp_path / "metrics.db")
    monkeypatch.setattr(metrics.tasks.Loop, "start", Mock())
    metrics_cog = metrics.Metrics(None)
    metrics_cog.create_plot_and_send = AsyncMock()
    with closing(sqlite3.connect(metrics.METRICS_DB)) as conn, conn:
        conn.executemany(
            "INSERT INTO bot_usage(type, user_id, guild_id) VALUES ('message', ?, 1)",
            [(1,)] * 5 + [(2,)] * 3,
        )
    metrics_ctx = SimpleNamespace(
        guild=SimpleNamespace(id=1, get_member=lambda uid: SimpleNamespace(display_name=names[uid])),
        send=AsyncMock(),
        author=SimpleNamespace(id=2),
    )
    asyncio.run(metrics_cog.top_users.callback(metrics_cog, metrics_ctx))
    df = metrics_cog.create_plot_and_send.await_args.args[1]
    assert "user1" not in df.index
    assert df.loc["user2"].sum() == 3


# ---------------------------------------------------------------------------
# Retention settings / sweep
# ---------------------------------------------------------------------------


def test_retention_settings_defaults_validation_overrides_and_reset(tmp_path):
    path = tmp_path / "server_config.db"
    assert server_config.get_retention_settings(str(path)) == server_config.RETENTION_DEFAULTS
    assert server_config.get_retention_days("quotes", str(path)) == 0

    assert server_config.set_retention_days("bot_usage", 30, updated_by=5, db_path=path) == 30
    assert server_config.set_retention_days("quotes", 0, db_path=path) == 0
    assert server_config.get_retention_overrides(str(path)) == {"bot_usage": 30, "quotes": 0}
    settings = server_config.get_retention_settings(str(path))
    assert settings["bot_usage"] == 30
    assert settings["weekly_metrics"] == 365
    status = server_config.retention_status(db_path=str(path))
    assert status["bot_usage"]["is_override"] is True
    assert status["bot_usage"]["days"] == 30
    assert status["weekly_metrics"]["is_override"] is False

    for bad_type in ("nope", "", None):
        with pytest.raises(ValueError, match="Data type"):
            server_config.set_retention_days(bad_type, 10, db_path=path)
    for bad_days in (-1, 3651, "abc", "30.5", True, None):
        with pytest.raises(ValueError, match="Days"):
            server_config.set_retention_days("bot_usage", bad_days, db_path=path)

    assert server_config.reset_retention_days("bot_usage", db_path=path) == 1
    assert server_config.get_retention_days("bot_usage", str(path)) == 90
    assert server_config.reset_retention_days("quotes", db_path=path) == 1
    assert server_config.get_retention_overrides(str(path)) == {}
    assert server_config.reset_retention_days(None, db_path=path) == 0


def _seed_retention_dbs(tmp_path, monkeypatch):
    metrics_path = tmp_path / "metrics.db"
    emoji_path = tmp_path / "emojis.db"
    quotes_path = tmp_path / "quotes.db"
    macros_path = tmp_path / "macros.db"
    migrate_database(metrics_path, METRICS_MIGRATIONS, "metrics.db")
    migrate_database(emoji_path, EMOJI_MIGRATIONS, "emojis.db")
    migrate_database(quotes_path, QUOTES_MIGRATIONS, "quotes.db")
    migrate_database(macros_path, MACROS_MIGRATIONS, "macros.db")
    monkeypatch.setattr(metrics, "METRICS_DB", metrics_path)
    monkeypatch.setattr(emoji, "EMOJI_DB", emoji_path)
    monkeypatch.setattr(metrics, "EMOJI_DB", emoji_path)
    monkeypatch.setattr(quotes, "QUOTE_DB", quotes_path)
    monkeypatch.setattr(macro, "MACRO_DB", macros_path)
    return {
        "metrics": metrics_path,
        "emoji": emoji_path,
        "quotes": quotes_path,
        "macros": macros_path,
    }


def _seed_retention_rows(paths):
    with closing(sqlite3.connect(paths["metrics"])) as conn, conn:
        conn.executemany(
            "INSERT INTO bot_usage(type, timestamp) VALUES ('message', ?)",
            [
                ("2026-01-01 00:00:00",),  # old
                ("2026-05-02 12:00:00",),  # exact cutoff, kept
                ("2026-05-30 00:00:00",),  # recent
                (None,),  # null preserved
                ("",),  # empty preserved
                ("not-a-date",),  # unparseable preserved
            ],
        )
        conn.executemany(
            "INSERT INTO weekly_metrics(week, type, count, created_at) VALUES (?, 'message', 1, ?)",
            [
                ("2025-01", "2025-01-01 00:00:00"),
                ("2026-21", "2026-05-30 00:00:00"),
                ("2026-22", None),
            ],
        )
    with closing(sqlite3.connect(paths["emoji"])) as conn, conn:
        conn.executemany(
            "INSERT INTO emoji_daily(emoji, day, usage_count) VALUES ('👍', ?, 1)",
            [("2026-01-01",), ("2026-05-27",), ("2026-05-31",), ("",)],
        )
        conn.executemany(
            "INSERT INTO emoji_daily_user(user_id, emoji, day, usage_count) VALUES (1, '👍', ?, 1)",
            [("2026-01-01",), ("2026-05-27",), ("2026-05-31",), ("",)],
        )
    with closing(sqlite3.connect(paths["quotes"])) as conn, conn:
        conn.executemany(
            "INSERT INTO quotes(quote_text, added_at) VALUES (?, ?)",
            [
                ("old", "2026-01-01 00:00:00"),
                ("recent", "2026-05-31 00:00:00"),
                ("legacy", None),
            ],
        )
    with closing(sqlite3.connect(paths["macros"])) as conn, conn:
        conn.executemany(
            "INSERT INTO macros(guild_id, name, response, updated_at) VALUES (1, ?, 'r', ?)",
            [
                ("old", "2026-01-01T00:00:00+00:00"),
                ("recent", "2026-05-31T00:00:00+00:00"),
                ("legacy", None),
            ],
        )


def test_sweep_dry_run_delete_counts_boundaries_backups_and_null_preservation(
    tmp_path, monkeypatch
):
    paths = _seed_retention_dbs(tmp_path, monkeypatch)
    _seed_retention_rows(paths)
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    for data_type, days in (
        ("bot_usage", 30),
        ("weekly_metrics", 10),
        ("emoji_daily", 5),
        ("emoji_daily_user", 5),
        ("quotes", 2),
        ("macros", 3),
    ):
        server_config.set_retention_days(data_type, days)

    backup_dir = tmp_path / "sweep-backups"
    dry = server_config.sweep(dry_run=True, now=now, backup_dir=backup_dir)
    assert dry["dry_run"] is True
    assert dry["candidates"] == 6
    assert dry["deleted"] == 0
    assert all(entry["deleted"] == 0 for entry in dry["types"].values())
    assert {k: v["candidates"] for k, v in dry["types"].items()} == {
        "bot_usage": 1,
        "weekly_metrics": 1,
        "emoji_daily": 1,
        "emoji_daily_user": 1,
        "quotes": 1,
        "macros": 1,
    }
    assert not backup_dir.exists()
    with closing(sqlite3.connect(paths["metrics"])) as conn:
        assert conn.execute("SELECT COUNT(*) FROM bot_usage").fetchone() == (6,)
        assert conn.execute("SELECT COUNT(*) FROM weekly_metrics").fetchone() == (3,)

    result = server_config.sweep(dry_run=False, now=now, backup_dir=backup_dir)
    assert result["candidates"] == 6
    assert result["deleted"] == 6
    for entry in result["types"].values():
        assert entry["deleted"] == 1
        assert entry["error"] is None
        assert entry["backup"] and Path(entry["backup"]).is_file()
    backups = {Path(entry["backup"]) for entry in result["types"].values()}
    assert len(backups) == 4  # metrics, emoji, quotes, macros

    # Backups were taken before deletion, so the old rows are present there.
    metrics_backup = next(p for p in backups if p.name.startswith("metrics-"))
    with closing(sqlite3.connect(metrics_backup)) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM bot_usage WHERE timestamp = '2026-01-01 00:00:00'"
        ).fetchone() == (1,)

    with closing(sqlite3.connect(paths["metrics"])) as conn:
        timestamps = {
            row[0] for row in conn.execute("SELECT timestamp FROM bot_usage")
        }
        assert timestamps == {
            None,
            "",
            "not-a-date",
            "2026-05-02 12:00:00",
            "2026-05-30 00:00:00",
        }
        assert conn.execute("SELECT COUNT(*) FROM bot_usage").fetchone() == (5,)
        weeks = {row[0] for row in conn.execute("SELECT week FROM weekly_metrics")}
        assert weeks == {"2026-21", "2026-22"}
    with closing(sqlite3.connect(paths["emoji"])) as conn:
        days = {row[0] for row in conn.execute("SELECT day FROM emoji_daily")}
        assert days == {"2026-05-27", "2026-05-31", ""}
        user_days = {
            row[0] for row in conn.execute("SELECT day FROM emoji_daily_user")
        }
        assert user_days == {"2026-05-27", "2026-05-31", ""}
    with closing(sqlite3.connect(paths["quotes"])) as conn:
        quotes_left = {
            row[0] for row in conn.execute("SELECT quote_text FROM quotes")
        }
        assert quotes_left == {"recent", "legacy"}
    with closing(sqlite3.connect(paths["macros"])) as conn:
        macros_left = {row[0] for row in conn.execute("SELECT name FROM macros")}
        assert macros_left == {"recent", "legacy"}

    # An immediate second sweep finds nothing and writes no new backups.
    again = server_config.sweep(dry_run=False, now=now, backup_dir=backup_dir)
    assert again["candidates"] == 0 and again["deleted"] == 0
    assert all(entry["backup"] is None for entry in again["types"].values())


def test_sweep_zero_days_never_deletes(tmp_path, monkeypatch):
    paths = _seed_retention_dbs(tmp_path, monkeypatch)
    _seed_retention_rows(paths)
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    server_config.set_retention_days("bot_usage", 0)
    result = server_config.sweep(
        dry_run=False, now=now, data_types=["bot_usage"], backup=False
    )
    assert result["types"]["bot_usage"]["days"] == 0
    assert result["types"]["bot_usage"]["cutoff"] is None
    assert result["candidates"] == 0 and result["deleted"] == 0
    with closing(sqlite3.connect(paths["metrics"])) as conn:
        assert conn.execute("SELECT COUNT(*) FROM bot_usage").fetchone() == (6,)


def test_sweep_is_transactional_per_database_and_reports_backup_failures(
    tmp_path, monkeypatch
):
    paths = _seed_retention_dbs(tmp_path, monkeypatch)
    with closing(sqlite3.connect(paths["metrics"])) as conn, conn:
        conn.execute(
            "INSERT INTO bot_usage(type, timestamp) VALUES ('message', '2026-01-01 00:00:00')"
        )
        conn.execute(
            "INSERT INTO weekly_metrics(week, type, count, created_at) VALUES ('2025-01', 'message', 1, '2025-01-01 00:00:00')"
        )
        conn.execute(
            """
            CREATE TRIGGER refuse_purge BEFORE DELETE ON bot_usage
            BEGIN SELECT RAISE(ABORT, 'blocked'); END
            """
        )
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    server_config.set_retention_days("bot_usage", 30)
    server_config.set_retention_days("weekly_metrics", 10)
    result = server_config.sweep(
        dry_run=False,
        now=now,
        data_types=["bot_usage", "weekly_metrics"],
        backup=False,
    )
    assert result["types"]["bot_usage"]["deleted"] == 0
    assert result["types"]["weekly_metrics"]["deleted"] == 0
    assert result["types"]["bot_usage"]["error"] == "IntegrityError"
    assert result["types"]["weekly_metrics"]["error"] == "IntegrityError"
    with closing(sqlite3.connect(paths["metrics"])) as conn:
        assert conn.execute("SELECT COUNT(*) FROM bot_usage").fetchone() == (1,)
        assert conn.execute("SELECT COUNT(*) FROM weekly_metrics").fetchone() == (1,)

    # A failed backup aborts deletion safely.
    with closing(sqlite3.connect(paths["quotes"])) as conn, conn:
        conn.execute(
            "INSERT INTO quotes(quote_text, added_at) VALUES ('old', '2026-01-01 00:00:00')"
        )
    server_config.set_retention_days("quotes", 1)
    monkeypatch.setattr(
        server_config,
        "_backup_database",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            sqlite3.OperationalError("disk full")
        ),
    )
    failed = server_config.sweep(
        dry_run=False, now=now, data_types=["quotes"], backup=True
    )
    assert failed["types"]["quotes"]["candidates"] == 1
    assert failed["types"]["quotes"]["deleted"] == 0
    assert failed["types"]["quotes"]["error"] == "backup:OperationalError"
    with closing(sqlite3.connect(paths["quotes"])) as conn:
        assert conn.execute("SELECT COUNT(*) FROM quotes").fetchone() == (1,)


def test_sweep_does_not_log_row_content(tmp_path, monkeypatch, caplog):
    paths = _seed_retention_dbs(tmp_path, monkeypatch)
    secret = "PRIVATE_QUOTE_BODY_9931"
    with closing(sqlite3.connect(paths["quotes"])) as conn, conn:
        conn.execute(
            "INSERT INTO quotes(quote_text, added_at) VALUES (?, '2026-01-01 00:00:00')",
            (secret,),
        )
    server_config.set_retention_days("quotes", 1)
    caplog.set_level(logging.DEBUG)
    result = server_config.sweep(
        dry_run=False,
        now=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc),
        data_types=["quotes"],
        backup=False,
    )
    assert result["deleted"] == 1
    assert secret not in caplog.text
