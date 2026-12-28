import asyncio
import json
import logging
import os
import random
import tempfile
import time
import urllib.parse
import urllib.request
import uuid
from contextlib import closing
from io import BytesIO
from pathlib import Path
from typing import Dict, List

import aiohttp
import discord
import websockets
from discord.ext import commands
from PIL import Image

from bot import image_jobs
from bot.config import AvatarState
from bot.constants import SPACK_DIR
from bot.redis_client import redis_client
from bot.statemanager import avatar_activity
from bot.utilities import get_random_image_path

# Attachments must be written to the input directory used by ComfyUI.
COMFY_INPUT_DIR = Path(os.getenv("COMFY_INPUT_DIR") or Path.home() / "ComfyUI/input").expanduser()

WAIFU_PROMPTS = "waifu_prompts.json"
_cached_prompts = ""
QUALITY_PROMPT_SUFFIX = [", embedding:lazypos, lazypos"]
MAX_IMAGE_HEIGHT = 1024


CHECKPOINTS_FILE = "checkpoints.json"
TEXT_WORKFLOW = "war_waifus.json"
ATTACHMENT_WORKFLOW = "input_spack.json"
CHARACTER_PROMPTS = {
    name: f"dndchars/{name}.json" for name in ("alvys", "iancan", "crumb", "halberd", "yara")
}

logger = logging.getLogger(__name__)


class ImageJobCancelled(RuntimeError):
    """Raised when a queued image job was cancelled before delivery."""


class RetryImageView(discord.ui.View):
    """Retry button attached to generated results; restricted to the requester."""

    def __init__(self, invoker_id, callback, *, timeout: float = 900):
        super().__init__(timeout=timeout)
        self.invoker_id = invoker_id
        self._callback = callback
        self._busy = False
        self.message = None

    async def interaction_check(self, interaction):
        if self.invoker_id is None:
            return True
        user_id = getattr(getattr(interaction, "user", None), "id", None)
        if user_id is not None and user_id != self.invoker_id:
            response = getattr(interaction, "response", None)
            send_message = getattr(response, "send_message", None)
            if callable(send_message):
                await send_message(
                    "Only the person who requested this image can retry it.",
                    ephemeral=True,
                )
            return False
        return True

    @discord.ui.button(label="Retry", emoji="🔄", style=discord.ButtonStyle.secondary)
    async def retry_button(self, interaction, button):
        if self._busy:
            return
        self._busy = True
        try:
            response = getattr(interaction, "response", None)
            defer = getattr(response, "defer", None)
            if callable(defer):
                try:
                    await defer()
                except Exception:
                    pass
            await self._callback(interaction)
        except Exception as exc:
            logger.error("image.retry_failed error=%s", type(exc).__name__)
            response = getattr(interaction, "response", None)
            send_message = getattr(response, "send_message", None)
            if callable(send_message):
                try:
                    await send_message(
                        "Could not retry that image request. Please try again.",
                        ephemeral=True,
                    )
                except Exception:
                    pass
        finally:
            self._busy = False

    async def on_timeout(self):
        for child in self.children:
            child.disabled = True
        if self.message is not None:
            edit = getattr(self.message, "edit", None)
            if callable(edit):
                try:
                    await edit(view=self)
                except Exception:
                    pass
        self.stop()


async def _record_image_metric(
    task_type,
    *,
    outcome,
    duration_ms,
    user_id=None,
    guild_id=None,
    channel_id=None,
    error_type=None,
):
    try:
        from bot import metrics as metrics_store

        await metrics_store.record_event_async(
            "image",
            task_type if isinstance(task_type, str) and task_type else "job",
            outcome=outcome,
            duration_ms=duration_ms,
            user_id=user_id,
            guild_id=guild_id,
            channel_id=channel_id,
            source="discord",
            error_type=error_type,
        )
    except Exception as exc:
        logger.debug("image.metric_failed error=%s", type(exc).__name__)


def _verify_image(data):
    with Image.open(BytesIO(data)) as image:
        image.verify()


async def _upload_images(send, images, *, view=None):
    if not any(images.values()):
        raise RuntimeError("ComfyUI returned no output images")
    batches = [
        [(node_id, index, data) for index, data in enumerate(batch)]
        for node_id, batch in images.items()
        if batch
    ]
    flat = [item for batch in batches for item in batch]
    total = len(flat)
    sent = 0
    for node_id, index, data in flat:
        sent += 1
        with closing(discord.File(BytesIO(data), filename="output.png")) as file:
            kwargs = {"file": file}
            if view is not None and sent == total:
                kwargs["view"] = view
            await send(**kwargs)


def _read_json(path):
    with open(path, "r") as f:
        return json.load(f)


def _missing_image_assets(task_type, data) -> list[str]:
    if task_type in ("spack", "spork", "dnd", "img"):
        files = [TEXT_WORKFLOW, CHECKPOINTS_FILE]
        if task_type == "spack":
            files.append(WAIFU_PROMPTS)
        elif task_type == "dnd":
            files.append(CHARACTER_PROMPTS[data["character"].lower()])
        return [name for name in files if not Path(name).is_file()]

    files = [ATTACHMENT_WORKFLOW]
    if task_type == "reaction" and not data["photo"]:
        files.append(WAIFU_PROMPTS)
    missing = [name for name in files if not Path(name).is_file()]
    if not COMFY_INPUT_DIR.is_dir() or not os.access(COMFY_INPUT_DIR, os.W_OK):
        missing.append("a writable COMFY_INPUT_DIR")
    return missing


