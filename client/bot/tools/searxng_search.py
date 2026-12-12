import json
from concurrent.futures import ThreadPoolExecutor
import time
import aiohttp
from typing import List, Dict
import asyncio
import logging
import trafilatura

from bot.chroma import collection, summarize_text
from bot.constants import RELEVANT_THRESHOLD

logger = logging.getLogger(__name__)


SEARCH_URL = "https://searx.mcgillij.dev"

# Bounded so a hung searxng can't stall the RAG path for aiohttp's
# default 300s.
_HTTP_TIMEOUT = aiohttp.ClientTimeout(total=15)


def _parse_results(data_text: str):
    try:
        data = json.loads(data_text)
    except (json.JSONDecodeError, TypeError):
        logger.warning("searxng returned non-JSON body (%s chars)", len(data_text or ""))
        return []
    return data.get("results", []) or []


_PAGE_LIMIT = 6
# Shared across the bot loop and SDK callbacks running their own event loops.
_pages = ThreadPoolExecutor(max_workers=3, thread_name_prefix="search-page")


def _read_page(item):
    url, title = item["url"], item["title"]
    try:
        downloaded = trafilatura.fetch_url(url)
        article = trafilatura.extract(downloaded) if downloaded else None
        if article:
            item["content"] = summarize_text(article, max_sentences=5)
            try:
                collection.upsert(
                    documents=[article],
                    metadatas=[{"source_url": url, "title": title, "stored_at": time.time()}],
                    ids=[url],
                )
            except Exception as exc:
                logger.warning("searxng.chroma_store_failed error=%s", type(exc).__name__)
    except Exception as exc:
        # Keep the search engine snippet if just this page failed.
        logger.warning("searxng.page_failed error=%s", type(exc).__name__)
    item["content"] = item["content"][:2000]
    return item


async def search_internet(q: str, callback=None) -> List[Dict]:
    """Fetch the highest ranked distinct pages in bounded parallel batches."""
    async with aiohttp.ClientSession(timeout=_HTTP_TIMEOUT) as session:
        async with session.get(SEARCH_URL, params={"q": q, "format": "json"}, ssl=True) as response:
            if response.status != 200:
                logger.info("searxng.search_failed status=%s", response.status)
                return []
            results = _parse_results(await response.text())

    selected = {}
    for result in results:
        if not isinstance(result, dict):
            continue
        score = result.get("score")
        url = result.get("url")
        if not isinstance(score, (int, float)) or score <= RELEVANT_THRESHOLD or not isinstance(url, str):
            continue
        url = url.partition("#")[0]
        if not url or url in selected:
            continue
        title = str(result.get("title") or "Untitled")
        selected[url] = {"url": url, "score": score, "title": title,
                         "content": str(result.get("content") or "")}
        if callback:
            callback(param=f"Researching [**{len(selected)}**]: [{title}](<{url}>)")
        if len(selected) == _PAGE_LIMIT:
            break

    loop = asyncio.get_running_loop()
    pages = await asyncio.gather(*(loop.run_in_executor(_pages, _read_page, item) for item in selected.values()))
    return [page for page in pages if page["content"]]


async def search_source(source_url: str | None, topic: str, callback=None) -> List[Dict]:
    """Search a specific source for the current week's entries related to a topic."""
    url = SEARCH_URL
    source = (source_url or "").strip()
    params = {
        "q": f"site:{source} {topic}" if source else topic,
        "format": "json",
        "time_range": "week",
    }  # Narrow to current week

    async with aiohttp.ClientSession(timeout=_HTTP_TIMEOUT) as session:
        async with session.get(url, params=params, ssl=True) as response:
            if response.status == 200:
                data = await response.text()
                search_results = _parse_results(data)
                results = []

                for result in search_results:
                    title = result.get("title")
                    url = result.get("url")
                    score = result.get("score")
                    content = result.get("content")

                    if (
                        isinstance(score, (int, float))
                        and score > RELEVANT_THRESHOLD
                    ):
                        results.append(
                            {
                                "url": url,
                                "title": title,
                                "score": score,
                                "content": content,
                            }
                        )
                        if callback:
                            callback(param=f"Found relevant result: [{title}](<{url}>)")
                return results
            else:
                logger.info("searxng.source_failed status=%s", response.status)
                return []
