import asyncio
import logging
from io import BytesIO
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from bot import lms
from bot.tools import (
    image_generation,
    intents,
    rag_search,
    registry,
    translate_tools,
    web_search,
)
from bot.tools.links import collect_tool_links


def _png(width=16, height=10):
    buffer = BytesIO()
    Image.new("RGB", (width, height), (10, 20, 30)).save(buffer, format="PNG")
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# Web search tool
# ---------------------------------------------------------------------------


def test_web_search_formats_bounded_results_and_links_without_private_logs(
    monkeypatch, caplog
):
    caplog.set_level(logging.DEBUG)
    query_marker = "private-web-query-marker"
    snippet_marker = "private-web-snippet-marker"

    async def fake_search(query, callback=None):
        assert query == query_marker
        assert callback is None
        return [
            {
                "title": f"Result {index} {query_marker}",
                "url": f"https://example.org/page-{index}?q={query_marker}",
                "content": f"{snippet_marker} " + "x" * 1000,
            }
            for index in range(10)
        ]

    monkeypatch.setattr(web_search, "search_internet", fake_search)
    with collect_tool_links() as links:
        result = web_search.web_search(query_marker, max_results=99)
    assert "1." in result and "5." in result and "6." not in result
    assert "https://example.org/page-0" in result
    assert len(result) <= 1800
    assert links == [
        f"https://example.org/page-{index}?q={query_marker}" for index in range(5)
    ]
    assert query_marker not in caplog.text
    assert snippet_marker not in caplog.text


