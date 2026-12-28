import asyncio
import inspect
import logging
import math
import random
import re

import discord
import lmstudio as lms
from discord import app_commands
from discord.ext import commands
from lmstudio import Chat

from bot import adventure_store
from bot.adventure_store import (
    ACTIVE_QUEST_TTL_SECONDS,
    ADVENTURE_DB as ADVENTURE_DB,
    ADVENTURE_DB_MIGRATIONS as ADVENTURE_DB_MIGRATIONS,
    ADVENTURE_MIGRATIONS as ADVENTURE_MIGRATIONS,
    DEFAULT_DIFFICULTY,
    DEFAULT_SCENARIO,
    DIFFICULTIES,
    MAX_LAST_PROMPT_CHARS,
    QUEST_TIMEOUT_SECONDS,
    SCENARIOS,
    STATS_HISTORY_LIMIT,
)
from bot.guild_scope import in_configured_guild
from bot.slash import filter_choices, maybe_defer, prefix_tokens, respond_autocomplete
from bot.ui import PaginatedView

logger = logging.getLogger(__name__)

DISCORD_MSG_LIMIT = 2000
CHOICE_MAP = {"🏃‍♂️": "Run away", "🥷": "Stealth", "⚔️": "Fight"}
CHOICE_EMOJIS = list(CHOICE_MAP)
CHOICE_LABELS = tuple(CHOICE_MAP.values())
STATS_PAGE_SIZE = 5
STATS_HISTORY_RETURNED = STATS_HISTORY_LIMIT

_MENTION_RE = re.compile(r"^<@!?(\d+)>$")


def chunk_discord_content(content: str, limit: int = 1900) -> list[str]:
    """Split text into Discord-safe chunks (hard 2000-char API limit,
    error 50035). Prefer paragraph breaks so the story stays readable; a
    paragraph-less wall of text gets hard-split instead of dropped."""
    content = content.strip()
    if len(content) <= limit:
        return [content] if content else []
    chunks = []
    while len(content) > limit:
        split_at = content.rfind("\n\n", 0, limit)
        if split_at < limit // 2:  # no sensible paragraph break up front
            split_at = content.rfind("\n", 0, limit)
        if split_at < limit // 2:
            split_at = limit
        chunks.append(content[:split_at].strip())
        content = content[split_at:].strip()
    if content:
        chunks.append(content)
    return chunks


def _invoker_id(target):
    if target is None:
        return None
    if isinstance(target, int):
        return target
    user_id = getattr(target, "id", None)
    if isinstance(user_id, int):
        return user_id
    author = getattr(target, "author", None)
    author_id = getattr(author, "id", None)
    return author_id if isinstance(author_id, int) else None


async def _maybe_await(value):
    if inspect.isawaitable(value):
        return await value
    return value


class AdventureTimeout(Exception):
    """The player did not choose before the turn timer expired."""


class AdventureCancelled(Exception):
    """The player cancelled the active quest while it was waiting."""


class AdventureRuntime:
    """In-memory handle for a quest currently running in this process."""

    def __init__(self, user_id, quest_id):
        self.user_id = user_id
        self.quest_id = quest_id
        self.cancel_requested = False
        self.view = None
        self.message = None

    def request_cancel(self):
        self.cancel_requested = True
        view = self.view
        if view is not None:
            view.disable()
            view.stop()


