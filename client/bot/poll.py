import asyncio
import logging
import re
import shlex
from dataclasses import dataclass

import discord
from discord import app_commands
from discord.ext import commands

from bot.slash import POLL_DURATIONS, filter_choices, prefix_rest, respond_autocomplete

logger = logging.getLogger(__name__)

POLL_SECONDS = 300
MIN_DURATION_SECONDS = 30
MAX_DURATION_SECONDS = 24 * 60 * 60
MIN_OPTIONS = 2
MAX_OPTIONS = 10
MAX_QUESTION_LENGTH = 256
MAX_OPTION_LENGTH = 80
MAX_ACTIVE_POLLS = 100

_DURATION_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([smh])?$", re.IGNORECASE)
_DURATION_TOKEN_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?\s*[a-zA-Z]*$")


@dataclass(frozen=True)
class PollSpec:
    question: str
    options: tuple[str, ...]
    duration: float
    legacy_yes_no: bool = False


def format_duration(seconds) -> str:
    """Format a duration in seconds for display (e.g. ``5m``, ``90s``)."""
    total = int(round(float(seconds)))
    if total >= 3600 and total % 3600 == 0:
        return f"{total // 3600}h"
    if total >= 60 and total % 60 == 0:
        return f"{total // 60}m"
    if total > 60:
        return f"{total // 60}m {total % 60}s"
    return f"{total}s"


def parse_duration(raw) -> float:
    """Parse a poll duration like ``60s``, ``5m``, ``2h`` or bare seconds."""
    token = str(raw).strip().lower()
    if not token:
        raise ValueError("Duration cannot be empty. Use e.g. 60s, 5m, or 2h.")
    match = _DURATION_RE.fullmatch(token)
    if not match:
        raise ValueError(
            "Invalid duration. Use seconds or a number with s, m, or h (e.g. 60s, 5m, 2h)."
        )
    amount = float(match.group(1))
    unit = (match.group(2) or "s").lower()
    seconds = amount * {"s": 1, "m": 60, "h": 3600}[unit]
    if seconds < MIN_DURATION_SECONDS:
        raise ValueError(
            f"Duration must be at least {format_duration(MIN_DURATION_SECONDS)}."
        )
    if seconds > MAX_DURATION_SECONDS:
        raise ValueError(
            f"Duration must be at most {format_duration(MAX_DURATION_SECONDS)}."
        )
    if seconds.is_integer():
        return int(seconds)
    return seconds


def _clean_text(raw, max_length, field_name, *, single_line=False):
    text = str(raw or "").strip()
    if single_line:
        text = re.sub(r"\s+", " ", text)
    if not text:
        raise ValueError(f"{field_name} cannot be empty.")
    escaped = discord.utils.escape_mentions(text)
    if len(escaped) > max_length:
        raise ValueError(
            f"{field_name} must be at most {max_length} characters."
        )
    return escaped


def _is_duration_token(token):
    return bool(_DURATION_TOKEN_RE.fullmatch(token))