def test_web_search_handles_empty_results_errors_and_timeouts(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    error_marker = "private-search-error-marker"
    assert "non-empty" in web_search.web_search("   ")

    async def empty_search(query, callback=None):
        return []

    monkeypatch.setattr(web_search, "search_internet", empty_search)
    assert "No web search results" in web_search.web_search("nothing")

    async def failing_search(query, callback=None):
        raise RuntimeError(error_marker)

    monkeypatch.setattr(web_search, "search_internet", failing_search)
    result = web_search.web_search("fails")
    assert result == "Web search failed right now."
    assert "tool.web_search_failed error=RuntimeError" in caplog.text
    assert error_marker not in caplog.text

    async def slow_search(query, callback=None):
        await asyncio.sleep(5)

    monkeypatch.setenv("WEB_SEARCH_TIMEOUT_S", "0.05")
    monkeypatch.setattr(web_search, "search_internet", slow_search)
    assert "timed out" in web_search.web_search("slow").lower()


# ---------------------------------------------------------------------------
# Knowledge / RAG tool
# ---------------------------------------------------------------------------


def test_knowledge_search_formats_bounded_context_and_sources(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    query_marker = "private-rag-query-marker"
    content_marker = "private-rag-content-marker"

    def fake_query(query, top_k=5):
        assert query == query_marker
        assert top_k == 3
        return [
            {
                "title": f"Doc {index}",
                "url": f"https://docs.example/{index}",
                "content": f"{content_marker} " + "y" * 1000,
                "distance": 0.1,
            }
            for index in range(10)
        ]

    monkeypatch.setattr(rag_search.chroma, "query_chromadb", fake_query)
    with collect_tool_links() as links:
        result = rag_search.knowledge_search(query_marker, max_results=3)
    assert "1." in result and "3." in result and "4." not in result
    assert "https://docs.example/0" in result
    assert len(result) <= 1800
    assert links == [f"https://docs.example/{index}" for index in range(3)]
    assert query_marker not in caplog.text
    assert content_marker not in caplog.text


def test_knowledge_search_handles_empty_errors_and_timeouts(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    marker = "private-rag-error-marker"
    assert "non-empty" in rag_search.knowledge_search("   ")

    monkeypatch.setattr(
        rag_search.chroma, "query_chromadb", lambda query, top_k=5: []
    )
    assert "No relevant knowledge base" in rag_search.knowledge_search("miss")

    def failing_query(query, top_k=5):
        raise RuntimeError(marker)

    monkeypatch.setattr(rag_search.chroma, "query_chromadb", failing_query)
    result = rag_search.knowledge_search("fails")
    assert result == "Knowledge search failed right now."
    assert "tool.knowledge_search_failed error=RuntimeError" in caplog.text
    assert marker not in caplog.text

    def slow_query(query, top_k=5):
        import time

        time.sleep(0.2)
        return []

    monkeypatch.setattr(rag_search, "_TIMEOUT_S", 0.05)
    monkeypatch.setattr(rag_search.chroma, "query_chromadb", slow_query)
    assert "timed out" in rag_search.knowledge_search("slow").lower()


# ---------------------------------------------------------------------------
# Translation tool
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "direction, wrapper",
    [
        ("to_marathi", "translate_to_indian"),
        ("english_to_marathi", "translate_to_indian"),
        ("to_english", "translate_to_english"),
        ("marathi_to_english", "translate_to_english"),
        ("mr->en", "translate_to_english"),
    ],
)
def test_translate_text_uses_tracked_wrappers(monkeypatch, direction, wrapper):
    input_marker = "private-translate-input-marker"
    output_marker = "private-translate-output-marker"
    called = []

    async def fake_translate(text, callback=None):
        called.append(text)
        return output_marker

    monkeypatch.setattr(lms, wrapper, fake_translate)
    assert (
        translate_tools.translate_text(input_marker, direction) == output_marker
    )
    assert called == [input_marker]


def test_translate_text_validates_bounds_and_keeps_text_private(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    input_marker = "private-translate-input-marker"
    output_marker = "private-translate-output-marker"
    called = []

    async def failing_translate(text, callback=None):
        called.append(text)
        raise RuntimeError(output_marker)

    monkeypatch.setattr(lms, "translate_to_indian", failing_translate)
    result = translate_tools.translate_text(input_marker, "to_marathi")
    assert result == "Translation failed right now."
    assert called == [input_marker]
    assert "tool.translate_failed direction=to_marathi error=RuntimeError" in caplog.text
    assert input_marker not in caplog.text
    assert output_marker not in caplog.text

    assert "Unknown translation direction" in translate_tools.translate_text(
        "hello", "klingon"
    )
    assert "too long" in translate_tools.translate_text("x" * 2001, "to_marathi")
    assert "non-empty" in translate_tools.translate_text("   ", "to_marathi")
    assert len(called) == 1

    async def long_translate(text, callback=None):
        return "z" * 5000

    monkeypatch.setattr(lms, "translate_to_english", long_translate)
    assert len(translate_tools.translate_text("input", "to_english")) == 3000


# ---------------------------------------------------------------------------
# Image generation tool
# ---------------------------------------------------------------------------


def _patch_image_success(monkeypatch, tmp_path, *, image_bytes=None):
    image_generation.reset_image_state()
    monkeypatch.setenv("IMAGE_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(image_generation, "_missing_assets", lambda: [])
    monkeypatch.setattr(
        image_generation, "_build_workflow", lambda prompt: {"prompt": prompt}
    )
    render = AsyncMock(
        return_value=[image_bytes if image_bytes is not None else _png()]
    )
    monkeypatch.setattr(image_generation, "_render_comfyui", render)
    return render


def test_generate_image_saves_bounded_result_without_private_logs(
    monkeypatch, tmp_path, caplog
):
    caplog.set_level(logging.DEBUG)
    image_generation.reset_image_state()
    prompt_marker = "private-image-prompt-marker"
    render = _patch_image_success(monkeypatch, tmp_path)
    result = image_generation.generate_image(prompt_marker)
    assert "Image generated:" in result
    assert "status: ok" in result
    assert "16x10" in result
    assert prompt_marker not in result
    assert prompt_marker not in caplog.text
    assert "tool.image_generated status=ok" in caplog.text
    render.assert_awaited_once()
    saved = list(tmp_path.glob("image-*.png"))
    assert len(saved) == 1
    with Image.open(saved[0]) as image:
        assert image.size == (16, 10)


def test_generate_image_async_service_helper_returns_metadata(monkeypatch, tmp_path):
    image_generation.reset_image_state()
    _patch_image_success(monkeypatch, tmp_path)
    out_dir = tmp_path / "service"
    result = asyncio.run(
        image_generation.generate_image_async(
            "service prompt", output_dir=out_dir, timeout_s=5
        )
    )
    assert result["status"] == "ok"
    assert result["width"] == 16 and result["height"] == 10
    assert "prompt" not in result
    assert result["mime"] == "image/png"
    assert (out_dir).is_dir()
    assert list(out_dir.glob("image-*.png"))


def test_generate_image_honors_quota_and_bounds(monkeypatch, tmp_path, caplog):
    _patch_image_success(monkeypatch, tmp_path)
    assert "non-empty" in image_generation.generate_image("   ")
    assert "too long" in image_generation.generate_image("p" * 501)
    assert "Image generated:" in image_generation.generate_image("first")
    assert "Image generated:" in image_generation.generate_image("second")
    limited = image_generation.generate_image("third")
    assert "rate limit" in limited.lower()


def test_generate_image_reports_missing_assets_and_errors(monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    image_generation.reset_image_state()
    monkeypatch.setenv("IMAGE_OUTPUT_DIR", str(tmp_path))
    render = AsyncMock(return_value=[_png()])
    monkeypatch.setattr(image_generation, "_render_comfyui", render)
    monkeypatch.setattr(
        image_generation, "_build_workflow", lambda prompt: {"prompt": prompt}
    )
    monkeypatch.setattr(
        image_generation, "_missing_assets", lambda: ["war_waifus.json"]
    )
    missing = image_generation.generate_image("draw something")
    assert "not configured" in missing
    assert "war_waifus.json" in missing
    render.assert_not_awaited()

    image_generation.reset_image_state()
    monkeypatch.setattr(image_generation, "_missing_assets", lambda: [])
    error_marker = "private-comfy-error-marker"

    async def failing_render(workflow, timeout_s):
        raise RuntimeError(error_marker)

    monkeypatch.setattr(image_generation, "_render_comfyui", failing_render)
    failed = image_generation.generate_image("draw something")
    assert "unavailable" in failed.lower()
    assert "tool.image_failed error=RuntimeError" in caplog.text
    assert error_marker not in caplog.text

    image_generation.reset_image_state()

    async def slow_render(workflow, timeout_s):
        await asyncio.sleep(5)

    monkeypatch.setenv("IMAGE_TOOL_TIMEOUT_S", "0.05")
    monkeypatch.setattr(image_generation, "_render_comfyui", slow_render)
    timed_out = image_generation.generate_image("draw slowly")
    assert "timed out" in timed_out.lower()
    assert error_marker not in caplog.text


def test_generate_image_rejects_oversized_or_invalid_output(monkeypatch, tmp_path, caplog):
    _patch_image_success(monkeypatch, tmp_path, image_bytes=_png(5000, 10))
    result = image_generation.generate_image("too big")
    assert "dimension" in result.lower()
    assert "private" not in caplog.text

    image_generation.reset_image_state()
    _patch_image_success(monkeypatch, tmp_path, image_bytes=b"not an image")
    result = image_generation.generate_image("bad bytes")
    assert "failed" in result.lower()


def test_media_intents_match_requests_and_ignore_normal_chat():
    for message in (
        "search the web for rust news",
        "web search for open source licenses",
        "look up the weather radar online",
        "what's in the knowledge base about dwarves",
        "search the knowledge base for release notes",
        "what do you know about the birthright setting",
        "translate hello world to marathi",
        "translate this from marathi to english",
        "draw me a dragon",
        "generate an image of a snowy mountain",
        "create a picture of a cat",
    ):
        assert intents.uses_tools(message), message
    for message in (
        "tell me about the birthright setting",
        "what's a good recipe for chili",
        "thank you for your help",
        "write a poem about dwarves",
        "how do I make sourdough",
        "I like to draw in my free time",
        "can you describe a photo you saw",
    ):
        assert not intents.uses_tools(message), message


def test_media_public_tools_have_lmstudio_docstrings_and_metadata():
    for tool in (
        registry.web_search,
        registry.knowledge_search,
        registry.translate_text,
        registry.generate_image,
    ):
        assert tool in registry.PUBLIC_TOOLS
        assert tool in registry.DIAGNOSTIC_TOOLS
        assert (tool.__doc__ or "").strip()
        policy = registry.tool_policy(tool)
        assert policy is not None
        assert policy.access == "public"
        assert policy.timeout_s > 0
        assert policy.requires_identity is False