def _prefix_for(ctx, message=None) -> str:
    prefix = getattr(ctx, "prefix", None)
    if prefix:
        return str(prefix)
    bot = getattr(ctx, "bot", None)
    command_prefix = getattr(bot, "command_prefix", None)
    if isinstance(command_prefix, str) and command_prefix:
        return command_prefix
    content = getattr(message, "content", "") or getattr(
        getattr(ctx, "message", None), "content", ""
    )
    if isinstance(content, str) and content[:1] in ("!", "#"):
        return content[0]
    return "!"


def _is_moderator(ctx) -> bool:
    author = getattr(ctx, "author", None)
    permissions = getattr(author, "guild_permissions", None)
    if permissions is None:
        return False
    return bool(
        getattr(permissions, "manage_messages", False)
        or getattr(permissions, "manage_guild", False)
    )


def _ctx_ids(ctx=None, message=None) -> dict:
    author = getattr(ctx, "author", None) or getattr(message, "author", None)
    guild = getattr(ctx, "guild", None) if ctx is not None else None
    if guild is None and message is not None:
        guild = getattr(message, "guild", None)
    channel = None
    if ctx is not None:
        channel = getattr(ctx, "channel", None)
    if channel is None and message is not None:
        channel = getattr(message, "channel", None)
    message_id = getattr(message, "id", None)
    if message_id is None and ctx is not None:
        message_id = getattr(getattr(ctx, "message", None), "id", None)
    return {
        "user_id": getattr(author, "id", None),
        "guild_id": getattr(guild, "id", None) if guild is not None else None,
        "channel_id": getattr(channel, "id", None) if channel is not None else None,
        "message_id": message_id,
    }


async def _submit_image_job(
    cog,
    ctx,
    task_type,
    data,
    *,
    prompt=None,
    options=None,
    message=None,
    ids=None,
) -> dict:
    """Admit into Redis metadata and the cog's single-consumer in-memory queue."""
    submitter = getattr(cog, "_submit_job", None)
    if callable(submitter):
        return await submitter(
            ctx,
            task_type,
            data,
            prompt=prompt,
            options=options,
            message=message,
            ids=ids,
        )
    # Lightweight test doubles may only expose unified_queue.
    try:
        cog.unified_queue.put_nowait((task_type, data))
        return {"admitted": True, "legacy": True}
    except asyncio.QueueFull:
        return {
            "admitted": False,
            "reason": "queue_full",
            "message": "The image queue is full, try again in a bit.",
        }


def _ack_text(result: dict, version: str, prefix: str) -> str:
    if result.get("legacy"):
        return version
    return f"{version}\n{image_jobs.format_admission(result, prefix=prefix)}"


