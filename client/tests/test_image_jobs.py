import asyncio
import json
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from bot import image_jobs, sdcog


def make_png(size=(4, 4)):
    buf = BytesIO()
    Image.new("RGB", size).save(buf, format="PNG")
    return buf.getvalue()


class TypingContext:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


def make_ctx(*, guild=None, user_id=42, channel_id=99, message_id=7, content=""):
    send = AsyncMock()
    return SimpleNamespace(
        guild=guild,
        author=SimpleNamespace(id=user_id, bot=False),
        channel=SimpleNamespace(id=channel_id, send=send),
        message=SimpleNamespace(id=message_id, content=content, attachments=[]),
        send=send,
        typing=TypingContext,
        prefix="!",
    )


def test_parse_image_command_options_and_validation():
    prompt, options = image_jobs.parse_image_command(
        'a cozy cabin --seed 42 --size 768x512 --negative "blurry, low quality"'
    )
    assert prompt == "a cozy cabin"
    assert options.seed == 42
    assert options.size == (768, 512)
    assert options.negative == "blurry, low quality"

    prompt, options = image_jobs.parse_image_command(
        "robot --seed=7 --size=640X480 --negative=text"
    )
    assert prompt == "robot"
    assert options.seed == 7
    assert options.size == (640, 480)
    assert options.negative == "text"

    for raw, message in (
        ("", "Give a prompt"),
        ("only --seed", "--seed needs a value"),
        ("cat --seed -1", "--seed must be between"),
        ("cat --seed nope", "--seed must be a whole number"),
        ("cat --size 10x10", "--size must be between"),
        ("cat --size 513x512", "multiples of 8"),
        ("cat --size huge", "--size must look like"),
        ("cat --negative", "--negative needs a value"),
        ("cat --unknown 1", "Unknown option"),
    ):
        with pytest.raises(ValueError, match=message):
            image_jobs.parse_image_command(raw)


def test_apply_image_options_updates_workflow():
    workflow = {
        "3": {"inputs": {"seed": 1}},
        "5": {"inputs": {"width": 512, "height": 512}},
        "7": {"inputs": {"text": "old"}},
    }
    options = image_jobs.ImageOptions(
        seed=99, width=768, height=512, negative="bad hands"
    )
    image_jobs.apply_image_options(workflow, options)
    assert workflow["3"]["inputs"]["seed"] == 99
    assert workflow["5"]["inputs"]["width"] == 768
    assert workflow["5"]["inputs"]["height"] == 512
    assert workflow["7"]["inputs"]["text"] == "bad hands"


def test_permissions_preserve_dm_only_default(monkeypatch):
    monkeypatch.delenv("IMAGE_ALLOW_GUILD", raising=False)
    monkeypatch.delenv("IMAGE_ALLOW_DM", raising=False)
    assert image_jobs.image_location_error(in_guild=False) is None
    assert "only be used in DMs" in image_jobs.image_location_error(in_guild=True)
    monkeypatch.setenv("IMAGE_ALLOW_GUILD", "true")
    assert image_jobs.image_location_error(in_guild=True) is None
    monkeypatch.setenv("IMAGE_ALLOW_DM", "false")
    assert "disabled in direct messages" in image_jobs.image_location_error(
        in_guild=False
    )