class AdventureChoiceView(discord.ui.View):
    """Invoker-only Run/Stealth/Fight buttons for one adventure turn."""

    def __init__(self, invoker=None, *, timeout=QUEST_TIMEOUT_SECONDS, on_choice=None):
        super().__init__(timeout=timeout)
        self.invoker_id = _invoker_id(invoker)
        self.choice = None
        self._finished = False
        self.message = None
        self._on_choice = on_choice

    @property
    def finished(self):
        return self._finished

    def disable(self):
        self._finished = True
        for child in self.children:
            child.disabled = True

    async def interaction_check(self, interaction):
        if self.invoker_id is None:
            return True
        user_id = getattr(getattr(interaction, "user", None), "id", None)
        if user_id is not None and user_id != self.invoker_id:
            response = getattr(interaction, "response", None)
            send_message = getattr(response, "send_message", None)
            if callable(send_message):
                try:
                    await _maybe_await(
                        send_message(
                            "Only the adventurer can choose this path.",
                            ephemeral=True,
                        )
                    )
                except TypeError:
                    await _maybe_await(
                        send_message("Only the adventurer can choose this path.")
                    )
            return False
        return True

    async def _ephemeral(self, interaction, text):
        response = getattr(interaction, "response", None)
        send_message = getattr(response, "send_message", None)
        if not callable(send_message):
            return
        try:
            await _maybe_await(send_message(text, ephemeral=True))
        except TypeError:
            try:
                await _maybe_await(send_message(text))
            except Exception:
                pass
        except Exception:
            pass

    async def _ack_interaction(self, interaction):
        response = getattr(interaction, "response", None)
        edit_message = getattr(response, "edit_message", None)
        if callable(edit_message):
            try:
                await _maybe_await(edit_message(view=self))
                return
            except Exception:
                pass
        # Interaction tokens can expire or the proxy may not support edits.
        message = self.message or getattr(interaction, "message", None)
        edit = getattr(message, "edit", None)
        if callable(edit):
            try:
                await _maybe_await(edit(view=self))
                return
            except Exception:
                pass
        await self._ephemeral(interaction, "This adventure message is no longer active.")

    async def _choose(self, choice, interaction):
        if not await self.interaction_check(interaction):
            return
        if self._finished or self.choice is not None:
            await self._ephemeral(interaction, "This adventure choice is already closed.")
            return
        self.choice = choice
        self._finished = True
        for child in self.children:
            child.disabled = True
        await self._ack_interaction(interaction)
        if self._on_choice is not None:
            try:
                await _maybe_await(self._on_choice(choice, interaction))
            except Exception:
                logger.exception("adventure choice callback failed")
        self.stop()

    @discord.ui.button(
        label="Run away", style=discord.ButtonStyle.secondary, emoji="🏃‍♂️"
    )
    async def run_button(self, interaction, button):
        await self._choose("Run away", interaction)

    @discord.ui.button(
        label="Stealth", style=discord.ButtonStyle.primary, emoji="🥷"
    )
    async def stealth_button(self, interaction, button):
        await self._choose("Stealth", interaction)

    @discord.ui.button(
        label="Fight", style=discord.ButtonStyle.danger, emoji="⚔️"
    )
    async def fight_button(self, interaction, button):
        await self._choose("Fight", interaction)

    async def on_timeout(self):
        self.disable()
        message = self.message
        edit = getattr(message, "edit", None)
        if callable(edit):
            try:
                await _maybe_await(edit(view=self))
            except Exception:
                pass
        self.stop()