class ImageGen(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        # Config-driven so this works on any machine (was hardcoded to
        # /home/j/ComfyUI + 127.0.0.1:8188).
        self.server_address = os.getenv("COMFYUI_HOST", "127.0.0.1:8188")
        self.client_id = str(uuid.uuid4())
        self.emoji = "🎨"
        self.photo_emoji = "📷"
        self.goblin_emoji = "👺"
        self.retry_emoji = "🔄"
        self.job_store = image_jobs.ImageJobStore(redis_client)
        # Bounded queue: cap pending image jobs so ComfyUI can't fall
        # hopelessly behind (use put_nowait + QueueFull at call sites).
        self.unified_queue = asyncio.Queue(maxsize=20)
        self.image_processing_task = asyncio.create_task(
            self.process_unified_queue()
        )

    async def cog_unload(self):
        # Without this, a cog reload spawns a second consumer draining the
        # same queue (double-sends, lost jobs).
        task = getattr(self, "image_processing_task", None)
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def _submit_job(
        self,
        ctx,
        task_type,
        data,
        *,
        prompt=None,
        options=None,
        message=None,
        ids=None,
    ) -> dict:
        if message is None and ctx is not None:
            message = getattr(ctx, "message", None)
        info = _ctx_ids(ctx, message)
        if ids:
            info.update({key: value for key, value in ids.items() if value is not None})
        store = getattr(self, "job_store", None)
        if store is None:
            store = image_jobs.ImageJobStore(redis_client)
            self.job_store = store
        try:
            result = await asyncio.to_thread(
                store.admit_job,
                user_id=info.get("user_id"),
                guild_id=info.get("guild_id"),
                channel_id=info.get("channel_id"),
                message_id=info.get("message_id"),
                task_type=task_type,
                prompt=prompt,
                options=options if isinstance(options, image_jobs.ImageOptions) else (
                    image_jobs.ImageOptions.from_dict(options) if options else None
                ),
            )
        except Exception as exc:
            logger.error("image.admission_failed error=%s", type(exc).__name__)
            return {
                "admitted": False,
                "reason": "unavailable",
                "message": "Could not queue the image request right now.",
            }
        if not result.get("admitted"):
            return result
        data["job_id"] = result["job_id"]
        if info.get("user_id") is not None:
            data.setdefault("user_id", info.get("user_id"))
        try:
            self.unified_queue.put_nowait((task_type, data))
        except asyncio.QueueFull:
            try:
                await asyncio.to_thread(store.cancel_job, result["job_id"], is_admin=True)
            except Exception:
                pass
            return {
                "admitted": False,
                "reason": "queue_full",
                "message": "The image queue is full, try again in a bit.",
            }
        return result

    async def process_unified_queue(self):
        logger.info("Processing unified queue...")
        while True:
            job = await self.unified_queue.get()
            try:
                await self._process_job(*job)
            except Exception as e:
                logger.error("image.processing_failed error=%s", type(e).__name__)
            finally:
                # Release the last Discord context and attachment while idle.
                del job
                self.unified_queue.task_done()

    async def _check_cancelled(self, job_id):
        if not job_id:
            return False
        store = getattr(self, "job_store", None)
        if store is None:
            return False
        try:
            return await asyncio.to_thread(store.is_cancel_requested, job_id)
        except Exception:
            return False

    def _retry_view(self, source, task_type, data):
        ids = _ctx_ids(None, source)
        invoker_id = ids.get("user_id")
        if invoker_id is None:
            ctx = getattr(source, "ctx", None)
            invoker_id = _ctx_ids(ctx).get("user_id")
        if invoker_id is None:
            return None

        async def retry(interaction):
            ctx = data.get("ctx")
            message = data.get("message") or getattr(ctx, "message", None) or source
            clean = {key: value for key, value in data.items() if key != "job_id"}
            clean.pop("user_id", None)
            retry_options = image_jobs.ImageOptions.from_dict(clean.get("options"))
            prompt = clean.get("prompt")
            result = await self._submit_job(
                ctx,
                task_type,
                clean,
                prompt=prompt,
                options=retry_options if clean.get("options") else None,
                message=message,
            )
            target = ctx.send if ctx is not None else message.channel.send
            if result.get("admitted"):
                await target(
                    _ack_text(
                        result,
                        "Your request has been added to the queue. Please wait...",
                        _prefix_for(ctx, message),
                    )
                )
            else:
                await target(str(result.get("message") or "Could not retry image request."))

        return RetryImageView(invoker_id, retry)

    async def _process_job(self, task_type, data):
        started = time.monotonic()
        ctx = data.get("ctx")
        message = data.get("message") or getattr(ctx, "message", None)
        request_id = getattr(message, "id", None)
        job_id = data.get("job_id")
        store = getattr(self, "job_store", None)
        ids = _ctx_ids(ctx, message)
        if data.get("user_id") is not None:
            ids["user_id"] = data.get("user_id")
        logger.info("image.dequeued task=%s request_id=%s job_id=%s", task_type, request_id, job_id)

        outcome = "failure"
        error_type = None
        try:
            if job_id and store is not None:
                job = await asyncio.to_thread(store.start_job, job_id)
                if job is None:
                    logger.info("image.job_missing job_id=%s", job_id)
                    outcome = "cancelled"
                    return
                if job.get("status") == "cancelled":
                    outcome = "cancelled"
                    return
                if job.get("cancel_requested"):
                    await asyncio.to_thread(store.finalize_cancelled, job_id)
                    logger.info("image.cancelled request_id=%s job_id=%s", request_id, job_id)
                    outcome = "cancelled"
                    return

            missing = _missing_image_assets(task_type, data)
            if missing:
                names = ", ".join(missing)
                logger.info("image.assets_missing request_id=%s missing=%s", request_id, names)
                if job_id and store is not None:
                    await asyncio.to_thread(store.fail_job, job_id, "missing_assets")
                if task_type == "spack" and Path(SPACK_DIR).is_dir():
                    await self.spack_old(ctx)
                    outcome = "success"
                else:
                    send = ctx.send if ctx is not None else message.channel.send
                    await send(f"Image generation needs {names}. Ask the bot operator to set up ComfyUI.")
                return

            view = self._retry_view(message or ctx, task_type, data)
            if await self._check_cancelled(job_id):
                raise ImageJobCancelled("cancelled")

            generation_ok = True
            async with avatar_activity(self.bot, AvatarState.DRAWING):
                if task_type == "spack":
                    if job_id or view is not None:
                        result = await self.process_image_request(
                            ctx, job_id=job_id, view=view
                        )
                    else:
                        result = await self.process_image_request(ctx)
                    if result is False:
                        generation_ok = False
                elif task_type == "spork":
                    if job_id or view is not None:
                        result = await self.process_image_request(
                            ctx, data["prompt"], job_id=job_id, view=view, task_type="spork"
                        )
                    else:
                        result = await self.process_image_request(ctx, data["prompt"])
                    if result is False:
                        generation_ok = False
                elif task_type == "img":
                    options = image_jobs.ImageOptions.from_dict(data.get("options"))
                    result = await self.process_image_request(
                        ctx,
                        data.get("prompt") or data.get("user_prompt"),
                        options=options,
                        job_id=job_id,
                        view=view,
                        task_type="img",
                    )
                    if result is False:
                        generation_ok = False
                elif task_type == "dnd":
                    if job_id or view is not None:
                        result = await self.process_dnd_image_request(
                            ctx, data["character"], job_id=job_id, view=view
                        )
                    else:
                        result = await self.process_dnd_image_request(ctx, data["character"])
                    if result is False:
                        generation_ok = False
                elif task_type in ("draw", "photo"):
                    # Read only jobs that passed queue admission and asset checks.
                    try:
                        image_data = await data["attachment"].read()
                    except Exception as e:
                        logger.error(
                            "image.download_failed request_id=%s error=%s", request_id, type(e).__name__
                        )
                        error_type = type(e).__name__
                        if job_id and store is not None:
                            await asyncio.to_thread(store.fail_job, job_id, error_type)
                        await ctx.send("Failed to download your image.")
                        return
                    logger.info("image.downloaded request_id=%s bytes=%d", request_id, len(image_data))
                    image = await asyncio.to_thread(process_image_data, image_data)
                    file_path, file_name = await asyncio.to_thread(save_image_to_input_dir, image)
                    try:
                        if await self._check_cancelled(job_id):
                            raise ImageJobCancelled("cancelled")
                        kwargs = {}
                        if job_id:
                            kwargs["job_id"] = job_id
                        if view is not None:
                            kwargs["view"] = view
                        result = await self.generate_and_send_images(
                            file_name,
                            message,
                            user_prompt=data["prompt"],
                            photo=task_type == "photo",
                            **kwargs,
                        )
                        if result is False:
                            generation_ok = False
                    finally:
                        cleanup_temp_input(file_path)
                elif task_type in ("reaction", "goblin"):
                    kwargs = {}
                    if job_id:
                        kwargs["job_id"] = job_id
                    if view is not None:
                        kwargs["view"] = view
                    result = await self.process_reaction(
                        data["attachment_url"],
                        message,
                        data["photo"],
                        goblin=task_type == "goblin",
                        **kwargs,
                    )
                    if result is False:
                        generation_ok = False
            if generation_ok and await self._check_cancelled(job_id):
                raise ImageJobCancelled("cancelled")
            if not generation_ok:
                error_type = "generation_failed"
                if job_id and store is not None:
                    await asyncio.to_thread(store.fail_job, job_id, error_type)
                outcome = "failure"
            else:
                if job_id and store is not None:
                    completed = await asyncio.to_thread(
                        store.complete_job, job_id, output_count=1
                    )
                    if completed and completed.get("status") == "cancelled":
                        outcome = "cancelled"
                    else:
                        outcome = "success"
                else:
                    outcome = "success"
        except ImageJobCancelled:
            logger.info("image.cancelled request_id=%s job_id=%s", request_id, job_id)
            if job_id and store is not None:
                await asyncio.to_thread(store.finalize_cancelled, job_id)
            outcome = "cancelled"
        except Exception as exc:
            logger.error("image.job_failed request_id=%s error=%s", request_id, type(exc).__name__)
            error_type = type(exc).__name__
            if job_id and store is not None:
                await asyncio.to_thread(store.fail_job, job_id, error_type or "generation_failed")
            send = ctx.send if ctx is not None else message.channel.send
            await send("Image processing failed. Please try again.")
        finally:
            duration_ms = (time.monotonic() - started) * 1000
            logger.info(
                "image.finished request_id=%s duration_ms=%.0f",
                request_id, duration_ms,
            )
            await _record_image_metric(
                task_type,
                outcome=outcome,
                duration_ms=duration_ms,
                user_id=ids.get("user_id"),
                guild_id=ids.get("guild_id"),
                channel_id=ids.get("channel_id"),
                error_type=error_type,
            )

    @commands.Cog.listener()
    async def on_reaction_add(self, reaction: discord.Reaction, user: discord.User):
        if user.bot:
            return  # Ignore bot reactions

        if str(reaction.emoji) not in [
            str(self.emoji),
            str(self.photo_emoji),
            str(self.retry_emoji),
            str(self.goblin_emoji),
        ]:
            return

        message = reaction.message

        if str(reaction.emoji) == str(self.retry_emoji):
            # Check if the message contains a previously run command
            if (
                message.content.startswith("!photo")
                or message.content.startswith("!draw")
                or message.content.startswith("!spork")
                or message.content.startswith("!img")
            ):
                logger.info("image.retry request_id=%s", message.id)
                # Extract the command and parameters
                command, *parameters = message.content.split(maxsplit=1)
                parameter = parameters[0] if parameters else ""

                # Re-trigger the appropriate command
                ctx = await self.bot.get_context(message)
                if command == "!photo":
                    await self.generate_photo_image(ctx, prompt=parameter)
                elif command == "!draw":
                    await self.generate_draw_image(ctx, prompt=parameter)
                elif command == "!spork":
                    await self.generate_image_request(ctx, parameter=parameter)
                elif command == "!img":
                    await self.generate_img_image(ctx, args=parameter)
            return

        if str(reaction.emoji) in [
            str(self.emoji),
            str(self.photo_emoji),
            str(self.goblin_emoji),
        ]:
            photo = reaction.emoji == self.photo_emoji
            if message.attachments:
                attachment_url = message.attachments[0].url
                if reaction.emoji == str(self.goblin_emoji):
                    task_type = "goblin"
                    log_ok = "Goblin request gone through"
                    log_full = "Image queue is full; dropping goblin request"
                else:
                    task_type = "reaction"
                    log_ok = "Reaction added to unified queue."
                    log_full = "Image queue is full; dropping reaction request"
                channel = getattr(message, "channel", None)
                result = await _submit_image_job(
                    self,
                    None,
                    task_type,
                    {
                        "attachment_url": attachment_url,
                        "message": message,
                        "photo": photo,
                        "user_id": getattr(user, "id", None),
                    },
                    ids={
                        "user_id": getattr(user, "id", None),
                        "guild_id": getattr(getattr(message, "guild", None), "id", None),
                        "channel_id": getattr(channel, "id", None),
                        "message_id": getattr(message, "id", None),
                    },
                )
                if result.get("admitted"):
                    logger.info("%s", log_ok)
                else:
                    logger.warning("%s", log_full)
                    if channel is not None:
                        await channel.send(
                            "The image queue is full, try again in a bit."
                        )

    async def process_reaction(
        self,
        attachment_url: str,
        message: discord.Message,
        photo: bool,
        goblin: bool = False,
        *,
        job_id=None,
        view=None,
    ):
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
            async with session.get(attachment_url) as response:
                if response.status != 200:
                    await message.channel.send("Failed to download the attached image.")
                    return False
                image_data = await response.read()
        logger.info("image.downloaded request_id=%s bytes=%d", message.id, len(image_data))

        image = await asyncio.to_thread(process_image_data, image_data)
        file_path, file_name = await asyncio.to_thread(save_image_to_input_dir, image)
        try:
            if await self._check_cancelled(job_id):
                raise ImageJobCancelled("cancelled")
            user_prompt = "Make the people in the images look like Orcs, green skin orc teeth, angry scowl" if goblin else None
            kwargs = {}
            if job_id:
                kwargs["job_id"] = job_id
            if view is not None:
                kwargs["view"] = view
            return await self.generate_and_send_images(
                file_name, message, user_prompt=user_prompt, photo=photo or goblin, **kwargs
            )
        finally:
            cleanup_temp_input(file_path)

    async def generate_and_send_images(
        self, file_name, message, user_prompt=None, photo=False, *, job_id=None, view=None
    ):
        try:
            prompt = await asyncio.to_thread(_read_json, ATTACHMENT_WORKFLOW)
            self.update_prompt(prompt, file_name, user_prompt, photo)

            if await self._check_cancelled(job_id):
                raise ImageJobCancelled("cancelled")
            images = await self.get_images(prompt)
            if await self._check_cancelled(job_id):
                raise ImageJobCancelled("cancelled")
            await _upload_images(message.channel.send, images, view=view)
            await message.channel.send("Done processing ...")
            return True
        except ImageJobCancelled:
            raise
        except Exception as e:
            logger.error("image.generation_failed error=%s", type(e).__name__)

            await message.channel.send("Image generation or upload failed. Please try again.")
            return False

    def update_prompt(self, prompt, file_name, user_prompt, photo):
        prompt["2"]["inputs"]["image"] = file_name
        prompt["5"]["inputs"].update(
            {
                "seed": generate_random_seed(),
                "steps": get_random_steps(),
                "cfg": get_random_cfg(),
                "sampler_name": get_random_sampler(),
            }
        )

        if user_prompt:
            base_text = f"{user_prompt},"
        elif photo:
            base_text = "Hot anime version of the people in the image"
        else:
            base_text = get_random_prompt()
        prompt["3"]["inputs"]["text"] = base_text + ",".join(QUALITY_PROMPT_SUFFIX)

        if photo:
            prompt["5"]["inputs"]["denoise"] = 0.4000000000000001

    async def queue_prompt(self, prompt):
        p = {"prompt": prompt, "client_id": self.client_id}
        data = json.dumps(p).encode("utf-8")
        timeout = aiohttp.ClientTimeout(total=30)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                f"http://{self.server_address}/prompt", data=data
            ) as response:
                body = await response.text()
                if response.status != 200:
                    raise RuntimeError(
                        f"ComfyUI /prompt failed: status={response.status}"
                    )
                return json.loads(body)

    async def get_image(self, filename, subfolder, folder_type):
        data = {"filename": filename, "subfolder": subfolder, "type": folder_type}
        url_values = urllib.parse.urlencode(data)
        url = f"http://{self.server_address}/view?{url_values}"

        async with aiohttp.ClientSession() as session:
            async with session.get(url) as response:
                if response.status != 200:
                    raise RuntimeError(f"ComfyUI /view failed: status={response.status}")
                data = await response.read()
                await asyncio.to_thread(_verify_image, data)
                return data

    async def get_history(self, prompt_id):
        timeout = aiohttp.ClientTimeout(total=30)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(
                f"http://{self.server_address}/history/{prompt_id}"
            ) as response:
                body = await response.text()
                if response.status != 200:
                    raise RuntimeError(
                        f"ComfyUI /history failed: status={response.status}"
                    )
                return json.loads(body)

    async def get_images(self, prompt):
        # Include connection, prompt submission, receive and downloads in
        # one budget so a silent socket cannot monopolize the queue.
        async with asyncio.timeout(float(os.getenv("COMFY_OVERALL_TIMEOUT_S", "900"))):
            return await self._receive_images(prompt)

    async def _receive_images(self, prompt):
        logger.info("Connecting to WebSocket server...")
        async with websockets.connect(
            f"ws://{self.server_address}/ws?clientId={self.client_id}",
            max_size=None,  # Disable client-side message size limit
        ) as ws:
            logger.info("Connected to WebSocket server.")

            prompt_id = (await self.queue_prompt(prompt)).get("prompt_id")
            if not prompt_id:
                logger.error("No prompt_id returned.")
                raise RuntimeError("No prompt_id returned")

            # Bounded waits: a wedged ComfyUI used to hang the sole queue
            # processor forever (no recv timeout at all).
            recv_timeout_s = float(os.getenv("COMFY_RECV_TIMEOUT_S", "300"))
            while True:
                out = await asyncio.wait_for(ws.recv(), timeout=recv_timeout_s)
                if not isinstance(out, str):
                    continue
                message = json.loads(out)
                if message.get("data", {}).get("prompt_id") != prompt_id:
                    continue
                event = message.get("type")
                if event == "execution_success":
                    break
                if event in ("execution_error", "execution_interrupted"):
                    raise RuntimeError(f"ComfyUI {event}")

            logger.info("Fetching history...")
            history = (await self.get_history(prompt_id)).get(prompt_id, {})
            output_images = {}
            for node_id, node_output in history.get("outputs", {}).items():
                if "images" in node_output:
                    images_output = []
                    for image in node_output["images"]:
                        img_data = await self.get_image(
                            image["filename"], image["subfolder"], image["type"]
                        )
                        images_output.append(img_data)
                    output_images[node_id] = images_output

            if not any(output_images.values()):
                raise RuntimeError("ComfyUI returned no output images")
            logger.info("image.generated count=%d", sum(map(len, output_images.values())))
            return output_images

    @commands.command(name="generate", aliases=["spack", "dnd", "spork"])
    @commands.cooldown(2, 60.0, commands.BucketType.user)
    async def generate_image_request(self, ctx, *, parameter: str = ""):
        """Generates Image based on, !spack, !dnd <character>:str, !spork <prompt>:str"""
        invoked_alias = ctx.invoked_with  # Get the alias or command name used
        prefix = _prefix_for(ctx)
        if invoked_alias == "dnd":
            if parameter.lower() not in CHARACTER_PROMPTS:
                await ctx.send(f"Character must be one of {', '.join(CHARACTER_PROMPTS)}.")
                return
            result = await _submit_image_job(
                self, ctx, "dnd", {"ctx": ctx, "character": parameter}
            )
            if not result.get("admitted"):
                await ctx.send(str(result.get("message") or "Could not queue image request."))
                return
            await ctx.send(
                _ack_text(
                    result,
                    "Your request has been added to the queue. Please wait...",
                    prefix,
                )
            )
        elif invoked_alias == "spork":
            location_error = image_jobs.image_location_error(
                in_guild=getattr(ctx, "guild", None) is not None,
                guild_id=getattr(getattr(ctx, "guild", None), "id", None),
            )
            if location_error:
                await ctx.send(location_error)
                return
            if parameter == "":
                await ctx.send("You must provide a prompt for the spork command.")
                return
            result = await _submit_image_job(
                self, ctx, "spork", {"ctx": ctx, "prompt": parameter}, prompt=parameter
            )
            if not result.get("admitted"):
                await ctx.send(str(result.get("message") or "Could not queue image request."))
                return
            await ctx.send(
                _ack_text(
                    result,
                    "Your request has been added to the queue. Please wait...",
                    prefix,
                )
            )
        else:  # Default to spack
            result = await _submit_image_job(
                self, ctx, "spack", {"ctx": ctx}, prompt=None
            )
            if not result.get("admitted"):
                await ctx.send(str(result.get("message") or "Could not queue image request."))
                return
            await ctx.send(
                _ack_text(
                    result,
                    "Your request has been added to the queue. Please wait...",
                    prefix,
                )
            )

    @commands.command(name="img")
    @commands.cooldown(2, 60.0, commands.BucketType.user)
    async def generate_img_image(self, ctx, *, args: str = ""):
        """Generate an image with options. Usage: !img <prompt> [--seed N] [--size WxH] [--negative "text"], !img status [id], !img history, !img cancel <id>"""
        raw = (args or "").strip()
        first, _, rest = raw.partition(" ")
        subcommand = first.lower()
        if subcommand == "cancel":
            await self._img_cancel(ctx, rest.strip())
            return
        if subcommand == "status":
            await self._img_status(ctx, rest.strip())
            return
        if subcommand == "history":
            await self._img_history(ctx)
            return
        if not raw:
            await ctx.send(
                "Usage: `!img <prompt>` with optional `--seed N`, `--size WxH`, "
                "`--negative \"text\"`; also `!img status [id]`, `!img history`, "
                "`!img cancel <id>`."
            )
            return
        location_error = image_jobs.image_location_error(
            in_guild=getattr(ctx, "guild", None) is not None,
            guild_id=getattr(getattr(ctx, "guild", None), "id", None),
        )
        if location_error:
            await ctx.send(location_error)
            return
        try:
            prompt, options = image_jobs.parse_image_command(raw)
        except ValueError as exc:
            await ctx.send(str(exc))
            return
        result = await _submit_image_job(
            self,
            ctx,
            "img",
            {"ctx": ctx, "prompt": prompt, "options": options.as_dict()},
            prompt=prompt,
            options=options,
        )
        if not result.get("admitted"):
            await ctx.send(str(result.get("message") or "Could not queue image request."))
            return
        await ctx.send(
            _ack_text(
                result,
                "Your request has been added to the queue. Please wait...",
                _prefix_for(ctx),
            )
        )

    async def _img_cancel(self, ctx, job_id):
        if not job_id:
            await ctx.send("Usage: `!img cancel <job_id>`")
            return
        store = getattr(self, "job_store", None)
        if store is None:
            store = image_jobs.ImageJobStore(redis_client)
            self.job_store = store
        try:
            result = await asyncio.to_thread(
                store.cancel_job,
                job_id,
                user_id=getattr(getattr(ctx, "author", None), "id", None),
                is_admin=_is_moderator(ctx),
            )
        except Exception as exc:
            logger.error("image.cancel_failed error=%s", type(exc).__name__)
            await ctx.send("Could not cancel that image job right now.")
            return
        status = result.get("status")
        if status == "cancelled":
            await ctx.send(f"Cancelled image job `{job_id}`.")
        elif status == "cancelling":
            await ctx.send(f"Cancellation requested for image job `{job_id}`.")
        elif status == "already_cancelled":
            await ctx.send(f"Image job `{job_id}` was already cancelled.")
        elif status == "finished":
            await ctx.send(f"Image job `{job_id}` already finished and cannot be cancelled.")
        elif status == "forbidden":
            await ctx.send("You can only cancel your own image jobs.")
        else:
            await ctx.send("Unknown or expired image job.")

    async def _img_status(self, ctx, job_id):
        store = getattr(self, "job_store", None)
        if store is None:
            store = image_jobs.ImageJobStore(redis_client)
            self.job_store = store
        author_id = getattr(getattr(ctx, "author", None), "id", None)
        if not job_id:
            history = await asyncio.to_thread(store.get_history, author_id, limit=1)
            if not history:
                await ctx.send("Usage: `!img status <job_id>` (no recent image jobs).")
                return
            job_id = history[0].get("job_id")
        try:
            status = await asyncio.to_thread(store.job_status, job_id)
        except Exception as exc:
            logger.error("image.status_failed error=%s", type(exc).__name__)
            await ctx.send("Could not load that image job right now.")
            return
        if not status:
            await ctx.send("Unknown or expired image job.")
            return
        owner = status.get("user_id")
        if (
            author_id is not None
            and owner is not None
            and int(owner) != int(author_id)
            and not _is_moderator(ctx)
        ):
            await ctx.send("You can only inspect your own image jobs.")
            return
        await ctx.send(image_jobs.format_status(status, prefix=_prefix_for(ctx)))

    async def _img_history(self, ctx):
        store = getattr(self, "job_store", None)
        if store is None:
            store = image_jobs.ImageJobStore(redis_client)
            self.job_store = store
        author_id = getattr(getattr(ctx, "author", None), "id", None)
        try:
            entries = await asyncio.to_thread(store.get_history, author_id, limit=10)
        except Exception as exc:
            logger.error("image.history_failed error=%s", type(exc).__name__)
            await ctx.send("Could not load image history right now.")
            return
        await ctx.send(image_jobs.format_history(entries))

    async def process_dnd_image_request(self, ctx, character, *, job_id=None, view=None):
        async with ctx.typing():
            character_prompt = CHARACTER_PROMPTS[character.lower()]
            try:
                dnd_char_prompt = await asyncio.to_thread(
                    get_character_prompt, character_prompt
                )

                prompt = await asyncio.to_thread(_read_json, TEXT_WORKFLOW)
                checkpoint = await asyncio.to_thread(get_random_checkpoints)
                ckpt_name, ckpt_data = next(iter(checkpoint.items()))

                prompt["4"]["inputs"]["ckpt_name"] = ckpt_name
                prompt["3"]["inputs"]["seed"] = generate_random_seed()
                prompt["3"]["inputs"]["steps"] = get_random_steps(
                    min(ckpt_data["steps"]), max(ckpt_data["steps"])
                )
                prompt["3"]["inputs"]["cfg"] = get_random_cfg(
                    min(ckpt_data["cfg"]), max(ckpt_data["cfg"])
                )
                prompt["3"]["inputs"]["sampler_name"] = get_random_sampler(
                    ckpt_data["samplers"]
                )
                prompt["6"]["inputs"]["text"] = dnd_char_prompt + ",".join(
                    QUALITY_PROMPT_SUFFIX
                )

                if await self._check_cancelled(job_id):
                    raise ImageJobCancelled("cancelled")
                images = await self.get_images(prompt)
                if await self._check_cancelled(job_id):
                    raise ImageJobCancelled("cancelled")
                await _upload_images(ctx.send, images, view=view)
                return True
            except ImageJobCancelled:
                raise
            except Exception as e:
                logger.error("image.generation_failed error=%s", type(e).__name__)

                await ctx.send("Image generation or upload failed. Please try again.")
                return False

    @commands.command(name="photo", aliases=["ph"])
    @commands.cooldown(2, 60.0, commands.BucketType.user)
    async def generate_photo_image(self, ctx, *, prompt: str):
        """Uses an attached image to generate a photo based on a user-provided prompt. format: !photo <prompt>:str (attached image)"""
        location_error = image_jobs.image_location_error(
            in_guild=getattr(ctx, "guild", None) is not None,
            guild_id=getattr(getattr(ctx, "guild", None), "id", None),
        )
        if location_error:
            await ctx.send(location_error)
            return
        if not ctx.message.attachments or not ctx.message:
            await ctx.send("Please attach an image to your message, and prompt")
            return

        attachment = ctx.message.attachments[0]
        if not attachment.filename.lower().endswith(("png", "jpg", "jpeg")):
            await ctx.send("Please attach a valid image file (PNG, JPG, or JPEG).")
            return

        try:
            result = await _submit_image_job(
                self,
                ctx,
                "photo",
                {"ctx": ctx, "attachment": attachment, "prompt": prompt},
                prompt=prompt,
            )
            if not result.get("admitted"):
                await ctx.send(str(result.get("message") or "The image queue is full, try again in a bit."))
                return
            await ctx.send(
                _ack_text(
                    result,
                    "Your request has been added to the queue. Please wait...",
                    _prefix_for(ctx),
                )
            )
        except Exception as e:
            logger.error("image.enqueue_failed error=%s", type(e).__name__)
            await ctx.send("Failed to add your request to the queue.")

    @commands.command(name="draw", aliases=["dr"])
    @commands.cooldown(2, 60.0, commands.BucketType.user)
    async def generate_draw_image(self, ctx, *, prompt: str):
        """Uses an attached image to generate a drawing based on a user-provided prompt. format: !draw <prompt>:str (attached image)"""
        location_error = image_jobs.image_location_error(
            in_guild=getattr(ctx, "guild", None) is not None,
            guild_id=getattr(getattr(ctx, "guild", None), "id", None),
        )
        if location_error:
            await ctx.send(location_error)
            return
        if not ctx.message.attachments or not ctx.message:
            await ctx.send("Please attach an image to your message, and prompt")
            return

        attachment = ctx.message.attachments[0]
        if not attachment.filename.lower().endswith(("png", "jpg", "jpeg")):
            await ctx.send("Please attach a valid image file (PNG, JPG, or JPEG).")
            return

        try:
            result = await _submit_image_job(
                self,
                ctx,
                "draw",
                {"ctx": ctx, "attachment": attachment, "prompt": prompt},
                prompt=prompt,
            )
            if not result.get("admitted"):
                await ctx.send(str(result.get("message") or "The image queue is full, try again in a bit."))
                return
            await ctx.send(
                _ack_text(
                    result,
                    "Your request has been added to the queue. Please wait...",
                    _prefix_for(ctx),
                )
            )
        except Exception as e:
            logger.error("image.enqueue_failed error=%s", type(e).__name__)
            await ctx.send("Failed to add your request to the queue.")

    async def process_image_request(
        self,
        ctx,
        user_prompt=None,
        *,
        options=None,
        job_id=None,
        view=None,
        task_type="spack",
    ):
        if isinstance(options, dict):
            options = image_jobs.ImageOptions.from_dict(options)
        async with ctx.typing():  # have derf look like he's typing
            try:
                prompt = await asyncio.to_thread(_read_json, TEXT_WORKFLOW)
                checkpoint = await asyncio.to_thread(get_random_checkpoints)
                ckpt_name, ckpt_data = next(iter(checkpoint.items()))
                prompt["4"]["inputs"]["ckpt_name"] = ckpt_name
                prompt["3"]["inputs"]["seed"] = (
                    options.seed
                    if options is not None and options.seed is not None
                    else generate_random_seed()
                )
                prompt["3"]["inputs"]["steps"] = get_random_steps(
                    min(ckpt_data["steps"]), max(ckpt_data["steps"])
                )
                prompt["3"]["inputs"]["cfg"] = get_random_cfg(
                    min(ckpt_data["cfg"]), max(ckpt_data["cfg"])
                )
                prompt["3"]["inputs"]["sampler_name"] = get_random_sampler(
                    ckpt_data["samplers"]
                )
                if user_prompt:
                    prompt["6"]["inputs"]["text"] = user_prompt + ",".join(
                        QUALITY_PROMPT_SUFFIX
                    )
                else:
                    random_prompt = await asyncio.to_thread(get_random_prompt)
                    prompt["6"]["inputs"]["text"] = random_prompt + ",".join(
                        QUALITY_PROMPT_SUFFIX
                    )
                if options is not None:
                    if options.size and "5" in prompt:
                        prompt["5"].setdefault("inputs", {}).update(
                            {"width": options.width, "height": options.height}
                        )
                    if options.negative is not None and "7" in prompt:
                        prompt["7"].setdefault("inputs", {})["text"] = options.negative

                if await self._check_cancelled(job_id):
                    raise ImageJobCancelled("cancelled")
                images = await self.get_images(prompt)
                if await self._check_cancelled(job_id):
                    raise ImageJobCancelled("cancelled")
                await _upload_images(ctx.send, images, view=view)
                return True
            except ImageJobCancelled:
                raise
            except Exception as e:
                logger.error("image.generation_failed error=%s", type(e).__name__)
                await self.spack_old(ctx)
                return False

    async def spack_old(self, ctx):
        """Sends a random image from the images directory."""
        image_path = get_random_image_path(SPACK_DIR)
        if image_path:
            try:
                with open(image_path, "rb") as f:
                    picture = discord.File(f)
                    await ctx.send(file=picture)
            except FileNotFoundError:
                await ctx.send("Image file not found (even though path was generated).")
        else:
            await ctx.send(f"No images found in the '{SPACK_DIR}' directory.")