def test_job_metadata_position_eta_cancel_history_and_restart(monkeypatch):
    monkeypatch.setenv("IMAGE_ETA_DEFAULT_S", "10")
    monkeypatch.setenv("IMAGE_ETA_MIN_S", "5")
    monkeypatch.setenv("IMAGE_ETA_MAX_S", "100")
    monkeypatch.setenv("IMAGE_QUOTA_PER_HOUR", "10")
    monkeypatch.setenv("IMAGE_QUOTA_PER_DAY", "20")
    store = image_jobs.ImageJobStore(image_jobs.redis_client)
    first = store.admit_job(
        user_id=1,
        guild_id=10,
        channel_id=20,
        task_type="img",
        prompt="first prompt",
        options=image_jobs.ImageOptions(seed=5, width=512, height=512, negative="bad"),
        now=1000.0,
    )
    second = store.admit_job(
        user_id=2, task_type="spork", prompt="second", now=1001.0
    )
    assert first["admitted"] and second["admitted"]
    assert first["job_id"] == "img-1"
    assert first["position"] == 1 and second["position"] == 2
    assert 5 <= first["eta_seconds"] <= 100
    assert second["eta_seconds"] >= first["eta_seconds"]
    assert 5 <= second["eta_seconds"] <= 100
    assert store.get_job("img-1")["prompt"] == "first prompt"
    assert store.get_job("img-1")["options"]["seed"] == 5

    restarted = image_jobs.ImageJobStore(image_jobs.redis_client)
    status = restarted.job_status("img-1", now=1002.0)
    assert status["status"] == "queued"
    assert status["position"] == 1
    assert status["queue_depth"] == 2

    started = restarted.start_job("img-1", now=1003.0)
    assert started["status"] == "processing"
    assert restarted.job_status("img-1")["position"] == 0
    assert restarted.job_status("img-2")["position"] == 1

    completed = restarted.complete_job("img-1", output_count=2, now=1063.0)
    assert completed["status"] == "completed"
    assert completed["duration_ms"] == 60000.0
    assert completed["output_count"] == 2
    history = restarted.get_history(1)
    assert history[0]["job_id"] == "img-1"
    assert history[0]["status"] == "completed"
    assert history[0]["options"]["seed"] == 5
    assert 0 < image_jobs.redis_client.ttl("image_job_history:1") <= 86400

    assert restarted.cancel_job("img-1", user_id=1)["status"] == "finished"
    assert restarted.cancel_job("img-2", user_id=1)["status"] == "forbidden"
    assert restarted.cancel_job("img-2", user_id=2)["status"] == "cancelled"
    assert restarted.job_status("img-2")["status"] == "cancelled"
    assert restarted.get_history(2)[0]["status"] == "cancelled"
    assert restarted.cancel_job("img-2", user_id=2)["status"] == "already_cancelled"

    third = restarted.admit_job(user_id=2, task_type="img", prompt="three", now=1100.0)
    restarted.start_job(third["job_id"], now=1100.0)
    assert restarted.cancel_job(third["job_id"], user_id=2, now=1101.0)["status"] == "cancelling"
    assert restarted.is_cancel_requested(third["job_id"]) is True
    finalised = restarted.finalize_cancelled(third["job_id"], now=1102.0)
    assert finalised["status"] == "cancelled"
    assert restarted.get_history(2)[0]["job_id"] == third["job_id"]
    assert restarted.get_history(2)[0]["status"] == "cancelled"
    assert restarted.job_status("img-1")["hour_limit"] == 10


def test_quota_is_env_configurable_persistent_and_per_user(monkeypatch):
    monkeypatch.setenv("IMAGE_QUOTA_PER_HOUR", "2")
    monkeypatch.setenv("IMAGE_QUOTA_PER_DAY", "3")
    monkeypatch.setenv("IMAGE_QUEUE_MAX", "20")
    store = image_jobs.ImageJobStore(image_jobs.redis_client)
    now = 7200.0
    assert store.admit_job(user_id=10, task_type="img", prompt="a", now=now)["admitted"]
    assert store.admit_job(user_id=10, task_type="img", prompt="b", now=now + 1)["admitted"]
    blocked = store.admit_job(user_id=10, task_type="img", prompt="c", now=now + 2)
    assert blocked["admitted"] is False
    assert blocked["reason"] == "quota"
    assert "quota reached" in blocked["message"]
    # A new store instance (restart) sees the persistent Redis counters.
    restarted = image_jobs.ImageJobStore(image_jobs.redis_client)
    assert restarted.admit_job(user_id=10, task_type="img", prompt="d", now=now + 3)["reason"] == "quota"
    assert restarted.admit_job(user_id=11, task_type="img", prompt="other", now=now + 3)["admitted"]
    # Next hour bucket resets.
    assert restarted.admit_job(user_id=10, task_type="img", prompt="e", now=now + 3600)["admitted"]
    usage = restarted.quota_usage(10, now=now + 3600)
    assert usage["hour_used"] == 1
    assert usage["hour_limit"] == 2


