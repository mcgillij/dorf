import asyncio
import json
from dataclasses import FrozenInstanceError
from datetime import datetime as real_datetime
from datetime import timezone as dt_timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot import preferences, services
from bot.tools import datetime_tools, intents, registry, weather
from bot.tools.context import (
    ToolContext,
    build_tool_context,
    from_discord_ctx,
    get_tool_context,
    reset_tool_context,
    set_tool_context,
    use_tool_context,
)
from bot.workers import process_response_worker as worker


def test_tool_context_defaults_and_contextmanager_reset():
    default = get_tool_context()
    assert isinstance(default, ToolContext)
    assert default.user_id is None
    assert default.guild_id is None
    assert default.channel_id is None
    assert default.persona is None
    assert default.source is None
    assert default.timezone is None
    assert default.units == "metric"
    assert default.location is None
    assert default.country is None
    assert default.author_name is None
    assert default.request_id is None

    first = ToolContext(user_id=1, timezone="UTC")
    second = ToolContext(user_id=2, timezone="Europe/London")
    with use_tool_context(first):
        assert get_tool_context() is first
        with use_tool_context(second):
            assert get_tool_context() is second
        assert get_tool_context() is first
    assert get_tool_context() == default

    with pytest.raises(RuntimeError):
        with use_tool_context(first):
            raise RuntimeError("boom")
    assert get_tool_context() == default

    token = set_tool_context(first)
    assert get_tool_context() is first
    reset_tool_context(token)
    assert get_tool_context() == default

    with set_tool_context(second) as active:
        assert active is second
        assert get_tool_context() is second
    assert get_tool_context() == default

    with pytest.raises(FrozenInstanceError):
        first.units = "imperial"


def test_contextvar_isolation_across_async_tasks():
    async def scenario():
        entered = {"a": asyncio.Event(), "b": asyncio.Event()}
        release = {"a": asyncio.Event(), "b": asyncio.Event()}
        seen = {}
        seen_threads = {}

        async def task(name, user_id, timezone_name):
            with use_tool_context(
                ToolContext(user_id=user_id, timezone=timezone_name)
            ):
                entered[name].set()
                await release[name].wait()
                seen[name] = get_tool_context().user_id
                seen_threads[name] = await asyncio.to_thread(
                    lambda: get_tool_context().user_id
                )

        a = asyncio.create_task(task("a", 11, "UTC"))
        b = asyncio.create_task(task("b", 22, "Europe/London"))
        await asyncio.gather(entered["a"].wait(), entered["b"].wait())
        release["b"].set()
        await asyncio.sleep(0)
        release["a"].set()
        await asyncio.gather(a, b)
        return seen, seen_threads

    seen, seen_threads = asyncio.run(scenario())
    assert seen == {"a": 11, "b": 22}
    assert seen_threads == {"a": 11, "b": 22}
    assert get_tool_context().user_id is None


def test_build_tool_context_maps_task_and_preferences_safely():
    task = {
        "unique_id": "job-123",
        "discord_author_id": "42",
        "discord_guild_id": 7,
        "discord_channel_id": "8",
        "discord_author_name": "Alice",
    }
    prefs = {
        "timezone": "America/New_York",
        "units": "imperial",
        "location": "Halifax",
        "country": "Canada",
    }
    built = build_tool_context(task, "derf", prefs)
    assert built == ToolContext(
        user_id=42,
        guild_id=7,
        channel_id=8,
        persona="derf",
        source="discord",
        timezone="America/New_York",
        units="imperial",
        location="Halifax",
        country="Canada",
        author_name="Alice",
        request_id="job-123",
    )
    assert built.weather_location() == "Halifax, Canada"

    # Invalid or missing values degrade to safe defaults.
    noisy = {
        "unique_id": "x" * 500,
        "discord_author_id": True,
        "discord_guild_id": [],
        "discord_channel_id": -1,
        "discord_author_name": {"secret": "value"},
        "source": {"bad": "shape"},
    }
    bad_prefs = {
        "timezone": "Mars/Olympus",
        "units": "kelvin",
        "location": "Halifax;drop",
        "country": "Canada",
    }
    safe = build_tool_context(noisy, None, bad_prefs)
    assert safe.user_id is None
    assert safe.guild_id is None
    assert safe.channel_id is None
    assert safe.persona is None
    assert safe.source is None
    assert safe.timezone is None
    assert safe.units == "metric"
    assert safe.location is None
    assert safe.country == "Canada"
    assert safe.author_name is None
    assert len(safe.request_id) == 128
    assert build_tool_context(None, "nic", None).persona == "nic"


