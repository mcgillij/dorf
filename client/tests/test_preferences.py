import asyncio
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot import config, news, preferences, preferences_cog, scheduled_base


@pytest.fixture
def prefs_db(tmp_path, monkeypatch):
    path = tmp_path / "preferences.db"
    monkeypatch.delenv("PREFERENCES_DB", raising=False)
    monkeypatch.setattr(preferences, "PREFERENCES_DB", path)
    return path


def _legacy_news_db(path):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "CREATE TABLE users (user_id INTEGER PRIMARY KEY, username TEXT NOT NULL, "
            "location TEXT, country TEXT)"
        )
        db.execute(
            "INSERT INTO users (user_id, username, location, country) "
            "VALUES (4, 'Recorder', 'Halifax', 'Canada')"
        )


def test_preferences_migration_schema_and_round_trip(prefs_db):
    preferences.init_preferences_db(prefs_db)
    with closing(sqlite3.connect(prefs_db)) as db:
        columns = [row[1] for row in db.execute("PRAGMA table_info(user_preferences)")]
        versions = [row[0] for row in db.execute("SELECT version FROM schema_migrations")]
    assert columns == [
        "user_id",
        "timezone",
        "units",
        "location",
        "country",
        "updated_at",
        "language",
    ]
    assert versions == [1, 2]

    defaults = preferences.get_preferences(42, db_path=prefs_db)
    assert defaults.user_id == 42
    assert defaults.timezone is None
    assert defaults.units == "metric"
    assert defaults.location is None
    assert defaults.country is None
    assert defaults.language == "auto"

    saved = preferences.set_preferences(
        42,
        db_path=prefs_db,
        timezone="Europe/London",
        units="imperial",
        location="Halifax",
        country="Canada",
    )
    assert saved.timezone == "Europe/London"
    assert saved.units == "imperial"
    assert saved.location == "Halifax"
    assert saved.country == "Canada"
    assert saved.updated_at

    updated = preferences.set_preferences(42, db_path=prefs_db, timezone="auto")
    assert updated.timezone is None
    assert updated.units == "imperial"
    assert updated.location == "Halifax"

    cleared = preferences.set_preferences(42, db_path=prefs_db, location=None)
    assert cleared.location is None
    assert cleared.country == "Canada"

    with pytest.raises(ValueError):
        preferences.set_preferences(42, db_path=prefs_db, units="kelvin")
    with pytest.raises(ValueError):
        preferences.set_preferences(42, db_path=prefs_db, location="Halifax;drop")
    with pytest.raises(ValueError):
        preferences.set_preferences(42, db_path=prefs_db, timezone="Mars/Olympus")
    with pytest.raises(ValueError):
        preferences.set_preferences(42, db_path=prefs_db, nope="x")
    with pytest.raises(ValueError):
        preferences.set_preferences("not-an-id", db_path=prefs_db)
    assert preferences.get_preferences(42, db_path=prefs_db).units == "imperial"


def test_missing_preferences_file_is_not_created_by_read(prefs_db):
    assert not prefs_db.exists()
    prefs = preferences.get_preferences(9, db_path=prefs_db)
    assert prefs.units == "metric"
    assert prefs.user_id == 9
    assert not prefs_db.exists()
    assert preferences.get_preferences(None, db_path=prefs_db).user_id is None


def test_legacy_news_location_fallback_and_override(tmp_path, prefs_db):
    legacy_path = tmp_path / "news.db"
    _legacy_news_db(legacy_path)

    legacy = preferences.get_preferences(
        4, db_path=prefs_db, news_db_path=legacy_path
    )
    assert legacy.location == "Halifax"
    assert legacy.country == "Canada"
    assert legacy.timezone is None
    assert legacy.units == "metric"
    assert not prefs_db.exists()

    # A working timezone row still picks up legacy location data.
    preferences.set_preferences(4, db_path=prefs_db, timezone="UTC")
    merged = preferences.get_preferences(
        4, db_path=prefs_db, news_db_path=legacy_path
    )
    assert merged.timezone == "UTC"
    assert merged.location == "Halifax"
    assert merged.country == "Canada"

    # Shared location wins over the legacy row.
    preferences.set_preferences(
        4, db_path=prefs_db, location="Toronto", country="Canada"
    )
    shared = preferences.get_preferences(
        4, db_path=prefs_db, news_db_path=legacy_path
    )
    assert shared.location == "Toronto"
    assert shared.country == "Canada"

    assert preferences.get_legacy_location(99, legacy_path) == (None, None)
    assert preferences.get_legacy_location(4, tmp_path / "missing.db") == (None, None)