def test_history_is_bounded_by_max_and_ttl(monkeypatch):
    monkeypatch.setenv("IMAGE_HISTORY_MAX", "2")
    monkeypatch.setenv("IMAGE_HISTORY_TTL_S", "123")
    monkeypatch.setenv("IMAGE_QUOTA_PER_HOUR", "0")
    monkeypatch.setenv("IMAGE_QUOTA_PER_DAY", "0")
    store = image_jobs.ImageJobStore(image_jobs.redis_client)
    for index in range(3):
        admitted = store.admit_job(
            user_id=5, task_type="img", prompt=f"job {index}", now=1000.0 + index
        )
        store.complete_job(admitted["job_id"], now=1001.0 + index)
    history = store.get_history(5)
    assert [entry["job_id"] for entry in history] == ["img-3", "img-2"]
    assert 0 < image_jobs.redis_client.ttl("image_job_history:5") <= 123


def test_img_command_stores_options_and_reports_job(monkeypatch):
    monkeypatch.setattr(sdcog, "_missing_image_assets", lambda *_: [])
    monkeypatch.setenv("IMAGE_QUOTA_PER_HOUR", "10")
    monkeypatch.setenv("IMAGE_QUOTA_PER_DAY", "20")
    async def scenario():
        cog = sdcog.ImageGen(SimpleNamespace(get_cog=lambda _: None))
        cog.process_image_request = AsyncMock(return_value=True)
        ctx = make_ctx(content="!img a cat --seed 12 --size 512x768 --negative bad")
        try:
            await cog.generate_img_image.callback(
                cog, ctx, args="a cat --seed 12 --size 512x768 --negative bad"
            )
            await asyncio.wait_for(cog.unified_queue.join(), timeout=2)
        finally:
            await cog.cog_unload()
        text = ctx.send.await_args_list[0].args[0]
        assert "Queued image job `img-1`" in text
        assert "position 1" in text and "ETA" in text
        assert "!img cancel img-1" in text
        status = cog.job_store.job_status("img-1")
        assert status["status"] == "completed"
        assert status["options"]["seed"] == 12
        assert status["options"]["width"] == 512
        assert status["options"]["height"] == 768
        assert status["options"]["negative"] == "bad"
        assert cog.process_image_request.await_args.kwargs["options"].seed == 12

    asyncio.run(scenario())


def test_process_image_request_applies_img_options_and_emits_image_metric(monkeypatch):
    monkeypatch.setenv("IMAGE_QUOTA_PER_HOUR", "0")
    monkeypatch.setenv("IMAGE_QUOTA_PER_DAY", "0")
    workflow = {
        "3": {"inputs": {"seed": 1, "steps": 20, "cfg": 5, "sampler_name": "euler"}},
        "4": {"inputs": {}},
        "5": {"inputs": {"width": 512, "height": 512}},
        "6": {"inputs": {"text": ""}},
        "7": {"inputs": {"text": "old negative"}},
    }
    monkeypatch.setattr(sdcog, "_read_json", lambda _: json.loads(json.dumps(workflow)))
    monkeypatch.setattr(
        sdcog,
        "get_random_checkpoints",
        lambda: {"ckpt.safetensors": {"steps": [20, 20], "cfg": [5, 5], "samplers": ["euler"]}},
    )

    async def scenario():
        cog = sdcog.ImageGen(SimpleNamespace(get_cog=lambda _: None))
        cog.get_images = AsyncMock(return_value={"node": [make_png()]})
        ctx = make_ctx()
        try:
            await cog.process_image_request(
                ctx,
                "a cat",
                options=image_jobs.ImageOptions(
                    seed=123, width=768, height=512, negative="bad hands"
                ),
                task_type="img",
            )
            sent_workflow = cog.get_images.await_args.args[0]
            assert sent_workflow["3"]["inputs"]["seed"] == 123
            assert sent_workflow["5"]["inputs"]["width"] == 768
            assert sent_workflow["5"]["inputs"]["height"] == 512
            assert sent_workflow["7"]["inputs"]["text"] == "bad hands"
            assert any("file" in call.kwargs for call in ctx.send.await_args_list)
            from bot import metrics
            from bot.db import open_db
            from contextlib import closing
            await sdcog._record_image_metric(
                "img", outcome="success", duration_ms=12, guild_id=1
            )
            with closing(open_db(metrics.METRICS_DB)) as conn:
                rows = conn.execute(
                    "SELECT kind, name, outcome, duration_ms FROM metric_events"
                ).fetchall()
            assert ("image", "img", "success", 12.0) in rows
        finally:
            await cog.cog_unload()

    asyncio.run(scenario())


