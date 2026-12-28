"""Tests for hybrid/slash command infrastructure, metadata and autocomplete.

No test here performs Discord network I/O: tree.sync and interactions are
mocked, and prefix dispatch is exercised with lightweight fake contexts.
"""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from discord import app_commands
from discord.ext import commands

from bot import (
    adventure,
    config,
    db_cog,
    emoji,
    faction,
    insulter,
    leveling,
    macro,
    memory_cog,
    metrics,
    misc,
    moderation,
    notes_cog,
    poll,
    preferences_cog,
    quotes,
    reminder_cog,
    server_config_cog,
    slash,
    translate,
    voice_admin_cog,
)
from bot.bots import BaseBot, DerfBot, NicBot


def _fake_interaction(**overrides):
    interaction = SimpleNamespace(
        guild_id=1,
        channel_id=10,
        guild=SimpleNamespace(
            id=1,
            text_channels=[SimpleNamespace(id=10, name="general")],
            categories=[SimpleNamespace(id=5, name="Info")],
            members=[],
        ),
        user=SimpleNamespace(
            id=42,
            guild_permissions=SimpleNamespace(manage_guild=True),
        ),
        response=SimpleNamespace(
            autocomplete=AsyncMock(),
            send_message=AsyncMock(),
            defer=AsyncMock(),
            is_done=lambda: False,
        ),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    for key, value in overrides.items():
        setattr(interaction, key, value)
    return interaction


def _all_hybrid_classes():
    return [
        misc.MiscCog,
        quotes.QuoteCog,
        macro.MacroCog,
        poll.PollCog,
        reminder_cog.ReminderCog,
        notes_cog.NotesCog,
        memory_cog.MemoryCog,
        preferences_cog.PreferencesCog,
        server_config_cog.ServerConfigCog,
        moderation.ModerationCog,
        emoji.EmojiUsageCog,
        faction.FactionCog,
        adventure.Adventure,
        leveling.Leveling,
        metrics.Metrics,
        voice_admin_cog.VoiceAdminCog,
        insulter.Insulter,
        db_cog.DatabaseStatusCog,
        translate.Translate,
    ]


def test_hybrid_command_count_stays_under_discord_tree_limit():
    import re
    from pathlib import Path

    bot_dir = Path(__file__).resolve().parents[1] / "bot"
    total = 0
    for path in bot_dir.glob("*.py"):
        total += len(re.findall(r"@commands\.hybrid_command", path.read_text(encoding="utf-8")))
    assert total <= 100, f"too many hybrid commands ({total}) for Discord's 100 command tree limit"


def test_hybrid_commands_preserve_prefix_names_aliases_and_app_metadata():
    assert isinstance(misc.MiscCog.about, commands.HybridCommand)
    assert misc.MiscCog.about.aliases == ["version"]
    assert misc.MiscCog.about.app_command is not None
    assert isinstance(quotes.QuoteCog.quote, commands.HybridCommand)
    assert quotes.QuoteCog.quote.aliases == ["q"]
    assert quotes.QuoteCog.deletequote.app_command is not None
    assert quotes.QuoteCog.pinquote.app_command is not None
    assert isinstance(macro.MacroCog.editmacro, commands.HybridCommand)
    assert isinstance(poll.PollCog.poll, commands.HybridCommand)
    assert poll.PollCog.poll.aliases == ["p"]
    assert isinstance(insulter.Insulter.insult, commands.HybridCommand)
    assert insulter.Insulter.insult.aliases == ["burn"]
    assert insulter.Insulter.insult._buckets._cooldown is not None
    assert isinstance(server_config_cog.ServerConfigCog.config, commands.HybridCommand)
    assert server_config_cog.ServerConfigCog.config.aliases == [
        "serverconfig",
        "guildconfig",
    ]
    assert isinstance(preferences_cog.PreferencesCog.language_command, commands.HybridCommand)
    assert preferences_cog.PreferencesCog.language_command.aliases == ["lang"]
    assert isinstance(adventure.Adventure.adventure, commands.HybridCommand)
    assert adventure.Adventure.adventure.aliases == ["adv"]
    assert isinstance(faction.FactionCog.joinfaction, commands.HybridCommand)
    assert isinstance(emoji.EmojiUsageCog.emoji_leaderboard, commands.HybridCommand)
    assert isinstance(metrics.Metrics.metrics_summary, commands.HybridCommand)
    assert isinstance(voice_admin_cog.VoiceAdminCog.voice, commands.HybridCommand)
    assert isinstance(moderation.ModerationCog.warn, commands.HybridCommand)
    assert isinstance(notes_cog.NotesCog.notes, commands.HybridCommand)
    assert isinstance(reminder_cog.ReminderCog.unremind, commands.HybridCommand)
    for cog_cls in _all_hybrid_classes():
        for name in dir(cog_cls):
            if name.startswith("_"):
                continue
            attr = getattr(cog_cls, name)
            if isinstance(attr, commands.HybridCommand):
                assert attr.app_command is not None
                assert attr.description or attr.help


def test_key_hybrid_commands_expose_choices_and_autocomplete():
    def param(command, name):
        return next(
            parameter
            for parameter in command.app_command.parameters
            if parameter.name == name
        )

    assert param(misc.MiscCog.roll_dice, "dice_notation").autocomplete is not None
    assert param(misc.MiscCog.help, "arg").autocomplete is not None
    assert param(quotes.QuoteCog.quote, "arg").autocomplete is not None
    assert param(quotes.QuoteCog.pinquote, "id").autocomplete is not None
    assert param(macro.MacroCog.showmacro, "name").autocomplete is not None
    assert param(macro.MacroCog.editmacro, "field").autocomplete is not None
    assert param(poll.PollCog.poll, "duration").autocomplete is not None
    assert param(reminder_cog.ReminderCog.unremind, "reminder_id").autocomplete is not None
    assert param(notes_cog.NotesCog.notes, "args").autocomplete is not None
    assert param(memory_cog.MemoryCog.memory, "arg").autocomplete is not None
    assert param(preferences_cog.PreferencesCog.timezone_command, "name").autocomplete is not None
    assert param(preferences_cog.PreferencesCog.language_command, "value").autocomplete is not None
    assert param(server_config_cog.ServerConfigCog.config, "key").autocomplete is not None
    assert param(server_config_cog.ServerConfigCog.retention, "data_type").autocomplete is not None
    assert param(server_config_cog.ServerConfigCog.sweep, "target").autocomplete is not None
    assert param(moderation.ModerationCog.timeout, "duration").autocomplete is not None
    assert param(emoji.EmojiUsageCog.emojidaily, "days").autocomplete is not None
    assert param(emoji.EmojiUsageCog.emojirange, "start").autocomplete is not None
    assert param(faction.FactionCog.joinfaction, "faction_name").autocomplete is not None
    assert param(faction.FactionCog.factionscore, "action").autocomplete is not None
    assert param(adventure.Adventure.adventure, "action").autocomplete is not None
    assert param(adventure.Adventure.adventure, "difficulty").autocomplete is not None
    assert param(leveling.Leveling.adminxp, "action").autocomplete is not None
    assert param(metrics.Metrics.metrics_summary, "filters").autocomplete is not None
    assert param(metrics.Metrics.emoji_trends, "emoji_char").autocomplete is not None
    assert param(voice_admin_cog.VoiceAdminCog.voice, "args").autocomplete is not None


def test_hybrid_commands_keep_permission_and_guild_checks():
    def required(command):
        perms = {}
        for check in command.checks:
            predicate = getattr(check, "predicate", None) or check
            code = getattr(predicate, "__code__", None)
            closure = getattr(predicate, "__closure__", None)
            if not code or not closure:
                continue
            for var, cell in zip(code.co_freevars, closure):
                if var == "perms":
                    perms.update(cell.cell_contents)
        return perms

    assert required(quotes.QuoteCog.pinquote).get("manage_messages") is True
    assert required(server_config_cog.ServerConfigCog.config).get("manage_guild") is True
    assert required(moderation.ModerationCog.warn).get("manage_messages") is True
    assert required(moderation.ModerationCog.ban).get("ban_members") is True
    assert required(faction.FactionCog.endwar).get("manage_guild") is True
    assert required(misc.MiscCog.health).get("manage_messages") is True
    for command in (
        server_config_cog.ServerConfigCog.config,
        moderation.ModerationCog.warn,
        faction.FactionCog.endwar,
    ):
        predicates = [
            getattr(check, "predicate", None) or check
            for check in command.checks
        ]
        assert any(
            getattr(predicate, "__name__", "") == "predicate"
            or "guild" in str(predicate)
            for predicate in predicates
        )


def test_both_bots_register_hybrid_commands_in_prefix_and_tree(tmp_path, monkeypatch):
    monkeypatch.setattr(quotes, "QUOTE_DB", tmp_path / "quotes.db")
    monkeypatch.setattr(macro, "MACRO_DB", tmp_path / "macros.db")

    async def scenario():
        for bot_cls, prefix in ((DerfBot, "!"), (NicBot, "#")):
            bot = bot_cls()
            try:
                assert bot.command_prefix == prefix
                await bot.add_cog(misc.MiscCog(bot))
                await bot.add_cog(quotes.QuoteCog(bot))
                await bot.add_cog(macro.MacroCog(bot))
                await bot.add_cog(preferences_cog.PreferencesCog(bot))
                await bot.add_cog(memory_cog.MemoryCog(bot))
                for name in ("help", "about", "roll", "quote", "addmacro", "language", "memory"):
                    command = bot.get_command(name)
                    assert isinstance(command, commands.HybridCommand), name
                    tree_command = bot.tree.get_command(name)
                    assert tree_command is not None, name
                assert bot.get_command("version") is bot.get_command("about")
                assert bot.get_command("q") is bot.get_command("quote")
                quote_param = next(
                    parameter
                    for parameter in bot.tree.get_command("quote").parameters
                    if parameter.name == "arg"
                )
                assert quote_param.autocomplete is not None
            finally:
                for cog_name in ("QuoteCog", "MacroCog"):
                    cog = bot.get_cog(cog_name)
                    if cog is not None:
                        cog.cog_unload()
                await bot.close()

    asyncio.run(scenario())


def test_app_command_invocation_uses_hybrid_callback_and_ctx():
    cog = misc.MiscCog(SimpleNamespace(name="derfbot", persona="derf", latency=0.123))
    command = cog.about
    interaction = _fake_interaction(
        namespace=SimpleNamespace(),
        command_failed=False,
    )
    fake_bot = SimpleNamespace(
        _before_invoke=None,
        _after_invoke=None,
        can_run=AsyncMock(return_value=True),
        dispatch=Mock(),
    )
    ctx = SimpleNamespace(
        bot=fake_bot,
        interaction=interaction,
        author=SimpleNamespace(id=42),
        guild=SimpleNamespace(id=1),
        channel=SimpleNamespace(id=10),
        message=SimpleNamespace(content=""),
        prefix="/",
        command_failed=False,
        send=AsyncMock(),
    )
    interaction._baton = ctx
    fake_bot.get_context = AsyncMock(return_value=ctx)
    interaction.client = fake_bot
    command.app_command.binding = cog

    async def scenario():
        await command.app_command._invoke_with_namespace(
            interaction, SimpleNamespace()
        )

    asyncio.run(scenario())
    assert ctx.send.await_args is not None
    assert "Persona:" in ctx.send.await_args.args[0]


def test_prefix_callback_dispatch_still_works_for_hybrid_commands(tmp_path, monkeypatch):
    monkeypatch.setattr(quotes, "QUOTE_DB", tmp_path / "quotes.db")
    cog = quotes.QuoteCog(None)
    try:
        ctx = SimpleNamespace(
            guild=SimpleNamespace(id=1),
            channel=SimpleNamespace(id=10, send=AsyncMock()),
            author=SimpleNamespace(id=42, display_name="Author", mention="<@42>"),
            prefix="!",
            send=AsyncMock(),
        )
        asyncio.run(quotes.QuoteCog.addquote.callback(cog, ctx, text="Alex | hello"))
        assert "Quote added" in ctx.send.await_args.args[0]
        ctx.send.reset_mock()
        asyncio.run(quotes.QuoteCog.quote.callback(cog, ctx, "1"))
        assert "hello" in ctx.send.await_args.args[0]
    finally:
        cog.cog_unload()


def test_config_prefix_raw_tokens_keep_multiword_values(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "GUILD_ID", "1")
    cog = server_config_cog.ServerConfigCog(None)
    ctx = SimpleNamespace(
        guild=SimpleNamespace(id=1, roles=[]),
        channel=SimpleNamespace(id=10),
        author=SimpleNamespace(id=42, display_name="Admin"),
        prefix="!",
        interaction=None,
        message=SimpleNamespace(
            content='!config set level_roles {"10": 555, "5": 55}'
        ),
        send=AsyncMock(),
    )
    asyncio.run(cog.config.callback(cog, ctx, "set", "level_roles", None))
    assert "set to" in ctx.send.await_args.args[0]
    from bot import server_config

    assert server_config.get_level_role_overrides(1) == {5: 55, 10: 555}


def test_autocomplete_helpers_are_bounded_and_clipped():
    choices = slash.filter_choices(
        [(f"choice {i}", f"value {i}") for i in range(100)], ""
    )
    assert len(choices) == 25
    assert all(len(choice.name) <= 100 for choice in choices)
    clipped = slash.filter_choices([("x" * 150, "y" * 150)], "")
    assert len(clipped[0].name) <= 100 and len(clipped[0].value) <= 100
    int_choices = slash.filter_int_choices([("one", 1), ("two", "2"), ("bad", "x")], "")
    assert [choice.value for choice in int_choices] == [1, 2]


def test_autocomplete_queries_existing_stores_and_filters(tmp_path, monkeypatch):
    monkeypatch.setattr(quotes, "QUOTE_DB", tmp_path / "quotes.db")
    quote_cog = quotes.QuoteCog(None)
    macro_path = tmp_path / "macros.db"
    monkeypatch.setattr(macro, "MACRO_DB", macro_path)
    macro_cog = macro.MacroCog(None)
    try:
        ctx = SimpleNamespace(
            guild=SimpleNamespace(id=1),
            channel=SimpleNamespace(id=10, send=AsyncMock()),
            author=SimpleNamespace(id=42, display_name="Author", mention="<@42>"),
            prefix="!",
            send=AsyncMock(),
        )
        asyncio.run(quotes.QuoteCog.addquote.callback(quote_cog, ctx, text="Alex | target"))
        asyncio.run(
            macro.MacroCog.addmacro.callback(
                macro_cog,
                SimpleNamespace(
                    guild=SimpleNamespace(id=1),
                    author=SimpleNamespace(id=42, display_name="Author"),
                    send=AsyncMock(),
                ),
                "hello",
                response="world",
            )
        )
        interaction = _fake_interaction()
        asyncio.run(quote_cog.quote_arg_autocomplete(interaction, "pin"))
        choices = interaction.response.autocomplete.await_args.kwargs["choices"]
        assert [choice.value for choice in choices] == ["pinned"]

        interaction.response.autocomplete.reset_mock()
        asyncio.run(quote_cog.quote_id_autocomplete(interaction, ""))
        choices = interaction.response.autocomplete.await_args.kwargs["choices"]
        assert choices[0].value == 1

        interaction.response.autocomplete.reset_mock()
        asyncio.run(macro_cog.macro_name_autocomplete(interaction, "hel"))
        choices = interaction.response.autocomplete.await_args.kwargs["choices"]
        assert [choice.value for choice in choices] == ["hello"]

        interaction.response.autocomplete.reset_mock()
        config_cog = server_config_cog.ServerConfigCog(None)
        asyncio.run(config_cog.config_key_autocomplete(interaction, "chat"))
        choices = interaction.response.autocomplete.await_args.kwargs["choices"]
        assert any(choice.value == "chat_channel_id" for choice in choices)
        assert all(len(choice.name) <= 100 for choice in choices)

        interaction.response.autocomplete.reset_mock()
        prefs_cog = preferences_cog.PreferencesCog(SimpleNamespace(persona="derf"))
        asyncio.run(prefs_cog.language_value_autocomplete(interaction, "ma"))
        choices = interaction.response.autocomplete.await_args.kwargs["choices"]
        assert any(choice.value == "mr" for choice in choices)

        choices = metrics.Metrics._filter_suggestions("", ("voice", "image"))
        assert any(value == "type=voice" for value, _ in choices)
        assert any(value.startswith("days=") for value, _ in choices)
        choices = metrics.Metrics._filter_suggestions("type=im", ("voice", "image"))
        assert [value for value, _ in choices] == ["type=image"]

        interaction.response.autocomplete.reset_mock()
        emoji_cog = emoji.EmojiUsageCog.__new__(emoji.EmojiUsageCog)
        asyncio.run(emoji_cog.emojirange_date_autocomplete(interaction, ""))
        choices = interaction.response.autocomplete.await_args.kwargs["choices"]
        assert 1 <= len(choices) <= 25
        assert all(len(choice.value) == 10 for choice in choices)
    finally:
        quote_cog.cog_unload()
        macro_cog.cog_unload()


def test_voice_and_notes_autocomplete_offer_subcommands():
    async def scenario():
        interaction = _fake_interaction()
        voice_cog = voice_admin_cog.VoiceAdminCog(SimpleNamespace(command_prefix="!"))
        await voice_cog.voice_args_autocomplete(interaction, "")
        choices = interaction.response.autocomplete.await_args.kwargs["choices"]
        values = [choice.value for choice in choices]
        assert "status" in values and "join" in values and "skip" in values
        assert len(choices) <= 25

        interaction.response.autocomplete.reset_mock()
        await voice_cog.voice_args_autocomplete(interaction, "config get ")
        choices = interaction.response.autocomplete.await_args.kwargs["choices"]
        assert any(choice.value.startswith("config get ") for choice in choices)

        interaction.response.autocomplete.reset_mock()
        notes_cog_instance = notes_cog.NotesCog(SimpleNamespace(command_prefix="!"))
        await notes_cog_instance.notes_autocomplete(interaction, "de")
        choices = interaction.response.autocomplete.await_args.kwargs["choices"]
        assert any(choice.value.startswith("delete") for choice in choices)

    asyncio.run(scenario())


def test_sync_once_global_guild_scoped_and_failure_is_logged(monkeypatch, caplog):
    monkeypatch.delenv(slash.SLASH_SYNC_GUILD_ENV_VAR, raising=False)

    async def scenario():
        bot = DerfBot()
        bot.tree.sync = AsyncMock(return_value=[SimpleNamespace(name="about")])
        try:
            result = await bot._sync_app_commands()
            assert result == bot._app_sync_result
            bot.tree.sync.assert_awaited_once_with()
            await bot._sync_app_commands()
            bot.tree.sync.assert_awaited_once_with()
            assert bot._app_sync_done is True
        finally:
            await bot.close()

        scoped = NicBot()
        scoped.tree.sync = AsyncMock(return_value=[])
        monkeypatch.setenv(slash.SLASH_SYNC_GUILD_ENV_VAR, "12345")
        try:
            await scoped._sync_app_commands()
            scoped.tree.sync.assert_awaited_once()
            assert scoped.tree.sync.await_args.kwargs["guild"].id == 12345
        finally:
            await scoped.close()

        failing = BaseBot("failing", "!", "derf")
        failing.tree.sync = AsyncMock(side_effect=RuntimeError("discord down"))
        try:
            assert await failing._sync_app_commands() is None
            assert isinstance(failing._app_sync_error, RuntimeError)
            await failing._sync_app_commands()
            failing.tree.sync.assert_awaited_once()
        finally:
            await failing.close()

    caplog.set_level(logging.ERROR)
    asyncio.run(scenario())
    assert any(
        "slash.command_sync_failed" in record.getMessage()
        for record in caplog.records
    )


def test_schedule_sync_runs_once_and_does_not_block():
    async def scenario():
        bot = BaseBot("scheduled", "!", "derf")
        release = asyncio.Event()

        async def slow_sync():
            await release.wait()
            return []

        bot.tree.sync = AsyncMock(side_effect=slow_sync)
        try:
            first = bot.schedule_app_command_sync()
            second = bot.schedule_app_command_sync()
            assert first is second
            assert first is not None and not first.done()
            await asyncio.sleep(0)
            bot.tree.sync.assert_awaited_once_with()
            release.set()
            await asyncio.wait_for(first, timeout=1)
            assert bot._app_sync_done is True
            assert bot.schedule_app_command_sync() is first
            bot.tree.sync.assert_awaited_once_with()
        finally:
            await bot.close()

    asyncio.run(scenario())


def test_app_command_error_handler_sends_friendly_ephemeral_message(caplog):
    async def scenario():
        bot = BaseBot("errors", "!", "derf")
        try:
            interaction = _fake_interaction()
            await bot.on_app_command_error(
                interaction, app_commands.CheckFailure("denied")
            )
            interaction.response.send_message.assert_awaited_once()
            call = interaction.response.send_message.await_args
            assert "don't have permission" in call.args[0]
            assert call.kwargs["ephemeral"] is True
        finally:
            await bot.close()

    caplog.set_level(logging.ERROR)
    asyncio.run(scenario())



def test_on_ready_schedules_one_sync_per_bot_across_reconnects(monkeypatch):
    from bot import bots

    async def base_on_ready(self):
        return None

    monkeypatch.setattr(bots.BaseBot, "on_ready", base_on_ready)

    async def scenario():
        for bot_cls, extensions in (
            (DerfBot, bots.EXTENTIONS),
            (NicBot, bots.NIC_EXTENTIONS),
        ):
            bot = bot_cls()
            try:
                bot._workers_started = False
                bot._BotBase__extensions = {name: object() for name in extensions}
                bot.get_cog = Mock(return_value=object())
                bot.voice_session.reconcile = AsyncMock()
                bot.spawn_workers = Mock()
                bot.tree.sync = AsyncMock(return_value=[])
                bot._app_sync_started = False
                bot._app_sync_done = False
                bot._app_sync_error = None
                bot._app_sync_result = None
                bot._app_sync_task = None

                await bot.on_ready()
                await bot.on_ready()
                await bot._app_sync_task
                bot.tree.sync.assert_awaited_once_with()
                assert bot._app_sync_done is True
            finally:
                await bot.close()

    asyncio.run(scenario())


def test_slash_poll_accepts_typed_question_options_and_duration():
    cog = poll.PollCog(None)
    message = SimpleNamespace(edit=AsyncMock())

    async def scenario():
        try:
            ctx = SimpleNamespace(
                author=SimpleNamespace(id=42),
                interaction=_fake_interaction(),
                send=AsyncMock(return_value=message),
            )
            await cog.poll.callback(
                cog,
                ctx,
                question="Lunch?",
                options="Pizza, Tacos",
                duration="2m",
            )
            view = ctx.send.await_args.kwargs["view"]
            assert view.question == "Lunch?"
            assert view.options == ["Pizza", "Tacos"]
            assert view.duration == 120
        finally:
            await cog.cog_unload()

    asyncio.run(scenario())