def test_from_discord_ctx_handles_commands_and_missing_fields():
    ctx = SimpleNamespace(
        author=SimpleNamespace(id=9, display_name="Display", name="login"),
        guild=SimpleNamespace(id=3),
        channel=SimpleNamespace(id=4),
        bot=SimpleNamespace(persona="nic"),
    )
    prefs = preferences.UserPreferences(
        user_id=9,
        timezone="UTC",
        units="metric",
        location="Toronto",
        country="Canada",
    )
    built = from_discord_ctx(ctx, "derf", prefs)
    assert built.user_id == 9
    assert built.guild_id == 3
    assert built.channel_id == 4
    assert built.persona == "derf"
    assert built.source == "discord"
    assert built.author_name == "Display"
    assert built.timezone == "UTC"
    assert built.location == "Toronto"
    assert built.country == "Canada"

    dm = SimpleNamespace(
        author=SimpleNamespace(id=9, name="login"),
        guild=None,
        channel=None,
    )
    built_from_bot = from_discord_ctx(dm, None, None)
    assert built_from_bot.persona is None
    assert built_from_bot.guild_id is None
    assert built_from_bot.channel_id is None
    assert from_discord_ctx(None, "derf", None).persona == "derf"


def test_datetime_tool_uses_context_timezone(monkeypatch):
    class FrozenDateTime(real_datetime):
        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return real_datetime(
                    2026, 1, 15, 12, 0, tzinfo=dt_timezone.utc
                ).astimezone()
            return real_datetime(2026, 1, 15, 12, 30, tzinfo=tz)

    monkeypatch.setattr(datetime_tools, "datetime", FrozenDateTime)
    with use_tool_context(ToolContext(timezone="America/New_York")):
        text = datetime_tools.get_current_datetime()
    assert "Thursday, January 15, 2026" in text
    assert "12:30" in text
    assert "EST" in text
    assert "America/New_York" in text
    assert "UTC-0500" in text

    with use_tool_context(ToolContext(timezone="Not/AZone")):
        fallback = datetime_tools.get_current_datetime()
    assert "timezone:" in fallback
    plain = datetime_tools.get_current_datetime()
    assert "timezone:" in plain


SAMPLE_WEATHER = {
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
        }
    ],
    "weather": [
        {
            "date": "2026-12-27",
            "maxtempC": "12",
            "mintempC": "4",
            "maxtempF": "54",
            "mintempF": "39",
            "hourly": [
                {
                    "chanceofrain": "20",
                    "weatherDesc": [{"value": "Sunny"}],
                },
                {
                    "chanceofrain": "40",
                    "weatherDesc": [{"value": "Cloudy"}],
                },
            ],
        },
        {
            "date": "2026-12-28",
            "maxtempC": "11",
            "mintempC": "3",
            "maxtempF": "52",
            "mintempF": "37",
            "hourly": [{"chanceofrain": "10", "weatherDesc": [{"value": "Clear"}]}],
        },
        {
            "date": "2026-12-29",
            "maxtempC": "9",
            "mintempC": "2",
            "maxtempF": "48",
            "mintempF": "36",
            "hourly": [{"chanceofrain": "60", "weatherDesc": [{"value": "Rain"}]}],
        },
    ],
}


def test_current_weather_uses_context_location_and_units(monkeypatch):
    fetched = []

    async def fake_fetch(url):
        fetched.append(url)
        return SAMPLE_WEATHER

    monkeypatch.setattr(weather, "_fetch_json", fake_fetch)
    monkeypatch.setattr(weather, "WEATHER_LOCATION", "EnvTown")

    with use_tool_context(
        ToolContext(
            location="Halifax",
            country="Canada",
            units="imperial",
            timezone="UTC",
        )
    ):
        text = weather.get_current_weather()
    assert "Halifax%2C%20Canada" in fetched[0]
    assert "Halifax, Canada [imperial]" in text
    assert "50°F" in text and "46°F" in text
    assert "9 mph" in text
    assert "54°F" in text and "39°F" in text
    assert "°C" not in text and "km/h" not in text

    with use_tool_context(
        ToolContext(location="Halifax", country="Canada", units="imperial")
    ):
        explicit = weather.get_current_weather("Boston", units="metric")
    assert "Boston" in fetched[-1]
    assert "[metric]" in explicit
    assert "10°C" in explicit and "15 km/h" in explicit
    assert "°F" not in explicit and "mph" not in explicit

    with use_tool_context(ToolContext()):
        weather.get_current_weather()
    assert "EnvTown" in fetched[-1]

    with use_tool_context(ToolContext()):
        fallback_imperial = weather.get_current_weather(units="imperial")
    assert "[imperial]" in fallback_imperial


