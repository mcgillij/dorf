"""Private Discord and model inputs must stay out of application logs."""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from bot import sdcog, utilities

PROMPT = "private-prompt-marker"
ATTACHMENT = b"private-image-marker"
URL = "https://example.invalid/image?sig=private-signature-marker"
OUTPUT = "private-tool-output-marker"
ANSWER = "private-answer-marker"


@pytest.fixture(autouse=True)
def assert_private_logs(caplog):
    caplog.set_level(logging.DEBUG)
    yield
    for marker in (PROMPT, ATTACHMENT.decode(), "private-signature-marker", OUTPUT, ANSWER):
        assert marker not in caplog.text


def attachment_context():
    attachment = SimpleNamespace(filename=PROMPT + ".png", url=URL, read=AsyncMock(return_value=ATTACHMENT))
    channel = SimpleNamespace(send=AsyncMock())
    message = SimpleNamespace(id=123, content=PROMPT, attachments=[attachment], channel=channel)
    return SimpleNamespace(message=message, guild=None, send=channel.send), attachment


@pytest.mark.parametrize("command", ["generate_draw_image", "generate_photo_image"])
def test_full_image_queue_does_not_read_attachment(command):
    ctx, attachment = attachment_context()

    async def scenario():
        queue = asyncio.Queue(maxsize=1)
        queue.put_nowait("busy")
        await getattr(sdcog.ImageGen, command).callback(SimpleNamespace(unified_queue=queue), ctx, prompt=PROMPT)

    asyncio.run(scenario())
    attachment.read.assert_not_called()
    assert "queue is full" in ctx.send.await_args.args[0]


@pytest.mark.parametrize("outcome", ["success", "missing", "error"])
def test_image_queue_logs_metadata_even_with_private_workflow(monkeypatch, tmp_path, caplog, outcome):
    ctx, attachment = attachment_context()
    monkeypatch.setattr(sdcog, "COMFY_INPUT_DIR", tmp_path)
    monkeypatch.setattr(sdcog, "_missing_image_assets", lambda *_: ["input_spack.json"] if outcome == "missing" else [])
    monkeypatch.setattr(sdcog, "process_image_data", lambda data: data)
    monkeypatch.setattr(sdcog, "_read_json", lambda _: {key: {"inputs": {}} for key in ("2", "3", "5")})

    async def scenario():
        cog = sdcog.ImageGen(SimpleNamespace(get_cog=lambda _: None))
        cog.get_images = AsyncMock(return_value={"output": [ATTACHMENT]})
        if outcome == "error":
            cog.get_images.side_effect = RuntimeError(f"{PROMPT} {URL} {OUTPUT}")
        try:
            await cog.generate_draw_image.callback(cog, ctx, prompt=PROMPT)
            await asyncio.wait_for(cog.unified_queue.join(), timeout=2)
        finally:
            await cog.cog_unload()
        if outcome == "missing":
            attachment.read.assert_not_called()
            cog.get_images.assert_not_called()
            assert "image.assets_missing" in caplog.text
        else:
            attachment.read.assert_awaited_once()
            assert f"bytes={len(ATTACHMENT)}" in caplog.text
            assert cog.get_images.await_args.args[0]["3"]["inputs"]["text"].startswith(PROMPT)
            if outcome == "error":
                assert "image.generation_failed error=RuntimeError" in caplog.text
            else:
                assert any("file" in call.kwargs for call in ctx.send.await_args_list)

    asyncio.run(scenario())
    assert not list(tmp_path.iterdir())
    assert "request_id=123" in caplog.text
    assert "duration_ms=" in caplog.text


