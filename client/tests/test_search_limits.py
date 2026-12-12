import asyncio
import json
from threading import Lock
import time
from unittest.mock import AsyncMock, MagicMock, Mock

from bot.chroma import RAGContextBuilder
from bot.tools import searxng_search as search


def test_bounded_search_keeps_order_and_snippets(monkeypatch):
    pages = [{"url": f"https://example.org/{index}", "score": 1, "content": "snippet"} for index in range(9)]
    pages.insert(1, dict(pages[0], url=pages[0]["url"] + "#fragment"))
    http = MagicMock()
    http.__aenter__.return_value = http
    response = http.get.return_value.__aenter__.return_value
    response.status = 200
    response.text = AsyncMock(return_value=json.dumps({"results": pages}))
    monkeypatch.setattr(search.aiohttp, "ClientSession", Mock(return_value=http))
    active = peak = 0
    lock = Lock()

    def download(url):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.04)
        with lock:
            active -= 1
        if url.endswith("/1"):
            raise OSError("offline")
        return "article"

    monkeypatch.setattr(search.trafilatura, "fetch_url", download)
    monkeypatch.setattr(search.trafilatura, "extract", lambda data: data)
    store = Mock()
    monkeypatch.setattr(search, "collection", store)
    started = time.monotonic()
    result = asyncio.run(search.search_internet("topic"))
    print(f"Six 40ms pages took {time.monotonic()-started:.3f}s, peak {peak} downloads")
    assert [doc["url"] for doc in result] == [f"https://example.org/{index}" for index in range(6)]
    assert 1 < peak <= 3
    assert result[1]["content"] == "snippet"
    assert store.upsert.call_count == 5


def test_fresh_results_supersede_matching_cached_documents_and_survive_offline():
    cached = [{"url": "first", "content": "old"}, {"url": "second", "content": "cached"}]
    newer = {"url": "first", "content": "new"}
    newest = {"url": "first", "content": "latest"}
    live = AsyncMock(side_effect=[[newer], [newest], OSError("offline")])
    builder = RAGContextBuilder(Mock(), live)
    builder.search_chroma = Mock(return_value=cached)
    assert asyncio.run(builder.retrieve("today")) == [newer, cached[1]]
    assert asyncio.run(builder.retrieve("today")) == [newest, cached[1]]
    assert asyncio.run(builder.retrieve("today")) == cached
    docs = [{"url": str(i), "title": "headline", "content": "a"*10000} for i in range(20)]
    context = builder.build_context_text(docs)
    assert 2000 < len(context) <= 12000
    assert context.count("Source:") == context.count("headline")


def test_source_filter_is_only_added_when_configured(monkeypatch):
    http = MagicMock()
    http.__aenter__.return_value = http
    response = http.get.return_value.__aenter__.return_value
    response.status = 200
    response.text = AsyncMock(return_value='{"results": []}')
    monkeypatch.setattr(search.aiohttp, "ClientSession", Mock(return_value=http))
    for source, expected in ((None, "cycling"), ("", "cycling"), ("example.org", "site:example.org cycling")):
        asyncio.run(search.search_source(source, "cycling"))
        assert http.get.call_args.kwargs["params"]["q"] == expected