def test_weather_cache_is_keyed_safely_and_respects_units(monkeypatch):
    calls = []

    async def fake_fetch(url):
        calls.append(url)
        return SAMPLE_WEATHER

    monkeypatch.setattr(weather, "_fetch_json", fake_fetch)
    with use_tool_context(
        ToolContext(location="Halifax", country="Canada", units="metric")
    ):
        first = weather.get_current_weather()
        second = weather.get_current_weather()
    assert first == second
    assert len(calls) == 1

    with use_tool_context(
        ToolContext(location="Halifax", country="Canada", units="imperial")
    ):
        weather.get_current_weather()
    assert len(calls) == 2

    keys = list(weather.remote.redis_client._data)
    assert keys
    assert all(key.startswith("weather:cache:") for key in keys)
    assert all("Halifax" not in key and "Canada" not in key for key in keys)


def test_weather_forecast_parsing_and_bounds(monkeypatch):
    calls = []

    async def fake_fetch(url):
        calls.append(url)
        return SAMPLE_WEATHER

    monkeypatch.setattr(weather, "_fetch_json", fake_fetch)
    with use_tool_context(
        ToolContext(location="Halifax", country="Canada", units="metric")
    ):
        two_days = weather.get_weather_forecast(days=2)
    assert "Halifax, Canada forecast (2 day(s), metric)" in two_days
    assert "2026-12-27" in two_days and "2026-12-28" in two_days
    assert "2026-12-29" not in two_days
    assert "high 12°C, low 4°C" in two_days
    assert "up to 40% chance of rain" in two_days
    assert "Cloudy" in two_days

    with use_tool_context(ToolContext(location="Halifax", units="metric")):
        clamped_high = weather.get_weather_forecast(days=99, units="imperial")
    assert "forecast (3 day(s), imperial)" in clamped_high
    assert "2026-12-29" in clamped_high
    assert "high 54°F, low 39°F" in clamped_high
    assert "°C" not in clamped_high

    with use_tool_context(ToolContext(location="Halifax", units="metric")):
        clamped_low = weather.get_weather_forecast(days=0)
    assert "forecast (1 day(s), metric)" in clamped_low
    assert "2026-12-28" not in clamped_low

    with use_tool_context(ToolContext(location="Halifax", units="metric")):
        invalid_days = weather.get_weather_forecast(days="nope")
    assert "forecast (3 day(s), metric)" in invalid_days
    assert len(calls) == 4


def test_weather_errors_are_bounded_and_not_logged_with_location(monkeypatch, caplog):
    marker = "private-weather-place"

    async def boom(url):
        raise RuntimeError("offline")

    monkeypatch.setattr(weather, "_fetch_json", boom)
    current = weather.get_current_weather(marker)
    forecast = weather.get_weather_forecast(marker)
    assert "Weather lookup failed" in current
    assert "Weather forecast lookup failed" in forecast
    assert "weather.lookup_failed error=RuntimeError" in caplog.text
    assert "weather.forecast_lookup_failed error=RuntimeError" in caplog.text
    assert marker not in caplog.text

    async def empty(url):
        return {}

    monkeypatch.setattr(weather, "_fetch_json", empty)
    assert "no data" in weather.get_current_weather("EmptyTown")
    assert "no data" in weather.get_weather_forecast("EmptyTown")


def test_weather_and_forecast_are_public_tools():
    assert registry.get_current_weather in registry.PUBLIC_TOOLS
    assert registry.get_weather_forecast in registry.PUBLIC_TOOLS
    assert registry.get_weather_forecast in registry.DIAGNOSTIC_TOOLS
    for message in (
        "what's the forecast",
        "will it rain tomorrow",
        "weather for the next 3 days",
        "snow this week",
    ):
        assert intents.uses_tools(message), message
    assert not intents.uses_tools("tell me about the birthright setting")