def test_img_permissions_guild_default_and_env_override(monkeypatch):
    monkeypatch.delenv("IMAGE_ALLOW_GUILD", raising=False)
    monkeypatch.delenv("IMAGE_ALLOW_DM", raising=False)
    async def scenario():
        cog = sdcog.ImageGen(SimpleNamespace(get_cog=lambda _: None))
        try:
            guild_ctx = make_ctx(guild=SimpleNamespace(id=55))
            await cog.generate_img_image.callback(cog, guild_ctx, args="a cat")
            assert "only be used in DMs" in guild_ctx.send.await_args.args[0]
            monkeypatch.setenv("IMAGE_ALLOW_GUILD", "true")
            guild_ctx2 = make_ctx(guild=SimpleNamespace(id=55))
            cog.process_image_request = AsyncMock(return_value=True)
            await cog.generate_img_image.callback(cog, guild_ctx2, args="a cat")
            assert "Queued image job" in guild_ctx2.send.await_args_list[0].args[0]
            await asyncio.wait_for(cog.unified_queue.join(), timeout=2)
            monkeypatch.setenv("IMAGE_ALLOW_DM", "false")
            dm_ctx = make_ctx()
            await cog.generate_img_image.callback(cog, dm_ctx, args="a cat")
            assert "disabled in direct messages" in dm_ctx.send.await_args.args[0]
        finally:
            await cog.cog_unload()

    asyncio.run(scenario())


def test_cancelled_queued_job_skips_generation_and_history_tracks_failures(monkeypatch):
    monkeypatch.setenv("IMAGE_QUOTA_PER_HOUR", "0")
    monkeypatch.setenv("IMAGE_QUOTA_PER_DAY", "0")
    monkeypatch.setattr(sdcog, "_missing_image_assets", lambda *_: [])

    async def scenario():
        cog = sdcog.ImageGen(SimpleNamespace(get_cog=lambda _: None))
        cog.process_image_request = AsyncMock(return_value=True)
        ctx = make_ctx()
        try:
            admitted = cog.job_store.admit_job(
                user_id=42, task_type="img", prompt="cancelled", now=1.0
            )
            cog.job_store.cancel_job(admitted["job_id"], user_id=42, now=2.0)
            cog.unified_queue.put_nowait(
                ("img", {"ctx": ctx, "prompt": "cancelled", "job_id": admitted["job_id"]})
            )
            await asyncio.wait_for(cog.unified_queue.join(), timeout=2)
            cog.process_image_request.assert_not_awaited()
            assert cog.job_store.get_job(admitted["job_id"])["status"] == "cancelled"

            failed = cog.job_store.admit_job(
                user_id=42, task_type="img", prompt="fail", now=3.0
            )
            cog.process_image_request = AsyncMock(return_value=False)
            cog.unified_queue.put_nowait(
                ("img", {"ctx": ctx, "prompt": "fail", "job_id": failed["job_id"]})
            )
            await asyncio.wait_for(cog.unified_queue.join(), timeout=2)
            assert cog.job_store.get_job(failed["job_id"])["status"] == "failed"
            history = cog.job_store.get_history(42)
            assert history[0]["job_id"] == failed["job_id"]
            assert history[0]["status"] == "failed"
        finally:
            await cog.cog_unload()

    asyncio.run(scenario())