def test_validation_helpers():
    assert preferences.validate_timezone(None) is None
    assert preferences.validate_timezone("") is None
    assert preferences.validate_timezone("auto") is None
    assert preferences.validate_timezone("America/New_York") == "America/New_York"
    for bad in ("Mars/Olympus", "../etc/passwd", "/etc/passwd", "x" * 200):
        with pytest.raises(ValueError):
            preferences.validate_timezone(bad)

    assert preferences.validate_units(None) == "metric"
    assert preferences.validate_units("") == "metric"
    assert preferences.validate_units(" Metric ") == "metric"
    assert preferences.validate_units("IMPERIAL") == "imperial"
    with pytest.raises(ValueError):
        preferences.validate_units("kelvin")

    assert preferences.validate_location(None) is None
    assert preferences.validate_location("  ") is None
    assert preferences.validate_location("St. John's, NL (Canada)") == "St. John's, NL (Canada)"
    with pytest.raises(ValueError):
        preferences.validate_location("Halifax; rm -rf /", allow_empty=False)
    with pytest.raises(ValueError):
        preferences.validate_location("", allow_empty=False)
    with pytest.raises(ValueError):
        preferences.validate_location("x" * 101)


def _ctx(prefix="!"):
    return SimpleNamespace(
        prefix=prefix,
        author=SimpleNamespace(id=7, display_name="Author", name="author"),
        guild=SimpleNamespace(id=1),
        channel=SimpleNamespace(id=2),
        send=AsyncMock(),
        bot=SimpleNamespace(persona="derf"),
    )


def test_timezone_units_and_prefs_commands(prefs_db):
    cog = preferences_cog.PreferencesCog(SimpleNamespace(persona="derf"))
    ctx = _ctx(prefix="#")
    assert not cog.timezone_command.checks
    assert not cog.units_command.checks
    assert not cog.prefs_command.checks

    asyncio.run(cog.timezone_command.callback(cog, ctx))
    assert "not set" in ctx.send.await_args.args[0]
    assert "#timezone" in ctx.send.await_args.args[0]

    ctx.send.reset_mock()
    asyncio.run(cog.timezone_command.callback(cog, ctx, "Not/AZone"))
    assert "Unknown timezone" in ctx.send.await_args.args[0]
    assert preferences.get_preferences(7).timezone is None

    ctx.send.reset_mock()
    asyncio.run(cog.timezone_command.callback(cog, ctx, "America/New_York"))
    assert "America/New_York" in ctx.send.await_args.args[0]
    assert preferences.get_preferences(7).timezone == "America/New_York"

    ctx.send.reset_mock()
    asyncio.run(cog.timezone_command.callback(cog, ctx, "show"))
    assert "America/New_York" in ctx.send.await_args.args[0]

    ctx.send.reset_mock()
    asyncio.run(cog.timezone_command.callback(cog, ctx, "auto"))
    assert "cleared" in ctx.send.await_args.args[0]
    assert preferences.get_preferences(7).timezone is None

    ctx.send.reset_mock()
    asyncio.run(cog.units_command.callback(cog, ctx))
    assert "metric" in ctx.send.await_args.args[0]

    ctx.send.reset_mock()
    asyncio.run(cog.units_command.callback(cog, ctx, "imperial"))
    assert "imperial" in ctx.send.await_args.args[0]
    assert preferences.get_preferences(7).units == "imperial"

    ctx.send.reset_mock()
    asyncio.run(cog.units_command.callback(cog, ctx, "kelvin"))
    assert "Units must be" in ctx.send.await_args.args[0]
    assert preferences.get_preferences(7).units == "imperial"

    preferences.set_preferences(7, location="Halifax", country="Canada")
    preferences.set_preferences(7, timezone="Europe/London")
    ctx.send.reset_mock()
    asyncio.run(cog.prefs_command.callback(cog, ctx))
    text = "\n".join(call.args[0] for call in ctx.send.await_args_list)
    assert "Europe/London" in text
    assert "imperial" in text
    assert "Halifax, Canada" in text
    assert "#timezone" in text
    assert "preferences" in cog.prefs_command.aliases


def test_preferences_command_errors_do_not_log_values(prefs_db, monkeypatch, caplog):
    marker = "private-pref-marker"
    cog = preferences_cog.PreferencesCog(SimpleNamespace(persona="derf"))
    ctx = _ctx()

    def fail(*_args, **_kwargs):
        raise RuntimeError(f"{marker} /secret/path")

    monkeypatch.setattr(preferences, "get_preferences", fail)
    asyncio.run(cog.prefs_command.callback(cog, ctx))
    assert "Could not load" in ctx.send.await_args.args[0]
    assert marker not in caplog.text


@pytest.fixture
def news_agent(tmp_path, prefs_db, monkeypatch):
    monkeypatch.setattr(config, "GUILD_ID", "1")
    monkeypatch.setattr(config, "CHAT_CHANNEL_ID", 11)
    news_path = tmp_path / "news.db"
    monkeypatch.setattr(news, "NEWS_DB", news_path)
    monkeypatch.setattr(scheduled_base.tasks.Loop, "start", Mock())
    channel = SimpleNamespace(guild=SimpleNamespace(id=1), send=AsyncMock())
    bot = SimpleNamespace(get_channel=Mock(return_value=channel), wait_until_ready=AsyncMock())
    agent = news.NewsAgent(bot)
    yield agent, news_path, channel
    agent.db.close()


