"""Weather tools: current conditions and a short forecast from wttr.in.
Read-only HTTP GET, cached so follow-up questions don't re-hit the service."""

import asyncio
import hashlib
import json
import logging
import urllib.parse

import aiohttp

from bot.config import WEATHER_CACHE_TTL, WEATHER_LOCATION
from bot.preferences import UNITS_IMPERIAL, UNITS_METRIC
from bot.tools import remote
from bot.tools.context import get_tool_context

logger = logging.getLogger(__name__)

_HTTP_TIMEOUT = aiohttp.ClientTimeout(total=15)
_UNIT_ALIASES = {
    "metric": UNITS_METRIC,
    "c": UNITS_METRIC,
    "celsius": UNITS_METRIC,
    "imperial": UNITS_IMPERIAL,
    "f": UNITS_IMPERIAL,
    "fahrenheit": UNITS_IMPERIAL,
}


async def _fetch_json(url: str) -> dict:
    async with aiohttp.ClientSession(timeout=_HTTP_TIMEOUT) as session:
        async with session.get(url, ssl=True) as response:
            body = await response.text()
            if response.status != 200:
                raise RuntimeError(f"HTTP {response.status}")
            return json.loads(body)


def _int_or_0(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _resolve_units(value="") -> str:
    text = "" if value is None else str(value).strip().casefold()
    if text in _UNIT_ALIASES:
        return _UNIT_ALIASES[text]
    context = get_tool_context()
    return _UNIT_ALIASES.get(str(context.units).strip().casefold(), UNITS_METRIC)


def _resolve_location(location) -> str:
    explicit = str(location or "").strip()
    if explicit:
        return explicit[:120]
    context_location = get_tool_context().weather_location()
    if context_location:
        return context_location[:120]
    return str(WEATHER_LOCATION or "").strip()[:120]


def _weather_url(query: str) -> str:
    if query:
        return f"https://wttr.in/{urllib.parse.quote(query)}?format=j1"
    return "https://wttr.in/?format=j1"


def _cache_key(kind: str, query: str, units: str, days: int | None = None) -> str:
    digest = hashlib.sha256((query or "").casefold().encode("utf-8")).hexdigest()[:16]
    if days is None:
        return f"weather:cache:{kind}:{units}:{digest}"
    return f"weather:cache:{kind}:{units}:{days}d:{digest}"


def _summarize(data: dict, label: str, units: str = UNITS_METRIC) -> str:
    current = (data.get("current_condition") or [{}])[0]
    description = ((current.get("weatherDesc") or [{}])[0].get("value")) or "unknown"
    today = (data.get("weather") or [{}])[0]
    hourly = today.get("hourly") or []
    rain = max((_int_or_0(h.get("chanceofrain")) for h in hourly), default=0)
    if units == UNITS_IMPERIAL:
        temp = (
            f"{current.get('temp_F', '?')}°F "
            f"(feels like {current.get('FeelsLikeF', '?')}°F)"
        )
        wind = f"{current.get('windspeedMiles', '?')} mph"
        high = f"{today.get('maxtempF', '?')}°F"
        low = f"{today.get('mintempF', '?')}°F"
    else:
        temp = (
            f"{current.get('temp_C', '?')}°C "
            f"(feels like {current.get('FeelsLikeC', '?')}°C)"
        )
        wind = f"{current.get('windspeedKmph', '?')} km/h"
        high = f"{today.get('maxtempC', '?')}°C"
        low = f"{today.get('mintempC', '?')}°C"
    return (
        f"{label} [{units}]: {temp}, {description}. "
        f"Wind {current.get('winddir16Point', '?')} {wind}, "
        f"humidity {current.get('humidity', '?')}%.\n"
        f"Today: high {high}, low {low}, "
        f"up to {rain}% chance of rain."
    )


def _coerce_days(days) -> int:
    try:
        value = int(days)
    except (TypeError, ValueError, OverflowError):
        return 3
    return min(3, max(1, value))


def _summarize_forecast(
    data: dict, label: str, days: int, units: str = UNITS_METRIC
) -> str:
    forecast_days = data.get("weather") or []
    if not forecast_days:
        return f"Weather forecast failed: no data for {label}"
    imperial = units == UNITS_IMPERIAL
    unit_symbol = "°F" if imperial else "°C"
    high_key = "maxtempF" if imperial else "maxtempC"
    low_key = "mintempF" if imperial else "mintempC"
    lines = [f"{label} forecast ({days} day(s), {units}):"]
    for day in forecast_days[:days]:
        hourly = day.get("hourly") or []
        rain = max((_int_or_0(h.get("chanceofrain")) for h in hourly), default=0)
        description = ""
        if hourly:
            sample = hourly[min(len(hourly) - 1, max(0, len(hourly) // 2))]
            description = (
                ((sample.get("weatherDesc") or [{}])[0].get("value") or "").strip()
            )
        line = (
            f"{day.get('date', '?')}: high {day.get(high_key, '?')}{unit_symbol}, "
            f"low {day.get(low_key, '?')}{unit_symbol}, "
            f"up to {rain}% chance of rain"
        )
        if description:
            line += f", {description}"
        lines.append(line + ".")
    return "\n".join(lines)


def get_current_weather(location: str = "", units: str = "") -> str:
    """Get the current weather and today's forecast. Pass a city name to check somewhere else. Leave empty to use the user's saved location, then dorf's home location — never pass a server or host name, they are not places. Pass units='metric' or 'imperial' to override the saved preference."""
    query = _resolve_location(location)
    unit = _resolve_units(units)
    label = query or "home location (auto-detected)"
    url = _weather_url(query)

    def produce() -> str:
        try:
            data = asyncio.run(_fetch_json(url))
        except Exception as exc:
            logger.warning("weather.lookup_failed error=%s", type(exc).__name__)
            return f"Weather lookup failed for {label}: {exc}"
        if not data.get("current_condition"):
            return f"Weather lookup failed: no data for {label}"
        return _summarize(data, label, unit)

    return remote.cached(_cache_key("current", query, unit), WEATHER_CACHE_TTL, produce)


def get_weather_forecast(location: str = "", days: int = 3, units: str = "") -> str:
    """Get a short weather forecast for the next 1 to 3 days. Pass a city name to check somewhere else, or leave location empty for the user's saved location then dorf's home location. days is 1-3 (default 3); units is 'metric' or 'imperial' or empty to use the saved preference."""
    query = _resolve_location(location)
    day_count = _coerce_days(days)
    unit = _resolve_units(units)
    label = query or "home location (auto-detected)"
    url = _weather_url(query)

    def produce() -> str:
        try:
            data = asyncio.run(_fetch_json(url))
        except Exception as exc:
            logger.warning(
                "weather.forecast_lookup_failed error=%s", type(exc).__name__
            )
            return f"Weather forecast lookup failed for {label}: {exc}"
        if not data.get("weather"):
            return f"Weather forecast failed: no data for {label}"
        return _summarize_forecast(data, label, day_count, unit)

    return remote.cached(
        _cache_key("forecast", query, unit, day_count), WEATHER_CACHE_TTL, produce
    )