def test_worker_wires_tool_context_for_tools_and_chat(monkeypatch):
    monkeypatch.setattr(worker, "_publish_result", AsyncMock())
    monkeypatch.setattr(worker, "uses_tools", lambda _message: True)
    seen = []

    async def fake_query(message, *, allow_diagnostics=False):
        seen.append(get_tool_context())
        return "done"

    monkeypatch.setattr(worker, "query_with_tools", fake_query)
    prefs = preferences.UserPreferences(
        user_id=42,
        timezone="Europe/London",
        units="imperial",
        location="Toronto",
        country="Canada",
    )
    requested = []

    def fake_get_preferences(user_id):
        requested.append(user_id)
        return prefs

    monkeypatch.setattr(worker.preferences, "get_preferences", fake_get_preferences)
    queue = SimpleNamespace(
        name="response_queue",
        redis=SimpleNamespace(exists=AsyncMock(return_value=False), set=AsyncMock()),
    )
    raw = json.dumps(
        {
            "unique_id": "job1",
            "message": "forecast",
            "discord_author_id": 42,
            "discord_guild_id": 7,
            "discord_channel_id": 8,
            "discord_author_name": "Alice",
        }
    )
    asyncio.run(
        worker._answer_request(queue, raw, "response", SimpleNamespace(persona="derf"))
    )
    assert requested == [42]
    assert len(seen) == 1
    ctx = seen[0]
    assert ctx == ToolContext(
        user_id=42,
        guild_id=7,
        channel_id=8,
        persona="derf",
        source="discord",
        timezone="Europe/London",
        units="imperial",
        location="Toronto",
        country="Canada",
        author_name="Alice",
        request_id="job1",
    )
    assert get_tool_context().user_id is None


def test_worker_preferences_failure_is_safe_and_private(monkeypatch, caplog):
    marker = "secret-preference-value"
    monkeypatch.setattr(worker, "_publish_result", AsyncMock())
    monkeypatch.setattr(worker, "uses_tools", lambda _message: True)
    seen = []

    async def fake_query(message, *, allow_diagnostics=False):
        seen.append(get_tool_context())
        return "done"

    def fail(_user_id):
        raise RuntimeError(marker)

    monkeypatch.setattr(worker, "query_with_tools", fake_query)
    monkeypatch.setattr(worker.preferences, "get_preferences", fail)
    queue = SimpleNamespace(
        name="response_queue",
        redis=SimpleNamespace(exists=AsyncMock(return_value=False), set=AsyncMock()),
    )
    raw = json.dumps(
        {"unique_id": "job2", "message": "weather", "discord_author_id": 42}
    )
    asyncio.run(
        worker._answer_request(queue, raw, "response", SimpleNamespace(persona="derf"))
    )
    assert seen[0].user_id == 42
    assert seen[0].timezone is None
    assert seen[0].units == "metric"
    assert "response_worker.preferences_failed" in caplog.text
    assert marker not in caplog.text
    assert worker._publish_result.await_args.args[3] == "done"


def test_services_wires_tool_context(monkeypatch):
    seen = []

    async def fake_query(query, *, allow_diagnostics=False):
        assert allow_diagnostics is True
        seen.append(get_tool_context())
        return "service status"

    prefs = preferences.UserPreferences(
        user_id=42,
        timezone="Europe/London",
        units="imperial",
        location="Toronto",
        country="Canada",
    )
    monkeypatch.setattr(services, "query_with_tools", fake_query)
    monkeypatch.setattr(
        services.preferences, "get_preferences", lambda _user_id: prefs
    )
    ctx = SimpleNamespace(
        author=SimpleNamespace(id=42, display_name="Alice", name="alice"),
        guild=SimpleNamespace(id=7),
        channel=SimpleNamespace(id=8),
        send=AsyncMock(),
    )
    cog = services.ServicesCog(SimpleNamespace(persona="derf"))
    asyncio.run(cog.services.callback(cog, ctx, message="status"))
    assert len(seen) == 1
    built = seen[0]
    assert built.user_id == 42
    assert built.guild_id == 7
    assert built.channel_id == 8
    assert built.persona == "derf"
    assert built.source == "discord"
    assert built.author_name == "Alice"
    assert built.timezone == "Europe/London"
    assert built.units == "imperial"
    assert built.location == "Toronto"
    assert built.country == "Canada"
    assert ctx.send.await_args.args[0] == "service status"
    assert get_tool_context().user_id is None


def test_lms_tool_pool_propagates_tool_context():
    from bot import lms

    seen = []

    def call():
        seen.append(get_tool_context())
        return "ok"

    context = ToolContext(user_id=77, timezone="Asia/Tokyo")
    with use_tool_context(context):
        result = asyncio.run(lms._run_tool_call(call))
    assert result == "ok"
    assert seen == [context]