class Adventure(commands.Cog):
    def __init__(self, bot):
        logger.info("ADVENTURE TIME!")
        self.bot = bot
        # Lazy-loaded: lms.llm() connects to LM Studio and blocks; doing it at
        # cog-load time used to abort on_ready (and the whole voice pipeline)
        # whenever LM Studio was down.
        self._model = None
        self.active_quests = {}
        self._running = set()
        self._runtimes = {}
        self._load_persisted_active()

    def _load_persisted_active(self):
        try:
            adventure_store.init_db()
            expired = adventure_store.expire_stale_quests(ACTIVE_QUEST_TTL_SECONDS)
            if expired:
                logger.info(
                    "expired %d stale adventure quest(s) on startup", len(expired)
                )
            self.active_quests = {
                int(row["user_id"]): row
                for row in adventure_store.list_active_quests()
            }
        except Exception:
            logger.exception("adventure store init failed")
            self.active_quests = {}

    @property
    def model(self):
        if self._model is None:
            self._model = lms.llm()
        return self._model

    async def _store_call(self, fn, *args, **kwargs):
        # Zero-arg wrapper keeps compatibility with tests that replace
        # asyncio.to_thread with a one-argument helper.
        return await asyncio.to_thread(lambda: fn(*args, **kwargs))

    async def _respond(self, chat) -> str:
        # lmstudio calls are blocking; run them off the shared event loop.
        # self.model is resolved inside the thread as well — its first access
        # runs lms.llm(), which connects to LM Studio and blocks.
        def _run():
            return self.model.respond(chat)

        prediction = await asyncio.to_thread(_run)
        content = prediction.content.strip()
        if not content:
            raise RuntimeError("Adventure received an empty model response")
        return content

    @staticmethod
    def _int_id(value):
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        return None

    @classmethod
    def _guild_id(cls, ctx):
        return cls._int_id(getattr(getattr(ctx, "guild", None), "id", None))

    @classmethod
    def _channel_id(cls, ctx):
        return cls._int_id(getattr(getattr(ctx, "channel", None), "id", None))

    @classmethod
    def _message_id(cls, message):
        return cls._int_id(getattr(message, "id", None))

    def _system_prompt(self, scenario, difficulty, user_stats):
        scenario_data = SCENARIOS.get(scenario, SCENARIOS[DEFAULT_SCENARIO])
        difficulty_data = DIFFICULTIES.get(difficulty, DIFFICULTIES[DEFAULT_DIFFICULTY])
        return (
            "You are a retired adventuring bard guiding the user:"
            f"'{user_stats}' on a heroic quest. "
            f"This is a {scenario_data['label']} ({scenario_data['prompt']}) "
            f"on {difficulty_data['label']} difficulty. "
            "The user will always respond with: Run away, Stealth, or Fight. "
            "Present challenges that fit these choices."
            "Do not list choices, just describe the scene/situation"
        )

    async def _user_context(self, ctx):
        get_cog = getattr(self.bot, "get_cog", None)
        leveling_cog = (
            get_cog("Leveling")
            if in_configured_guild(getattr(ctx, "guild", None))
            and callable(get_cog)
            else None
        )
        if leveling_cog:
            user_stats = await leveling_cog.get_user_stats(ctx)
        else:
            user_stats = None
        if not user_stats:
            user_stats = f"{ctx.author} the Adventurer"
        return leveling_cog, user_stats

    async def send_adventure_message(
        self, ctx, content, add_reactions=True, view=None
    ):
        """Send narrative chunks, attaching an optional view/reactions to the
        last chunk (where the player makes their choice)."""
        chunks = chunk_discord_content(content)
        message = None
        for index, part in enumerate(chunks):
            kwargs = {}
            if view is not None and index == len(chunks) - 1:
                kwargs["view"] = view
            try:
                message = await ctx.send(part, **kwargs)
            except TypeError:
                # Minimal test doubles or old helpers may not accept view=.
                if kwargs:
                    message = await ctx.send(part)
                else:
                    raise
        if add_reactions and message is not None:
            add_reaction = getattr(message, "add_reaction", None)
            if callable(add_reaction):
                for emoji in CHOICE_EMOJIS:
                    try:
                        await add_reaction(emoji)
                    except Exception:
                        pass
        if view is not None and message is not None:
            view.message = message
        return message

    def _forget_active(self, user_id, quest_id=None):
        cached = self.active_quests.get(user_id)
        if cached is None:
            return
        if quest_id is None or int(cached.get("id", -1)) == int(quest_id):
            self.active_quests.pop(user_id, None)

    async def _disable_view(self, view, message=None, force=False):
        if view is None:
            return
        already_finished = view.finished
        view.disable()
        view.stop()
        if already_finished and not force:
            return
        target = message or getattr(view, "message", None)
        edit = getattr(target, "edit", None)
        if callable(edit):
            try:
                await _maybe_await(edit(view=view))
            except Exception:
                pass

    async def _disable_runtime_view(self, runtime):
        if runtime is None:
            return
        view = runtime.view
        message = runtime.message or getattr(view, "message", None)
        runtime.view = None
        await self._disable_view(view, message, force=True)

    def _choice_check(self, ctx, message):
        def check(reaction, user):
            return (
                user == ctx.author
                and str(getattr(reaction, "emoji", "")) in CHOICE_MAP
                and getattr(getattr(reaction, "message", None), "id", None)
                == getattr(message, "id", None)
            )

        return check

    async def _wait_for_choice(self, ctx, message, view, runtime):
        """Wait for a button click or a legacy reaction, whichever comes first."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + QUEST_TIMEOUT_SECONDS
        view_task = asyncio.create_task(view.wait()) if view is not None else None
        reaction_task = None
        wait_for = getattr(self.bot, "wait_for", None)
        if callable(wait_for) and message is not None and getattr(message, "id", None) is not None:
            reaction_task = asyncio.create_task(
                wait_for(
                    "reaction_add",
                    timeout=QUEST_TIMEOUT_SECONDS,
                    check=self._choice_check(ctx, message),
                )
            )
        pending = [task for task in (view_task, reaction_task) if task is not None]
        try:
            while True:
                if runtime.cancel_requested:
                    raise AdventureCancelled()
                if not pending:
                    raise AdventureTimeout()
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise AdventureTimeout()
                done, _ = await asyncio.wait(
                    pending, timeout=remaining, return_when=asyncio.FIRST_COMPLETED
                )
                if not done:
                    raise AdventureTimeout()

                if reaction_task is not None and reaction_task in done:
                    try:
                        result = reaction_task.result()
                    except asyncio.CancelledError:
                        result = None
                    except Exception:
                        result = None
                    if isinstance(result, tuple) and len(result) >= 2:
                        reaction, _user = result[0], result[1]
                        emoji = str(getattr(reaction, "emoji", ""))
                        msg_id = getattr(getattr(reaction, "message", None), "id", None)
                        if emoji in CHOICE_MAP and msg_id == getattr(message, "id", None):
                            choice = CHOICE_MAP[emoji]
                            if view is not None:
                                await self._disable_view(view, message)
                            return choice
                    pending.remove(reaction_task)
                    reaction_task = None
                    if not pending:
                        raise AdventureTimeout()

                if view_task is not None and view_task in done:
                    try:
                        view_task.result()
                    except asyncio.CancelledError:
                        if runtime.cancel_requested:
                            raise AdventureCancelled() from None
                        raise AdventureTimeout() from None
                    if runtime.cancel_requested:
                        raise AdventureCancelled()
                    if view is not None and view.choice in CHOICE_LABELS:
                        return view.choice
                    raise AdventureTimeout()
        finally:
            tasks = [task for task in (view_task, reaction_task) if task is not None]
            for task in tasks:
                if not task.done():
                    task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

    @commands.hybrid_command(
        name="adventure",
        aliases=["adv"],
        description="Start, resume, inspect, or cancel an adventure.",
    )
    @app_commands.describe(
        action="start, resume, status, cancel, stats, or help",
        option="scenario, difficulty, member, or subcommand",
        difficulty="easy, normal, or hard",
    )
    async def adventure(
        self,
        ctx,
        action: str = None,
        option: str = None,
        difficulty: str = None,
    ):
        """Start or resume an adventure.
        Examples: `!adventure`, `!adventure dungeon hard`, `!adventure start wilds easy`
        Controls: `!adventure status`, `!adventure cancel`, `!adventure stats [member]`"""
        await maybe_defer(ctx)
        tokens = [
            str(token).strip()
            for token in prefix_tokens(ctx, [action, option, difficulty])
            if str(token).strip()
        ]
        scenario_arg = None
        difficulty_arg = None
        if tokens:
            subcommand = tokens[0].lower()
            if subcommand in ("help", "usage", "?"):
                await self._send_help(ctx)
                return
            if subcommand == "status":
                await self._status_command(ctx)
                return
            if subcommand == "cancel":
                await self._cancel_command(ctx)
                return
            if subcommand == "stats":
                await self._stats_command(ctx, tokens[1] if len(tokens) > 1 else None)
                return
            if subcommand in ("start", "resume"):
                tokens = tokens[1:]

        if len(tokens) == 1:
            token = tokens[0].lower()
            if token in SCENARIOS:
                scenario_arg = token
            elif token in DIFFICULTIES:
                difficulty_arg = token
            else:
                await self._send_invalid_options(ctx)
                return
        elif len(tokens) == 2:
            first, second = tokens[0].lower(), tokens[1].lower()
            if first not in SCENARIOS or second not in DIFFICULTIES:
                await self._send_invalid_options(ctx)
                return
            scenario_arg, difficulty_arg = first, second
        elif len(tokens) > 2:
            await self._send_invalid_options(ctx)
            return

        await self._start_or_resume(ctx, scenario_arg, difficulty_arg)

    async def _send_invalid_options(self, ctx):
        scenarios = ", ".join(SCENARIOS)
        difficulties = ", ".join(DIFFICULTIES)
        await ctx.send(
            f"Invalid adventure option. Choose a scenario ({scenarios}) and a "
            f"difficulty ({difficulties}).\n"
            "Usage: `!adventure [scenario] [difficulty]` or "
            "`!adventure start <scenario> <difficulty>`."
        )

    async def _send_help(self, ctx):
        scenarios = "\n".join(
            f"• `{name}` — {data['label']}" for name, data in SCENARIOS.items()
        )
        difficulties = "\n".join(
            f"• `{name}` — {data['label']} (win reward {data['win_xp'][0]}–"
            f"{data['win_xp'][1]} XP)"
            for name, data in DIFFICULTIES.items()
        )
        await ctx.send(
            "**Adventure controls**\n"
            "`!adventure` / `!adv` — quick start (classic, normal)\n"
            "`!adventure [scenario] [difficulty]` or "
            "`!adventure start <scenario> <difficulty>`\n"
            "`!adventure status` / `!adventure_status` — show active quest\n"
            "`!adventure cancel` / `!adventure_cancel` — cancel your quest\n"
            "`!adventure stats [member]` / `!adventure_stats [member]` — stats\n"
            "Choices use buttons (Run away, Stealth, Fight); reactions still work.\n\n"
            f"**Scenarios**\n{scenarios}\n\n**Difficulties**\n{difficulties}"
        )

    async def _start_or_resume(self, ctx, scenario_arg, difficulty_arg):
        user_id = ctx.author.id
        if user_id in self._running:
            await ctx.send("You're already on an adventure!")
            return
        self._running.add(user_id)
        try:
            requested_scenario = scenario_arg or DEFAULT_SCENARIO
            requested_difficulty = difficulty_arg or DEFAULT_DIFFICULTY

            expired = await self._store_call(
                adventure_store.expire_stale_quests, ACTIVE_QUEST_TTL_SECONDS
            )
            self._drop_expired_from_cache(expired)
            active = await self._store_call(adventure_store.get_active_quest, user_id)
            if active is not None:
                active_scenario = (
                    adventure_store.normalize_scenario(active.get("scenario"))
                    or DEFAULT_SCENARIO
                )
                active_difficulty = (
                    adventure_store.normalize_difficulty(active.get("difficulty"))
                    or DEFAULT_DIFFICULTY
                )
                if (scenario_arg or difficulty_arg) and (
                    requested_scenario != active_scenario
                    or requested_difficulty != active_difficulty
                ):
                    await ctx.send(
                        "You already have an active "
                        f"**{SCENARIOS[active_scenario]['label']}** "
                        f"({DIFFICULTIES[active_difficulty]['label']}) adventure. "
                        "Use `!adventure` to resume it or `!adventure cancel` to end it."
                    )
                    return
                self.active_quests[user_id] = active
                leveling_cog, user_stats = await self._user_context(ctx)
                await self._run_quest(
                    ctx,
                    active,
                    leveling_cog,
                    user_stats,
                    new=False,
                    scenario=active_scenario,
                    difficulty=active_difficulty,
                )
                return

            self.active_quests.pop(user_id, None)
            leveling_cog, user_stats = await self._user_context(ctx)
            scenario = requested_scenario
            difficulty = requested_difficulty
            system_prompt = self._system_prompt(scenario, difficulty, user_stats)
            user_messages = ["I want to go on an adventure!"]
            chat_state = adventure_store.encode_chat_state(
                system_prompt, user_messages, None
            )
            row = await self._store_call(
                adventure_store.create_quest,
                user_id,
                self._guild_id(ctx),
                self._channel_id(ctx),
                scenario,
                difficulty,
                chat_state=chat_state,
            )
            if row is None:
                await ctx.send("You're already on an adventure!")
                return
            self.active_quests[user_id] = row
            await self._run_quest(
                ctx,
                row,
                leveling_cog,
                user_stats,
                new=True,
                scenario=scenario,
                difficulty=difficulty,
            )
        finally:
            self._running.discard(user_id)

    def _drop_expired_from_cache(self, expired):
        for row in expired or []:
            user_id = int(row["user_id"])
            if user_id not in self._runtimes:
                self.active_quests.pop(user_id, None)

    async def _run_quest(
        self,
        ctx,
        row,
        leveling_cog,
        user_stats,
        *,
        new,
        scenario=None,
        difficulty=None,
    ):
        quest_id = int(row["id"])
        user_id = int(row["user_id"])
        scenario = (
            scenario
            or adventure_store.normalize_scenario(row.get("scenario"))
            or DEFAULT_SCENARIO
        )
        difficulty = (
            difficulty
            or adventure_store.normalize_difficulty(row.get("difficulty"))
            or DEFAULT_DIFFICULTY
        )
        state = adventure_store.decode_chat_state(row.get("chat_state"))
        system_prompt = state["system"] or self._system_prompt(
            scenario, difficulty, user_stats
        )
        user_messages = list(state["messages"])
        if not user_messages:
            user_messages = ["I want to go on an adventure!"]
        chat = Chat(system_prompt)
        for message in user_messages:
            chat.add_user_message(message)

        wins = int(row.get("wins") or 0)
        losses = int(row.get("losses") or 0)
        turns = int(row.get("turns") or 0)
        last_prompt = str(state.get("last_prompt") or row.get("last_prompt") or "")
        runtime = AdventureRuntime(user_id, quest_id)
        self._runtimes[user_id] = runtime
        preserve_active = False

        view = None
        message = None
        try:
            view = AdventureChoiceView(ctx.author, timeout=QUEST_TIMEOUT_SECONDS)
            runtime.view = view
            if new:
                prediction = await self._respond(chat)
                if runtime.cancel_requested:
                    return
                last_prompt = prediction
                chat_state = adventure_store.encode_chat_state(
                    system_prompt, user_messages, last_prompt
                )
                message = await self.send_adventure_message(
                    ctx, f"**Your quest begins!**\n\n{prediction}", view=view
                )
                runtime.message = message
            else:
                if not last_prompt:
                    prediction = await self._respond(chat)
                    if runtime.cancel_requested:
                        return
                    last_prompt = prediction
                chat_state = adventure_store.encode_chat_state(
                    system_prompt, user_messages, last_prompt
                )
                message = await self.send_adventure_message(
                    ctx,
                    "**Resuming your adventure!**\n\n"
                    f"Wins: **{wins}**, Losses: **{losses}**\n\n{last_prompt}",
                    view=view,
                )
                runtime.message = message

            updated = await self._store_call(
                adventure_store.update_quest_progress,
                quest_id,
                wins=wins,
                losses=losses,
                turns=turns,
                chat_state=chat_state,
                last_prompt=last_prompt[:MAX_LAST_PROMPT_CHARS]
                if last_prompt
                else None,
                message_id=self._message_id(message),
                channel_id=self._channel_id(ctx),
            )
            if updated is None:
                return
            row = updated
            self.active_quests[user_id] = row

            while True:
                if runtime.cancel_requested:
                    return
                try:
                    choice = await self._wait_for_choice(ctx, message, view, runtime)
                except AdventureTimeout:
                    await self._disable_view(view, message)
                    finished = await self._store_call(
                        adventure_store.finish_quest, quest_id, "timeout"
                    )
                    if finished is not None:
                        await ctx.send(
                            "You hesitated too long... the opportunity vanished."
                        )
                    return
                except AdventureCancelled:
                    await self._disable_view(view, message)
                    return

                runtime.view = None
                await self._disable_view(view, message)
                await ctx.send(
                    f"You chose to **{choice}**! Rolling the dice... 🎲🎲"
                )
                if runtime.cancel_requested:
                    return

                success_chance = adventure_store.success_chance(
                    choice, scenario, difficulty
                )
                passed = random.random() < success_chance
                if passed:
                    choice_message = f"I choose to {choice} and I succeed!"
                    outcome_text = "**Success!** 🎉 overcame the challenge!"
                    wins += 1
                else:
                    choice_message = f"I choose to {choice} but I fail..."
                    outcome_text = "**Failure!** 😢 You were bested by the challenge."
                    losses += 1
                chat.add_user_message(choice_message)
                user_messages.append(choice_message)
                turns += 1

                chat_state = adventure_store.encode_chat_state(
                    system_prompt, user_messages, last_prompt
                )
                updated = await self._store_call(
                    adventure_store.update_quest_progress,
                    quest_id,
                    wins=wins,
                    losses=losses,
                    turns=turns,
                    chat_state=chat_state,
                    last_prompt=last_prompt[:MAX_LAST_PROMPT_CHARS]
                    if last_prompt
                    else None,
                )
                if updated is None:
                    return
                row = updated
                self.active_quests[user_id] = row
                if runtime.cancel_requested:
                    return

                # Check end conditions FIRST
                if wins >= 3 or losses >= 3:
                    summary_chat = Chat(
                        "You are a bard who summarizes completed adventures. "
                        f"Create a short, satisfying ending for the {user_stats} quest without offering any new choices."
                    )
                    victory = wins >= 3
                    if victory:
                        summary_chat.add_user_message(
                            f"The {user_stats} completed their adventure with 3 victories."
                        )
                        end_text = f"🏆 **Victory!** {user_stats} conquered your adventure with {wins} successes!"
                    else:
                        summary_chat.add_user_message(
                            f"The {user_stats} failed their adventure after 3 defeats."
                        )
                        end_text = (
                            f"💀 **Defeat!** {user_stats} fell after {losses} failures."
                        )
                    final_story = await self._respond(summary_chat)
                    if runtime.cancel_requested:
                        return

                    await ctx.send(end_text)
                    for part in chunk_discord_content(final_story):
                        await ctx.send(part)

                    low, high = adventure_store.reward_range(
                        victory, scenario, difficulty
                    )
                    xp_earned = random.randint(low, high)
                    outcome = "victory" if victory else "defeat"
                    finished = await self._store_call(
                        adventure_store.finish_quest, quest_id, outcome
                    )
                    if finished is None:
                        return
                    granted = 0
                    if leveling_cog:
                        granted = (
                            await leveling_cog.add_xp(
                                ctx.author.id, xp_earned, guild=ctx.guild
                            )
                            or 0
                        )
                    history_id = finished.get("history_id")
                    if history_id is not None:
                        await self._store_call(
                            adventure_store.record_quest_xp,
                            quest_id,
                            history_id,
                            granted,
                        )
                    if granted > 0:
                        await ctx.send(
                            f"You gained **{granted} XP** from your journey!"
                        )
                    elif leveling_cog:
                        await ctx.send(
                            "Your recent chatter dulled the reward — no XP this time!"
                        )
                    return

                continuation = await self._respond(chat)
                if runtime.cancel_requested:
                    return
                last_prompt = continuation
                chat_state = adventure_store.encode_chat_state(
                    system_prompt, user_messages, continuation
                )
                new_view = AdventureChoiceView(
                    ctx.author, timeout=QUEST_TIMEOUT_SECONDS
                )
                runtime.view = new_view
                runtime.message = None
                message = await self.send_adventure_message(
                    ctx,
                    f"{outcome_text}\n\nWins: **{wins}**, Losses: **{losses}**\n\n{continuation}",
                    view=new_view,
                )
                runtime.message = message
                view = new_view
                updated = await self._store_call(
                    adventure_store.update_quest_progress,
                    quest_id,
                    wins=wins,
                    losses=losses,
                    turns=turns,
                    chat_state=chat_state,
                    last_prompt=continuation[:MAX_LAST_PROMPT_CHARS],
                    message_id=self._message_id(message),
                    channel_id=self._channel_id(ctx),
                )
                if updated is None:
                    return
                row = updated
                self.active_quests[user_id] = row
        except asyncio.CancelledError:
            # Bot shutdown / task cancellation should leave the saved quest
            # resumable instead of burning it as an error. The persisted row
            # (if still active) stays in adventure_quests for the next start.
            preserve_active = True
            await self._disable_view(view, message)
            try:
                current = await self._store_call(
                    adventure_store.get_quest, quest_id
                )
                if current and int(current["user_id"]) == user_id and (
                    current.get("status") == "active"
                ):
                    self.active_quests[user_id] = current
                else:
                    self.active_quests.pop(user_id, None)
            except Exception:
                logger.exception("adventure cancellation persistence failed")
            raise
        except Exception:
            await self._disable_view(view, message)
            try:
                await self._store_call(adventure_store.finish_quest, quest_id, "error")
            except Exception:
                logger.exception("adventure error cleanup failed")
            raise
        finally:
            self._runtimes.pop(user_id, None)
            if not preserve_active:
                self._forget_active(user_id, quest_id)

    async def _status_command(self, ctx):
        user_id = ctx.author.id
        expired = await self._store_call(
            adventure_store.expire_stale_quests, ACTIVE_QUEST_TTL_SECONDS
        )
        self._drop_expired_from_cache(expired)
        expired_user = any(int(row["user_id"]) == user_id for row in expired or [])
        row = await self._store_call(adventure_store.get_active_quest, user_id)
        if row is None:
            if expired_user:
                await ctx.send(
                    "Your previous adventure expired due to inactivity and was "
                    "closed. You have no active adventure."
                )
            else:
                await ctx.send(
                    "You have no active adventure. "
                    "Use `!adventure [scenario] [difficulty]` to begin one."
                )
            return
        self.active_quests[user_id] = row
        await ctx.send(self._format_status(row))

    @staticmethod
    def _format_status(row):
        scenario = (
            adventure_store.normalize_scenario(row.get("scenario")) or DEFAULT_SCENARIO
        )
        difficulty = (
            adventure_store.normalize_difficulty(row.get("difficulty"))
            or DEFAULT_DIFFICULTY
        )
        wins = int(row.get("wins") or 0)
        losses = int(row.get("losses") or 0)
        turns = int(row.get("turns") or 0)
        lines = [
            "**Adventure Status**",
            f"Scenario: **{SCENARIOS[scenario]['label']}** (`{scenario}`)",
            f"Difficulty: **{DIFFICULTIES[difficulty]['label']}** (`{difficulty}`)",
            f"Record: **{wins} wins, {losses} losses** ({turns} turn(s))",
            f"Status: **{row.get('status') or 'active'}**",
            f"Started: {row.get('created_at') or 'unknown'}",
            f"Updated: {row.get('updated_at') or 'unknown'}",
        ]
        last_prompt = str(row.get("last_prompt") or "").strip()
        if last_prompt:
            preview = " ".join(last_prompt.split())
            if len(preview) > 160:
                preview = preview[:157] + "..."
            lines.append(f"Current scene: {preview}")
        lines.append(
            "Use `!adventure` to resume or `!adventure cancel` to end it."
        )
        return "\n".join(lines)

    async def _cancel_command(self, ctx):
        user_id = ctx.author.id
        await self._store_call(
            adventure_store.expire_stale_quests, ACTIVE_QUEST_TTL_SECONDS
        )
        runtime = self._runtimes.get(user_id)
        runner = runtime is not None
        if runtime is not None:
            runtime.request_cancel()
        row = await self._store_call(adventure_store.cancel_active_quest, user_id)
        if runner:
            await self._disable_runtime_view(runtime)
        if row is None:
            self.active_quests.pop(user_id, None)
            if runner:
                # The loop may still be unwinding after a just-completed run.
                await ctx.send("Your adventure has been cancelled.")
            else:
                await ctx.send("You don't have an active adventure to cancel.")
            return
        self._forget_active(user_id, row.get("id"))
        await ctx.send("Your adventure has been cancelled.")

    @staticmethod
    def _resolve_member_argument(ctx, bot, member_arg):
        if member_arg is None:
            author = ctx.author
            label = (
                getattr(author, "display_name", None)
                or getattr(author, "name", None)
                or str(author)
            )
            return author.id, label
        if hasattr(member_arg, "id") and not isinstance(member_arg, str):
            try:
                uid = int(member_arg.id)
            except (TypeError, ValueError):
                return None
            label = (
                getattr(member_arg, "display_name", None)
                or getattr(member_arg, "name", None)
                or str(member_arg)
            )
            return uid, label
        text = str(member_arg).strip()
        if not text:
            return None
        match = _MENTION_RE.match(text)
        if match:
            uid = int(match.group(1))
        elif text.isdigit():
            uid = int(text)
        else:
            guild = getattr(ctx, "guild", None)
            get_member = getattr(guild, "get_member", None)
            if callable(get_member) and hasattr(guild, "members"):
                for candidate in getattr(guild, "members", []) or []:
                    if (
                        getattr(candidate, "display_name", None) == text
                        or getattr(candidate, "name", None) == text
                    ):
                        return int(candidate.id), text
            return None
        display = None
        guild = getattr(ctx, "guild", None)
        get_member = getattr(guild, "get_member", None)
        if callable(get_member):
            try:
                found = get_member(uid)
            except Exception:
                found = None
            if found is not None:
                display = (
                    getattr(found, "display_name", None)
                    or getattr(found, "name", None)
                )
        if display is None:
            get_user = getattr(bot, "get_user", None)
            if callable(get_user):
                try:
                    found = get_user(uid)
                except Exception:
                    found = None
                if found is not None:
                    display = (
                        getattr(found, "display_name", None)
                        or getattr(found, "name", None)
                    )
        return uid, display or f"<@{uid}>"

    @staticmethod
    def _format_stats_pages(label, stats):
        label = str(label)[:80]
        history = list(stats.get("history") or [])
        history_pages = (
            math.ceil(len(history) / STATS_PAGE_SIZE) if history else 1
        )
        total_pages = history_pages
        summary_lines = [
            f"**Adventure Stats — {label}** (Page 1/{total_pages})",
            f"Total adventures: **{stats['total']}**",
            f"Completed: **{stats['completions']}** "
            f"(Victories: **{stats['victories']}**, Defeats: **{stats['defeats']}**)",
            f"Cancelled: **{stats['cancelled']}**, Timeouts: **{stats['timeouts']}**, "
            f"Other: **{stats['errors']}**",
            f"Win rate: **{stats['win_rate'] * 100:.1f}%**",
            f"Total XP granted: **{stats['xp_granted']}**",
        ]
        if not history:
            summary_lines.append("No recorded adventures yet.")
        pages = []
        for page_index in range(history_pages):
            start = page_index * STATS_PAGE_SIZE
            chunk = history[start : start + STATS_PAGE_SIZE]
            if page_index == 0:
                lines = list(summary_lines)
                if chunk:
                    lines.append(
                        f"Recent adventures (showing {len(chunk)} of {stats['total']}):"
                    )
            else:
                lines = [
                    f"**Adventure History — {label}** (Page {page_index + 1}/{total_pages})"
                ]
            for entry in chunk:
                scenario = (
                    adventure_store.normalize_scenario(entry.get("scenario"))
                    or DEFAULT_SCENARIO
                )
                difficulty = (
                    adventure_store.normalize_difficulty(entry.get("difficulty"))
                    or DEFAULT_DIFFICULTY
                )
                when = str(entry.get("finished_at") or "")[:16]
                outcome = str(entry.get("outcome") or "unknown")[:20]
                lines.append(
                    f"• {when} — {SCENARIOS[scenario]['label']} "
                    f"({DIFFICULTIES[difficulty]['label']}) — **{outcome}** — "
                    f"{int(entry.get('wins') or 0)}W/{int(entry.get('losses') or 0)}L — "
                    f"{int(entry.get('xp_granted') or 0)} XP"
                )
            pages.append("\n".join(lines))
        return pages

    async def _stats_command(self, ctx, member_arg=None):
        resolved = self._resolve_member_argument(ctx, self.bot, member_arg)
        if resolved is None:
            await ctx.send("Could not find that member.")
            return
        user_id, label = resolved
        stats = await self._store_call(
            adventure_store.get_user_stats,
            user_id,
            history_limit=STATS_HISTORY_RETURNED,
        )
        pages = self._format_stats_pages(label, stats)
        view = PaginatedView(ctx.author, pages=pages)
        try:
            await view.send(ctx)
        except TypeError:
            await ctx.send(pages[0])

    @commands.hybrid_command(
        name="adventure_status",
        description="Show your active adventure.",
    )
    async def adventure_status(self, ctx):
        """Show your active adventure."""
        await self._status_command(ctx)

    @commands.hybrid_command(
        name="adventure_cancel",
        description="Cancel your active adventure.",
    )
    async def adventure_cancel(self, ctx):
        """Cancel your active adventure."""
        await self._cancel_command(ctx)

    @commands.hybrid_command(
        name="adventure_stats",
        description="Show adventure stats and recent history.",
    )
    @app_commands.describe(member="optional member mention, ID, or name")
    async def adventure_stats(self, ctx, member: str = None):
        """Show adventure stats and recent history.
        Example: `!adventure_stats` or `!adventure_stats @member`"""
        await self._stats_command(ctx, member)

    @adventure.autocomplete("action")
    async def adventure_action_autocomplete(self, interaction, current):
        values = ("start", "resume", "status", "cancel", "stats", "help")
        await respond_autocomplete(
            interaction, filter_choices([(v, v) for v in values], current)
        )

    @adventure.autocomplete("option")
    async def adventure_option_autocomplete(self, interaction, current):
        choices = [
            (f"{key} — {data['label']}", key)
            for key, data in SCENARIOS.items()
        ]
        choices += [
            (f"{key} — {data['label']}", key)
            for key, data in DIFFICULTIES.items()
        ]
        choices += [(value, value) for value in ("status", "cancel", "help")]
        await respond_autocomplete(interaction, filter_choices(choices, current))

    @adventure.autocomplete("difficulty")
    async def adventure_difficulty_autocomplete(self, interaction, current):
        choices = [
            (f"{key} — {data['label']}", key)
            for key, data in DIFFICULTIES.items()
        ]
        await respond_autocomplete(interaction, filter_choices(choices, current))

    @adventure_stats.autocomplete("member")
    async def adventure_stats_member_autocomplete(self, interaction, current):
        guild = getattr(interaction, "guild", None)
        members = list(getattr(guild, "members", None) or [])[:100]
        choices = [
            (
                getattr(member, "display_name", None)
                or getattr(member, "name", None)
                or str(getattr(member, "id", "")),
                str(getattr(member, "id", "")),
            )
            for member in members
            if getattr(member, "id", None) is not None
        ]
        await respond_autocomplete(interaction, filter_choices(choices, current))


async def setup(bot):
    await bot.add_cog(Adventure(bot))
