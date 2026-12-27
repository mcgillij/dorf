import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

from discord.ext import commands

from bot import insulter
from bot.insulter import Insulter


def make_context(*, author_id=42, mention="<@42>"):
    return SimpleNamespace(
        author=SimpleNamespace(id=author_id, mention=mention),
        send=AsyncMock(),
    )


def run_command(ctx, target=""):
    cog = object.__new__(Insulter)
    asyncio.run(Insulter.insult.callback(cog, ctx, target=target))


def sent_text(ctx):
    return "\n".join(call.args[0] for call in ctx.send.await_args_list)


def test_command_name_aliases_and_cooldown():
    command = Insulter.insult
    assert command.name == "insult"
    assert command.aliases == ["burn"]
    cooldown = command._buckets._cooldown
    assert cooldown.rate == 3
    assert cooldown.per == 30.0
    assert command._buckets._type is commands.BucketType.user
    assert command.help


def test_insult_without_target(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(insulter, "qa_insult", AsyncMock(return_value="Your tests are flaky."))
    ctx = make_context()
    run_command(ctx)
    ctx.send.assert_awaited_once_with("<@42>: Your tests are flaky.")
    assert "Your tests are flaky." not in caplog.text


def test_insult_with_target(monkeypatch):
    monkeypatch.setattr(insulter, "qa_insult", AsyncMock(return_value="QA called."))
    ctx = make_context()
    run_command(ctx, target="QA team")
    ctx.send.assert_awaited_once_with("<@42> → QA team: QA called.")


def test_insult_escapes_mentions(monkeypatch):
    monkeypatch.setattr(insulter, "qa_insult", AsyncMock(return_value="Burn @everyone"))
    ctx = make_context()
    run_command(ctx, target="@everyone @here <@123456789012345678>")
    text = sent_text(ctx)
    assert "@everyone" not in text
    assert "@here" not in text
    assert "<@123456789012345678>" not in text
    assert "\u200b" in text


def test_insult_caps_target_length(monkeypatch):
    monkeypatch.setattr(insulter, "qa_insult", AsyncMock(return_value="Burn"))
    ctx = make_context()
    run_command(ctx, target="x" * 150)
    text = sent_text(ctx)
    assert "x" * 100 in text
    assert "x" * 101 not in text


def test_insult_chunks_long_response(monkeypatch):
    monkeypatch.setattr(insulter, "qa_insult", AsyncMock(return_value="z" * 4500))
    ctx = make_context()
    run_command(ctx)
    chunks = [call.args[0] for call in ctx.send.await_args_list]
    assert len(chunks) > 1
    assert all(len(chunk) <= 2000 for chunk in chunks)
    assert "".join(chunks) == "<@42>: " + "z" * 4500


def test_insult_model_error_hides_details_and_logs_type(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    mark_t = "private-target-marker"
    mark_o = "private-model-output-marker"
    monkeypatch.setattr(
        insulter,
        "qa_insult",
        AsyncMock(side_effect=RuntimeError(f"{mark_t} {mark_o}")),
    )
    ctx = make_context()
    run_command(ctx, target=mark_t)
    ctx.send.assert_awaited_once()
    assert "Try again later" in ctx.send.await_args.args[0]
    assert mark_t not in ctx.send.await_args.args[0]
    assert mark_o not in ctx.send.await_args.args[0]
    assert "insult.failed error=RuntimeError" in caplog.text
    assert mark_t not in caplog.text
    assert mark_o not in caplog.text
    assert not any(record.exc_info for record in caplog.records)


def test_insult_empty_response_handled(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    mark_t = "private-target-marker"
    monkeypatch.setattr(insulter, "qa_insult", AsyncMock(return_value="   \n"))
    ctx = make_context()
    run_command(ctx, target=mark_t)
    ctx.send.assert_awaited_once()
    assert "Try again later" in ctx.send.await_args.args[0]
    assert "insult.empty_response" in caplog.text
    assert mark_t not in caplog.text