def parse_poll_args(raw) -> PollSpec:
    """Parse poll command arguments.

    Legacy syntax (whole message is the question, Yes/No options):
        poll Is tea good?

    Quoted syntax (question followed by 2-10 options and optional duration):
        poll "Lunch?" "Pizza" "Tacos" 5m
        poll "Tea?" 2m
    """
    text = str(raw or "").strip()
    if not text:
        raise ValueError(
            "Give a question, e.g. `poll \"Lunch?\" \"Pizza\" \"Tacos\" 5m` "
            "or `poll Tea?` for a Yes/No poll."
        )

    if text.startswith(('"', "'")):
        try:
            tokens = shlex.split(text, posix=True)
        except ValueError:
            raise ValueError(
                "Could not parse poll arguments. Check your quotes and try again."
            ) from None
        if not tokens:
            raise ValueError("Give a poll question.")
        duration = POLL_SECONDS
        if len(tokens) >= 2 and _is_duration_token(tokens[-1]):
            duration = parse_duration(tokens.pop())
        if len(tokens) == 1:
            question_raw = tokens[0]
            options_raw = ["Yes", "No"]
            legacy_yes_no = True
        else:
            question_raw = tokens[0]
            options_raw = tokens[1:]
            legacy_yes_no = False
            if not (MIN_OPTIONS <= len(options_raw) <= MAX_OPTIONS):
                raise ValueError(
                    f"A poll needs between {MIN_OPTIONS} and {MAX_OPTIONS} options "
                    "(or just a question for a Yes/No poll)."
                )
    else:
        # Old `poll <question>` usage remains a Yes/No poll for POLL_SECONDS.
        question_raw = text
        options_raw = ["Yes", "No"]
        duration = POLL_SECONDS
        legacy_yes_no = True

    question = _clean_text(question_raw, MAX_QUESTION_LENGTH, "Question")
    options = tuple(
        _clean_text(option, MAX_OPTION_LENGTH, "Option", single_line=True)
        for option in options_raw
    )
    seen = set()
    for option in options:
        key = option.casefold()
        if key in seen:
            raise ValueError("Poll options must be unique.")
        seen.add(key)
    return PollSpec(question, options, duration, legacy_yes_no)


def parse_poll_components(question, options_raw=None, duration_raw=None) -> PollSpec:
    """Parse slash-style poll arguments with typed question/options/duration."""
    question_text = _clean_text(question, MAX_QUESTION_LENGTH, "Question")
    raw_options = str(options_raw or "").strip()
    legacy = not raw_options
    if legacy:
        options_raw_list = ["Yes", "No"]
    elif any(separator in raw_options for separator in (",", "|", "\n")):
        options_raw_list = [
            part.strip()
            for part in re.split(r"[,|\n]", raw_options)
            if part.strip()
        ]
    else:
        try:
            options_raw_list = shlex.split(raw_options, posix=True)
        except ValueError:
            raise ValueError(
                "Could not parse poll options. Check your quotes or use commas."
            ) from None
        if len(options_raw_list) == 1 and " " in raw_options:
            options_raw_list = raw_options.split()
    if not legacy and not (MIN_OPTIONS <= len(options_raw_list) <= MAX_OPTIONS):
        raise ValueError(
            f"A poll needs between {MIN_OPTIONS} and {MAX_OPTIONS} options "
            "(or leave options empty for a Yes/No poll)."
        )
    options = tuple(
        _clean_text(option, MAX_OPTION_LENGTH, "Option", single_line=True)
        for option in options_raw_list
    )
    seen = set()
    for option in options:
        key = option.casefold()
        if key in seen:
            raise ValueError("Poll options must be unique.")
        seen.add(key)
    duration = (
        parse_duration(duration_raw)
        if str(duration_raw or "").strip()
        else POLL_SECONDS
    )
    return PollSpec(question_text, options, duration, legacy)


class PollCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.active_polls = set()
        self._pending_polls = 0

    async def cog_unload(self):
        for task in self.active_polls:
            task.cancel()
        await asyncio.gather(*self.active_polls, return_exceptions=True)

    @commands.hybrid_command(
        name="poll",
        aliases=["p"],
        description="Create a poll with 2-10 options and an optional duration.",
    )
    @app_commands.describe(
        question="poll question",
        options="comma/space-separated options (omit for Yes/No)",
        duration="30s-24h (e.g. 5m, 1h); default 5m",
    )
    async def poll(
        self,
        ctx,
        question: str = "",
        options: str = None,
        duration: str = None,
    ):
        """Create a poll.

        Examples:
          poll Is tea good?                      (Yes/No, 5 minutes)
          poll "Lunch?" "Pizza" "Tacos" 5m       (2-10 options, optional duration)
          poll "Release today?" 2m               (Yes/No with custom duration)
        Slash: `/poll question options: "Pizza, Tacos" duration: 5m`.
        Duration accepts 60s, 5m, 2h or seconds, from 30s to 24h.
        """
        try:
            rest = prefix_rest(ctx)
            if rest is not None:
                spec = parse_poll_args(rest)
            elif options is not None or duration is not None:
                spec = parse_poll_components(question, options, duration)
            else:
                spec = parse_poll_args(question)
        except ValueError as exc:
            await ctx.send(
                f"❌ {exc}",
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        if len(self.active_polls) + self._pending_polls >= MAX_ACTIVE_POLLS:
            await ctx.send(
                "❌ Too many active polls right now. Try again after one closes.",
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        self._pending_polls += 1
        try:
            author = getattr(ctx, "author", None)
            creator_id = getattr(author, "id", None)
            view = PollView(
                spec.question,
                spec.options,
                creator_id=creator_id,
                duration=spec.duration,
                legacy_yes_no=spec.legacy_yes_no,
            )
            embed = view.build_embed(closed=False)
            try:
                message = await ctx.send(
                    embed=embed,
                    view=view,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except BaseException:
                view.close_poll()
                raise
            view.message = message

            def release(task):
                # A task cancelled before its first step never enters a finally block.
                view.close_poll()
                self.active_polls.discard(task)
                if not task.cancelled() and task.exception():
                    logger.error("Poll close failed", exc_info=task.exception())

            task = asyncio.create_task(
                close_poll_after_delay(message, spec.question, view)
            )
            view.task = task
            self.active_polls.add(task)
            task.add_done_callback(release)
        finally:
            self._pending_polls -= 1


    @poll.autocomplete("duration")
    async def poll_duration_autocomplete(self, interaction, current):
        await respond_autocomplete(
            interaction,
            filter_choices([(value, value) for value in POLL_DURATIONS], current),
        )


async def close_poll_after_delay(message, question, view):
    await asyncio.sleep(view.duration)
    if not view.close_poll():
        return
    await view.publish_results()


async def setup(bot):
    await bot.add_cog(PollCog(bot))
    logger.info("POLL Cog loaded successfully.")


class PollOptionButton(discord.ui.Button):
    def __init__(self, poll_view, index, label, style):
        super().__init__(label=label, style=style)
        self.poll_view = poll_view
        self.option_index = index

    async def callback(self, interaction):
        await self.poll_view.handle_vote(interaction, self.option_index)


class PollCloseButton(discord.ui.Button):
    def __init__(self, poll_view):
        super().__init__(label="🔒 End Poll", style=discord.ButtonStyle.danger)
        self.poll_view = poll_view

    async def callback(self, interaction):
        await self.poll_view.handle_close(interaction)


class PollView(discord.ui.View):
    def __init__(
        self,
        question: str = "",
        options=None,
        *,
        creator_id=None,
        duration=POLL_SECONDS,
        legacy_yes_no=None,
        message=None,
    ):
        super().__init__(timeout=None)
        if options is None:
            options = ["Yes", "No"]
            if legacy_yes_no is None:
                legacy_yes_no = True
        self.question = discord.utils.escape_mentions(str(question or ""))
        self.options = [
            discord.utils.escape_mentions(str(option)) for option in options
        ]
        self.creator_id = creator_id
        self.duration = duration
        self.legacy_yes_no = (
            bool(legacy_yes_no) if legacy_yes_no is not None else False
        )
        self.message = message
        self.task = None
        self.is_closed = False
        self.vote_counts = [0] * len(self.options)
        self.voters = {}  # user_id -> option index
        self._edit_lock = asyncio.Lock()
        self.option_buttons = []
        self.close_button = None

        for index, option in enumerate(self.options):
            if self.legacy_yes_no and index == 0:
                label = "👍 Yes"
                style = discord.ButtonStyle.success
            elif self.legacy_yes_no and index == 1:
                label = "👎 No"
                style = discord.ButtonStyle.danger
            else:
                label = option[:MAX_OPTION_LENGTH]
                style = discord.ButtonStyle.primary
            button = PollOptionButton(self, index, label, style)
            self.option_buttons.append(button)
            self.add_item(button)

        if self.legacy_yes_no and len(self.option_buttons) >= 2:
            self.yes_button = self.option_buttons[0]
            self.no_button = self.option_buttons[1]

        self.close_button = PollCloseButton(self)
        self.add_item(self.close_button)

    @property
    def votes_yes(self):
        return self.vote_counts[0] if self.vote_counts else 0

    @property
    def votes_no(self):
        return self.vote_counts[1] if len(self.vote_counts) > 1 else 0

    def total_votes(self):
        return sum(self.vote_counts)

    def _results_lines(self):
        total = self.total_votes()
        lines = []
        for index, (option, count) in enumerate(zip(self.options, self.vote_counts)):
            percent = f"{(count / total):.0%}" if total else "0%"
            if self.legacy_yes_no and index == 0:
                prefix = "👍 "
            elif self.legacy_yes_no and index == 1:
                prefix = "👎 "
            else:
                prefix = f"{index + 1}. "
            lines.append(f"{prefix}{option}: {count} ({percent})")
        return lines

    def build_embed(self, *, closed=False):
        total = self.total_votes()
        lines = self._results_lines()
        if closed:
            title = "📋 Poll Ended!"
            color = discord.Color.gold()
            footer = f"\n\n*Final results — {total} vote{'s' if total != 1 else ''}.*"
        else:
            title = "📊 New Poll!"
            color = discord.Color.blue()
            footer = (
                "\n\n*Vote using the buttons. Click another option to change your vote.*"
                f"\n*Poll ends in {format_duration(self.duration)}.*"
            )
        embed = discord.Embed(
            title=title,
            description=f"**{self.question}**\n\n" + "\n".join(lines) + footer,
            color=color,
        )
        return embed

    async def refresh_message(self):
        if self.message is None:
            return
        async with self._edit_lock:
            embed = self.build_embed(closed=self.is_closed)
            try:
                await self.message.edit(
                    embed=embed,
                    view=self,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.NotFound:
                pass  # Message or channel was removed while the poll was open.
            except Exception:
                logger.exception("Poll message update failed")

    async def publish_results(self):
        await self.refresh_message()

    async def handle_vote(self, interaction, option_index):
        if self.is_closed:
            await interaction.response.send_message(
                "⏳ This poll has ended. You can't vote anymore!", ephemeral=True
            )
            return

        user_id = interaction.user.id
        label = self.options[option_index]
        previous = self.voters.get(user_id)
        if previous == option_index:
            await interaction.response.send_message(
                f"❌ You already voted for **{label}**!", ephemeral=True
            )
            return

        if previous is not None:
            self.vote_counts[previous] -= 1
            feedback = f"✅ Vote changed to **{label}**!"
        else:
            feedback = f"✅ You voted for **{label}**!"
        self.vote_counts[option_index] += 1
        self.voters[user_id] = option_index

        await interaction.response.send_message(
            feedback,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await self.refresh_message()

    def can_close(self, user):
        if user is None:
            return False
        if self.creator_id is not None and getattr(user, "id", None) == self.creator_id:
            return True
        permissions = getattr(user, "guild_permissions", None)
        return bool(
            permissions
            and (
                getattr(permissions, "manage_messages", False)
                or getattr(permissions, "manage_guild", False)
                or getattr(permissions, "administrator", False)
            )
        )

    def _cancel_timer(self):
        task = self.task
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    async def handle_close(self, interaction):
        if self.is_closed:
            await interaction.response.send_message(
                "⏳ This poll has ended.", ephemeral=True
            )
            return
        if not self.can_close(getattr(interaction, "user", None)):
            await interaction.response.send_message(
                "❌ Only the poll creator or a moderator with Manage Messages "
                "or Manage Server can end this poll.",
                ephemeral=True,
            )
            return

        if not self.close_poll():
            await interaction.response.send_message(
                "⏳ This poll has ended.", ephemeral=True
            )
            return
        self._cancel_timer()
        await interaction.response.send_message("🔒 Poll closed.", ephemeral=True)
        await self.publish_results()

    def close_poll(self):
        """Close the poll once. Return True if this call closed it."""
        if self.is_closed:
            return False
        self.is_closed = True
        self.stop()
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True
        self.voters.clear()
        return True
