"""Weather tool: current conditions + today's forecast from wttr.in.
Read-only HTTP GET, cached so follow-up questions don't re-hit the service."""

import asyncio
import json
import logging
import urllib.parse

import aiohttp

from bot.config import WEATHER_CACHE_TTL, WEATHER_LOCATION
from bot.tools import remote

logger = logging.getLogger(__name__)

_HTTP_TIMEOUT = aiohttp.ClientTimeout(total=15)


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


def _summarize(data: dict, label: str) -> str:
    current = (data.get("current_condition") or [{}])[0]
    description = ((current.get("weatherDesc") or [{}])[0].get("value")) or "unknown"
    today = (data.get("weather") or [{}])[0]
    hourly = today.get("hourly") or []
    rain = max((_int_or_0(h.get("chanceofrain")) for h in hourly), default=0)
    return (
        f"{label}: {current.get('temp_C', '?')}°C "
        f"(feels like {current.get('FeelsLikeC', '?')}°C), {description}. "
        f"Wind {current.get('winddir16Point', '?')} "
        f"{current.get('windspeedKmph', '?')} km/h, humidity {current.get('humidity', '?')}%.\n"
        f"Today: high {today.get('maxtempC', '?')}°C, low {today.get('mintempC', '?')}°C, "
        f"up to {rain}% chance of rain."
    )


def get_current_weather(location: str = "") -> str:
    """Get the current weather and today's forecast. Pass a city name to check somewhere else. Leave empty for dorf's home location — never pass a server or host name, they are not places."""
    query = (location or "").strip() or WEATHER_LOCATION
    label = query or "home location (auto-detected)"
    url = (
        f"https://wttr.in/{urllib.parse.quote(query)}?format=j1"
        if query
        else "https://wttr.in/?format=j1"
    )

    def produce() -> str:
        try:
            data = asyncio.run(_fetch_json(url))
        except Exception as exc:
            logger.warning("weather.lookup_failed error=%s", type(exc).__name__)
            return f"Weather lookup failed for {label}: {exc}"
        if not data.get("current_condition"):
            return f"Weather lookup failed: no data for {label}"
        return _summarize(data, label)

    return remote.cached(f"weather:cache:{query or 'auto'}", WEATHER_CACHE_TTL, produce)