def test_cancel_status_and_history_commands(monkeypatch):
    monkeypatch.setenv("IMAGE_QUOTA_PER_HOUR", "0")
    monkeypatch.setenv("IMAGE_QUOTA_PER_DAY", "0")

    async def scenario():
        cog = sdcog.ImageGen(SimpleNamespace(get_cog=lambda _: None))
        try:
            admitted = cog.job_store.admit_job(
                user_id=42, task_type="img", prompt="manual job", now=1.0
            )
            ctx = make_ctx(user_id=42)
            await cog.generate_img_image.callback(cog, ctx, args="status img-1")
            status_text = ctx.send.await_args.args[0]
            assert "img-1" in status_text and "Queued" not in status_text or "queued" in status_text
            assert "manual job" in status_text
            other = make_ctx(user_id=7)
            await cog.generate_img_image.callback(cog, other, args="cancel img-1")
            assert "only cancel your own" in other.send.await_args.args[0]
            await cog.generate_img_image.callback(cog, ctx, args="cancel img-1")
            assert "Cancelled image job `img-1`" in ctx.send.await_args.args[0]
            await cog.generate_img_image.callback(cog, ctx, args="history")
            assert "Recent image jobs" in ctx.send.await_args.args[0]
            assert "img-1" in ctx.send.await_args.args[0]
            await cog.generate_img_image.callback(cog, ctx, args="cancel missing")
            assert "Unknown or expired" in ctx.send.await_args.args[0]
            assert admitted["job_id"] == "img-1"
        finally:
            await cog.cog_unload()

    asyncio.run(scenario())


def test_retry_button_view_checks_invoker_and_calls_callback():
    async def scenario():
        retried = AsyncMock()
        view = sdcog.RetryImageView(42, retried)
        outsider = SimpleNamespace(
            user=SimpleNamespace(id=7),
            response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
        )
        assert await view.interaction_check(outsider) is False
        outsider.response.send_message.assert_awaited_once()
        owner = SimpleNamespace(
            user=SimpleNamespace(id=42),
            response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
        )
        assert await view.interaction_check(owner) is True
        await view.retry_button.callback(owner)
        assert retried.await_count == 1
        owner.response.defer.assert_awaited_once()

    asyncio.run(scenario())


def test_generated_result_includes_retry_view_and_retry_emoji_works(monkeypatch):
    monkeypatch.setattr(sdcog, "_read_json", lambda _: {
        "2": {"inputs": {}},
        "3": {"inputs": {}},
        "5": {"inputs": {}},
    })

    async def scenario():
        cog = sdcog.ImageGen(SimpleNamespace(get_cog=lambda _: None))
        cog.get_images = AsyncMock(return_value={"node": [make_png()]})
        try:
            callback = AsyncMock()
            view = sdcog.RetryImageView(42, callback)
            message = SimpleNamespace(
                id=7,
                channel=SimpleNamespace(send=AsyncMock()),
                content="!spork cat",
            )
            result = await cog.generate_and_send_images(
                "input.png", message, user_prompt="cat", view=view
            )
            assert result is True
            assert any(
                call.kwargs.get("view") is view
                for call in message.channel.send.await_args_list
            )

            ctx = make_ctx(content="!img a cat --seed 5")
            cog.bot = SimpleNamespace(get_context=AsyncMock(return_value=ctx))
            cog.generate_img_image = AsyncMock()
            reaction = SimpleNamespace(
                emoji=cog.retry_emoji,
                message=SimpleNamespace(
                    id=7, content="!img a cat --seed 5", attachments=[]
                ),
            )
            user = SimpleNamespace(bot=False, id=42)
            await cog.on_reaction_add(reaction, user)
            cog.generate_img_image.assert_awaited_once_with(
                ctx, args="a cat --seed 5"
            )
        finally:
            await cog.cog_unload()

    asyncio.run(scenario())