def process_image_data(image_data):
    """Rescale and convert image data to PNG format."""
    with Image.open(BytesIO(image_data)) as source, resize_image(source, MAX_IMAGE_HEIGHT) as image:
        with BytesIO() as output:
            image.save(output, format="PNG")
            return output.getvalue()


def save_image_to_input_dir(image_data):
    file_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=COMFY_INPUT_DIR, suffix=".png", delete=False) as tmp_file:
            file_path = Path(tmp_file.name)
            tmp_file.write(image_data)
    except OSError:
        cleanup_temp_input(file_path)
        raise
    return file_path, str(file_path)


def cleanup_temp_input(file_path):
    """Remove a temp ComfyUI input image once the workflow has consumed it."""
    try:
        if file_path is not None and os.path.exists(file_path):
            os.remove(file_path)
    except OSError:
        logger.warning("image.input_cleanup_failed")


def resize_image(image, max_size):
    """Resize the image proportionally to fit within max_size."""
    width, height = image.size
    longest = max(width, height)
    return image.resize((max(1, width * max_size // longest), max(1, height * max_size // longest)))


def generate_random_seed() -> int:
    return random.randint(10**14, 10**15 - 1)


def get_random_sampler(
    samplers: List = [
        "euler_ancestral",
        "euler",
        "euler_cfg_pp",
        "euler_ancestral_cfg_pp",
    ]
) -> str:
    return random.choice(samplers)


def get_random_steps(min: int = 16, max: int = 35) -> int:
    return random.randint(min, max)


def get_random_cfg(min: float = 5.0, max: float = 7.0) -> float:
    return random.uniform(min, max)


def get_random_checkpoints() -> Dict:
    with open(CHECKPOINTS_FILE, "r") as file:
        return random.choice(json.load(file))


def get_random_prompt() -> str:
    if not _cached_prompts:
        load_prompts()
    return random.choice(_cached_prompts)


def load_prompts() -> None:
    global _cached_prompts
    with open(WAIFU_PROMPTS, "r") as file:
        _cached_prompts = json.load(file)


def get_character_prompt(prompt_file) -> str:
    with open(prompt_file, "r") as file:
        return random.choice(json.load(file))


async def setup(bot):
    await bot.add_cog(ImageGen(bot))
    logger.info("ImageGen cog loaded")
