"""Service health probe: plain HTTP GET against configured (or passed) URLs,
recording status code and latency. Read-only; GET only."""

import asyncio
import logging
import time

import aiohttp

from bot.config import SERVICE_HEALTH_CACHE_TTL, SERVICE_URLS
from bot.tools import remote

logger = logging.getLogger(__name__)

_HTTP_TIMEOUT = aiohttp.ClientTimeout(total=5)


async def _probe(session: aiohttp.ClientSession, url: str) -> tuple[str, str]:
    started = time.monotonic()
    try:
        async with session.get(url, allow_redirects=True) as response:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            # Drain nothing; just close. Status alone is the health signal.
            state = "OK" if response.status < 400 else "FAIL"
            return url, f"{state} {response.status} ({elapsed_ms}ms)"
    except Exception as exc:
        return url, f"FAIL ({type(exc).__name__})"


async def probe_services(urls: list[str]) -> list[tuple[str, str]]:
    async with aiohttp.ClientSession(timeout=_HTTP_TIMEOUT) as session:
        return await asyncio.gather(*[_probe(session, url) for url in urls])


def _probe_all(urls: list[str]) -> str:
    pairs = asyncio.run(probe_services(urls))
    return "\n".join(f"{url}: {status}" for url, status in pairs)



def get_service_health(url: str = "") -> str:
    """Check whether websites or services are up and responding. Pass a full URL to check one specific service; leave empty to check all of dorf's configured services."""
    target = (url or "").strip()
    urls = [target] if target else list(SERVICE_URLS)
    if not urls:
        return "No service URLs configured. Set SERVICE_URLS in the bot's .env, or pass a URL."
    key = f"service_health:cache:{','.join(sorted(urls))}"
    return remote.cached(key, SERVICE_HEALTH_CACHE_TTL, lambda: _probe_all(urls))