def test_image_reaction_errors_do_not_log_signed_url(monkeypatch, caplog):
    ctx, _ = attachment_context()
    monkeypatch.setattr(sdcog, "_missing_image_assets", lambda *_: [])
    monkeypatch.setattr(sdcog.aiohttp, "ClientSession", Mock(side_effect=OSError(URL)))

    async def scenario():
        cog = sdcog.ImageGen(SimpleNamespace(get_cog=lambda _: None))
        try:
            await cog.on_reaction_add(SimpleNamespace(emoji=cog.photo_emoji, message=ctx.message), SimpleNamespace(bot=False))
            await asyncio.wait_for(cog.unified_queue.join(), timeout=2)
        finally:
            await cog.cog_unload()

    asyncio.run(scenario())
    assert "image.job_failed request_id=123 error=OSError" in caplog.text
    ctx.message.channel.send.assert_awaited_once_with("Image processing failed. Please try again.")


def test_tool_messages_and_final_answer_are_returned_privately(monkeypatch, caplog):
    from bot import lms

    def act(query, tools, *, on_message, **kwargs):
        assert query.startswith(PROMPT)
        on_message(SimpleNamespace(role="tool", content=[SimpleNamespace(type="toolCallResult", content=OUTPUT)]))
        on_message(SimpleNamespace(role="assistant", content=[SimpleNamespace(type="text", text=ANSWER)]))

    monkeypatch.setattr(lms, "_model", SimpleNamespace(act=act))
    assert asyncio.run(lms.query_with_tools(PROMPT)) == ANSWER
    assert "model.tools_completed messages=2" in caplog.text


def test_rag_context_and_answer_are_not_logged(monkeypatch, caplog):
    from bot import lms

    collection = Mock()
    collection.query.return_value = {
        "documents": [[OUTPUT]],
        "metadatas": [[{"source_url": URL, "title": PROMPT}]],
        "distances": [[0.1]],
    }
    monkeypatch.setattr(lms, "rag_builder", lms.RAGContextBuilder(collection, AsyncMock(return_value=[])))
    monkeypatch.setattr(lms, "_model", Mock())
    respond = AsyncMock(return_value={"content": ANSWER})
    monkeypatch.setattr(lms, "wrap_model", respond)
    assert asyncio.run(lms.search_with_tool(PROMPT, None)) == ANSWER
    assert URL in respond.await_args.args[1]
    assert "1 documents" in caplog.text


def test_tool_failure_does_not_log_exception_chain(monkeypatch, caplog):
    from bot import lms
    from bot.workers import process_response_worker as worker

    model = Mock()
    model.act.side_effect = RuntimeError("ValidationError " + OUTPUT)
    monkeypatch.setattr(lms, "_model", model)
    monkeypatch.setattr(worker, "uses_tools", lambda _: True)
    publish = AsyncMock()
    monkeypatch.setattr(worker, "_publish_result", publish)
    queue = SimpleNamespace(name="response_queue", redis=SimpleNamespace(exists=AsyncMock(return_value=False)))
    bot = SimpleNamespace(llm=SimpleNamespace(get_response=AsyncMock(return_value=ANSWER)))
    raw = '{"message":"' + PROMPT + '","unique_id":"abc"}'
    asyncio.run(worker._answer_request(queue, raw, "response", bot))
    assert publish.await_args.args[3] == ANSWER
    assert "response_worker.tool_path_failed" in caplog.text
    assert "error=LLMConfigError" in caplog.text


def test_http_model_errors_skip_response_body(monkeypatch, caplog):
    session = MagicMock()
    session.__aenter__.return_value = session
    response = session.post.return_value.__aenter__.return_value
    response.status = 502
    response.text = AsyncMock(return_value=f"{PROMPT} {ANSWER}")
    monkeypatch.setattr(utilities.aiohttp, "ClientSession", Mock(return_value=session))
    monkeypatch.setattr(utilities.asyncio, "sleep", AsyncMock())
    model = utilities.LLMClient("token", "workspace")
    with pytest.raises(utilities.LLMRequestError):
        asyncio.run(model.get_response(PROMPT))
    assert asyncio.run(model.get_summarizer_response(PROMPT)) == ""
    response.text.assert_not_called()
    assert "status=502" in caplog.text