def test_update_location_writes_shared_and_legacy_store(news_agent, prefs_db):
    agent, news_path, _ = news_agent
    ctx = SimpleNamespace(
        author=SimpleNamespace(id=4, name="Recorder"), send=AsyncMock()
    )
    asyncio.run(agent.update_location.callback(agent, ctx, "Halifax", "Canada"))
    assert ctx.send.await_args.args[0] == (
        "Your location has been updated to 'Halifax', and country=Canada."
    )
    shared = preferences.get_preferences(4, db_path=prefs_db)
    assert (shared.location, shared.country) == ("Halifax", "Canada")
    with closing(sqlite3.connect(news_path)) as db:
        row = db.execute(
            "SELECT location, country FROM users WHERE user_id = 4"
        ).fetchone()
    assert row == ("Halifax", "Canada")

    ctx.send.reset_mock()
    asyncio.run(
        agent.update_location.callback(agent, ctx, "Halifax;drop", "Canada")
    )
    assert "Location/country may only contain" in ctx.send.await_args.args[0]
    assert preferences.get_preferences(4, db_path=prefs_db).location == "Halifax"


def test_weather_details_prefers_shared_location_with_legacy_fallback(news_agent, prefs_db):
    agent, _, _ = news_agent

    # Shared-only location.
    preferences.set_preferences(
        5, db_path=prefs_db, location="Toronto", country="Canada", units="imperial"
    )
    assert agent.has_location(5)
    location, country, units = asyncio.run(agent._weather_details(5))
    assert (location, country, units) == ("Toronto", "Canada", "imperial")

    # Legacy-only row in the news database.
    with agent.db:
        agent.db.execute(
            "INSERT INTO users (user_id, username, location, country) "
            "VALUES (6, 'Legacy', 'Halifax', 'Canada')"
        )
    assert agent.has_location(6)
    location, country, units = asyncio.run(agent._weather_details(6))
    assert (location, country, units) == ("Halifax", "Canada", "metric")

    # Shared timezone row (no location yet) still falls back to legacy location.
    preferences.set_preferences(6, db_path=prefs_db, timezone="UTC")
    location, country, _units = asyncio.run(agent._weather_details(6))
    assert (location, country) == ("Halifax", "Canada")

    with pytest.raises(ValueError):
        asyncio.run(agent._weather_details(999))


def test_weather_embed_respects_units_and_shared_location(news_agent, prefs_db, monkeypatch):
    agent, _, _ = news_agent
    preferences.set_preferences(
        5, db_path=prefs_db, location="Toronto", country="Canada", units="imperial"
    )
    fetched_urls = []
    weather_data = {
        "current_condition": [
            {
                "temp_C": "10",
                "temp_F": "50",
                "FeelsLikeC": "8",
                "FeelsLikeF": "46",
                "weatherDesc": [{"value": "Sunny"}],
                "winddir16Point": "NW",
                "windspeedKmph": "15",
                "windspeedMiles": "9",
                "humidity": "60",
                "pressure": "1010",
                "visibility": "10",
                "localObsDateTime": "2026-12-27 12:00 PM",
            }
        ],
        "nearest_area": [
            {
                "areaName": [{"value": "Toronto"}],
                "country": [{"value": "Canada"}],
            }
        ],
    }

    class FakeResponse:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def json(self):
            return weather_data

    class FakeSession:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def get(self, url):
            fetched_urls.append(url)
            return FakeResponse()

    monkeypatch.setattr(news.aiohttp, "ClientSession", FakeSession)
    embed = asyncio.run(agent.fetch_weather_embed(5))
    fields = {field.name: field.value for field in embed.fields}
    assert fields["Temperature"].startswith("50°F")
    assert fields["Feels Like"].startswith("46°F")
    assert fields["Wind"].startswith("9 mph")
    assert "Toronto+Canada" in fetched_urls[0]

    metric_embed = news.build_weather_embed(weather_data, "metric")
    metric_fields = {field.name: field.value for field in metric_embed.fields}
    assert metric_fields["Temperature"].startswith("10°C")
    assert metric_fields["Wind"].startswith("15 km/h")


def test_scheduled_weather_uses_shared_location_only(news_agent, prefs_db):
    agent, _, _ = news_agent
    preferences.set_preferences(
        5, db_path=prefs_db, location="Toronto", country="Canada"
    )
    agent.get_user_preferences = AsyncMock(return_value=[])
    agent.fetch_weather_embed = AsyncMock(return_value="weather")

    async def collect():
        return [message async for message in agent.task_messages(5, "weather")]

    messages = asyncio.run(collect())
    assert messages == [{"embed": "weather"}]
    agent.fetch_weather_embed.assert_awaited_once_with(5)


def test_preferences_extension_registered_on_both_bots():
    from bot import bots

    assert "bot.preferences_cog" in bots.EXTENTIONS
    assert "bot.preferences_cog" in bots.NIC_EXTENTIONS
