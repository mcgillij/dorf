"""Tests for per-persona configuration, prompt versions and selection."""

import asyncio
import inspect
import os
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest
from discord.ext import commands

from bot import lms, misc, personas, prompts, utilities
from bot.workers import audio_worker


@pytest.fixture(autouse=True)
def isolated_persona_state(monkeypatch):
    monkeypatch.delenv(personas.CONFIG_ENV_VAR, raising=False)
    for key in list(os.environ):
        if key.startswith(personas.PERSONA_ENV_PREFIX) and key != personas.CONFIG_ENV_VAR:
            monkeypatch.delenv(key, raising=False)
    prompts.reload_prompts()
    personas.clear_persona_cache()
    yield
    prompts.reload_prompts()
    personas.clear_persona_cache()


def _write_override(tmp_path, text):
    path = tmp_path / "personas.toml"
    path.write_text(text, encoding="utf-8")
    return path


def _make_context(*, prefix="!", author_id=42, manage_messages=False):
    return SimpleNamespace(
        guild=SimpleNamespace(id=1),
        channel=SimpleNamespace(id=10),
        author=SimpleNamespace(
            id=author_id,
            display_name="Admin",
            mention="<@42>",
            bot=False,
            guild_permissions=SimpleNamespace(manage_messages=manage_messages),
        ),
        prefix=prefix,
        send=AsyncMock(),
    )


def _make_bot(**overrides):
    bot = SimpleNamespace(
        name="derfbot",
        persona="derf",
        latency=0.01,
        help_command=None,
        launch_time=None,
        llm=None,
    )
    for key, value in overrides.items():
        setattr(bot, key, value)
    return bot


def _required_permissions(cmd):
    perms = {}
    for check in cmd.checks:
        predicate = getattr(check, "predicate", None) or check
        code = getattr(predicate, "__code__", None)
        closure = getattr(predicate, "__closure__", None)
        if not code or not closure:
            continue
        for name, cell in zip(code.co_freevars, closure):
            if name == "perms":
                perms.update(cell.cell_contents)
    return perms


def test_default_persona_config_preserves_prompts_voices_and_timeouts():
    assert personas.config_path() == personas.DEFAULT_CONFIG_PATH
    assert personas.DEFAULT_CONFIG_PATH.is_file()
    assert set(personas.list_personas()) == {"derf", "nic", "summarizer"}

    derf = personas.get_persona("derf")
    assert derf.prompt == "derf"
    assert derf.voice == "am_adam"
    assert derf.model is None
    assert derf.timeout_s == 120.0
    assert derf.max_spoken_chars == 2000
    assert derf.session_mode == "auto"
    assert derf.generation.as_lmstudio_config() == {}

    nic = personas.get_persona("nic")
    assert nic.prompt == "nic"
    assert nic.voice == "af_nicole"
    assert nic.model is None
    assert nic.timeout_s == 120.0

    summarizer = personas.get_persona("summarizer")
    assert summarizer.prompt == "summarizer"
    assert summarizer.session_mode == "stateless"


def test_default_prompts_and_version_metadata():
    for name in ("derf", "nic", "summarizer"):
        text = prompts.load_prompt(name)
        info = prompts.prompt_info(name)
        digest = sha256(text.encode("utf-8")).hexdigest()
        assert info.name == name
        assert info.sha256 == digest
        assert info.version == digest[: prompts.PROMPT_VERSION_LENGTH]
        assert info.chars == len(text)

    wrapper_prompts = {
        "translate_to_indian": "indian marathi language",
        "translate_from_indian": "to english",
        "qa_insult": "QA skills",
        "summarize_context": "bullet points",
    }
    for name, marker in wrapper_prompts.items():
        assert marker in prompts.load_prompt(name)


def test_prompt_reload_clears_cache_and_changes_version(tmp_path, monkeypatch):
    monkeypatch.setattr(prompts, "PROMPT_DIR", tmp_path)
    (tmp_path / "derf.txt").write_text("first prompt", encoding="utf-8")
    prompts.reload_prompts()

    first = prompts.load_prompt("derf")
    first_info = prompts.prompt_info("derf")
    assert first == "first prompt"
    assert first_info.sha256 == sha256(b"first prompt").hexdigest()

    (tmp_path / "derf.txt").write_text("second prompt", encoding="utf-8")
    # Cached text/version remain until reload.
    assert prompts.load_prompt("derf") == "first prompt"
    assert prompts.prompt_info("derf").version == first_info.version

    prompts.reload_prompts()
    assert prompts.load_prompt("derf") == "second prompt"
    second_info = prompts.prompt_info("derf")
    assert second_info.version != first_info.version


@pytest.mark.parametrize(
    "toml_text, expected",
    [
        ("[personas.derf]\ntimeout_s = -1\n", "timeout_s"),
        ("[personas.derf]\ntimeout_s = 0\n", "timeout_s"),
        ("[personas.derf]\nmax_spoken_chars = 0\n", "max_spoken_chars"),
        ("[personas.derf]\nsession_mode = \"always\"\n", "session_mode"),
        ("[personas.derf]\nbogus = 1\n", "unknown field"),
        ("[personas.derf]\nprompt = \"missing-prompt\"\n", "prompt"),
        ("[personas.derf]\nprompt = \"../derf\"\n", "prompt"),
        ("[personas.derf]\nvoice = \"\"\n", "voice"),
        ("[personas.derf]\nmodel = 42\n", "model"),
        ("[personas.derf]\n[personas.derf.generation]\ntemperature = 3.0\n", "temperature"),
        ("[personas.derf]\n[personas.derf.generation]\nmax_tokens = 0\n", "max_tokens"),
        ("[personas.derf]\n[personas.derf.generation]\nbogus = 1\n", "generation"),
        ("[personas]\n", "missing non-empty [personas]"),
        ("[other]\nx = 1\n", "unknown top-level"),
        ("not = [toml\n", "invalid persona config"),
    ],
)
def test_invalid_persona_config_raises_clear_error(tmp_path, monkeypatch, toml_text, expected):
    path = _write_override(tmp_path, toml_text)
    monkeypatch.setenv(personas.CONFIG_ENV_VAR, str(path))
    with pytest.raises(personas.PersonaConfigError) as excinfo:
        personas.get_persona("derf")
    assert expected in str(excinfo.value)


def test_missing_env_config_path_errors(tmp_path, monkeypatch):
    missing = tmp_path / "absent.toml"
    monkeypatch.setenv(personas.CONFIG_ENV_VAR, str(missing))
    with pytest.raises(personas.PersonaConfigError, match="not found"):
        personas.get_persona("derf")


def test_env_config_path_overlays_defaults(tmp_path, monkeypatch):
    path = _write_override(
        tmp_path,
        """
[personas.derf]
model = "local/derf-gguf"
voice = "voice-from-file"
timeout_s = 7.5
workspace = "workspace-a"
[personas.derf.generation]
temperature = 0.4
""",
    )
    monkeypatch.setenv(personas.CONFIG_ENV_VAR, str(path))
    derf = personas.get_persona("derf")
    assert derf.prompt == "derf"
    assert derf.model == "local/derf-gguf"
    assert derf.voice == "voice-from-file"
    assert derf.timeout_s == 7.5
    assert derf.max_spoken_chars == 2000
    assert derf.workspace == "workspace-a"
    assert derf.generation.temperature == 0.4
    assert derf.generation.max_tokens is None
    # Untouched personas still come from the tracked defaults.
    assert personas.get_persona("nic").voice == "af_nicole"


def test_env_field_overrides(tmp_path, monkeypatch):
    path = _write_override(
        tmp_path,
        """
[personas.derf]
model = "file-model"
""",
    )
    monkeypatch.setenv(personas.CONFIG_ENV_VAR, str(path))
    monkeypatch.setenv("DORF_PERSONA_DERF_MODEL", "env-model")
    monkeypatch.setenv("DORF_PERSONA_DERF_TIMEOUT_S", "42.5")
    monkeypatch.setenv("DORF_PERSONA_DERF_TEMPERATURE", "0.25")
    derf = personas.get_persona("derf")
    assert derf.model == "env-model"
    assert derf.timeout_s == 42.5
    assert derf.generation.temperature == 0.25


def test_invalid_env_field_override_errors(tmp_path, monkeypatch):
    monkeypatch.setenv("DORF_PERSONA_DERF_TIMEOUT_S", "not-a-number")
    with pytest.raises(personas.PersonaConfigError, match="timeout_s"):
        personas.get_persona("derf")


def test_reload_picks_up_file_changes_and_invalid_reload_keeps_old(tmp_path, monkeypatch):
    path = _write_override(tmp_path, "[personas.derf]\nmodel = \"model-one\"\n")
    monkeypatch.setenv(personas.CONFIG_ENV_VAR, str(path))
    assert personas.get_persona("derf").model == "model-one"

    path.write_text("[personas.derf]\nmodel = \"model-two\"\n", encoding="utf-8")
    # Still cached until reload.
    assert personas.get_persona("derf").model == "model-one"
    personas.reload_personas()
    assert personas.get_persona("derf").model == "model-two"

    path.write_text("[personas.derf]\ntimeout_s = -10\n", encoding="utf-8")
    with pytest.raises(personas.PersonaConfigError):
        personas.reload_personas()
    assert personas.get_persona("derf").model == "model-two"


def test_set_persona_field_validates_and_in_memory_override_clears_on_reload():
    updated = personas.set_persona_field("derf", "voice", "custom-voice")
    assert updated.voice == "custom-voice"
    assert personas.get_persona("derf").voice == "custom-voice"

    updated = personas.set_persona_field("derf", "temperature", "0.3")
    assert updated.generation.temperature == 0.3
    updated = personas.set_persona_field("derf", "max_tokens", 128)
    assert updated.generation.max_tokens == 128
    assert updated.generation.as_lmstudio_config() == {
        "temperature": 0.3,
        "maxTokens": 128,
    }

    with pytest.raises(personas.PersonaConfigError):
        personas.set_persona_field("derf", "timeout_s", "-1")
    with pytest.raises(personas.PersonaConfigError):
        personas.set_persona_field("derf", "unknown_field", "x")
    with pytest.raises(personas.PersonaNotFoundError):
        personas.set_persona_field("nobody", "voice", "x")
    # Failed writes did not change the previous override.
    assert personas.get_persona("derf").voice == "custom-voice"

    personas.reload_personas()
    assert personas.get_persona("derf").voice == "am_adam"
    assert personas.get_persona("derf").generation.temperature is None


def test_llm_client_uses_persona_model_timeout_generation_and_length(tmp_path, monkeypatch):
    path = _write_override(
        tmp_path,
        """
[personas.derf]
model = "derf-model"
timeout_s = 7.5
max_spoken_chars = 5
session_mode = "stateless"
[personas.derf.generation]
temperature = 0.2
max_tokens = 32
""",
    )
    monkeypatch.setenv(personas.CONFIG_ENV_VAR, str(path))
    captured = []

    async def fake_respond(chat, **kwargs):
        captured.append((chat, kwargs))
        return "abcdefghij"

    monkeypatch.setattr(utilities.lms, "respond_chat", fake_respond)
    monkeypatch.setattr(
        utilities.history,
        "load_history",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("no history")),
    )
    monkeypatch.setattr(
        utilities.history,
        "record_exchange",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("no history")),
    )
    client = utilities.LLMClient("derf")
    assert client.model == "derf-model"
    assert client.timeout_s == 7.5
    assert client.max_spoken_chars == 5
    assert client.session_mode == "stateless"
    assert client.workspace is None or client.workspace == ""
    assert client.generation.temperature == 0.2
    assert client.generation.max_tokens == 32

    result = asyncio.run(client.get_response("hello", conversation_id="conv"))
    assert result == "abcde"
    assert len(captured) == 1
    assert captured[0][1] == {
        "timeout": 7.5,
        "model_key": "derf-model",
        "config": {"temperature": 0.2, "maxTokens": 32},
    }


def test_llm_client_default_config_keeps_legacy_call_shape(monkeypatch):
    captured = []

    async def fake_respond(chat, **kwargs):
        captured.append(kwargs)
        return "ok"

    monkeypatch.setattr(utilities.lms, "respond_chat", fake_respond)
    client = utilities.LLMClient("nic")
    assert client.prompt_name == "nic"
    assert client.voice == "af_nicole"
    assert client.prompt_version == prompts.prompt_info("nic").version
    assert asyncio.run(client.get_response("hello")) == "ok"
    assert captured == [{"timeout": 120.0}]


def test_summarizer_uses_its_own_persona_config(tmp_path, monkeypatch):
    path = _write_override(
        tmp_path,
        """
[personas.summarizer]
model = "summarizer-model"
timeout_s = 5.0
max_spoken_chars = 20
""",
    )
    monkeypatch.setenv(personas.CONFIG_ENV_VAR, str(path))
    captured = []

    async def fake_respond(chat, **kwargs):
        captured.append(kwargs)
        return "summary text"

    monkeypatch.setattr(utilities.lms, "respond_chat", fake_respond)
    client = utilities.LLMClient("derf")
    assert asyncio.run(client.get_summarizer_response("long input")) == "summary text"
    assert captured == [{"timeout": 5.0, "model_key": "summarizer-model"}]


def test_get_model_caches_by_model_name(monkeypatch):
    calls = []

    class FakeModel:
        def __init__(self, key):
            self.key = key

    def fake_llm(*args):
        calls.append(args)
        key = args[0] if args else None
        return FakeModel(key)

    monkeypatch.setattr(lms.lms, "llm", fake_llm)
    lms.clear_model_cache()
    try:
        async def scenario():
            default = await lms.get_model()
            assert await lms.get_model() is default
            one = await lms.get_model("model-one")
            assert await lms.get_model("model-one") is one
            two = await lms.get_model("model-two")
            assert two is not one
            return default, one, two

        default, one, two = asyncio.run(scenario())
        assert default.key is None
        assert one.key == "model-one"
        assert two.key == "model-two"
        assert calls == [(), ("model-one",), ("model-two",)]
    finally:
        lms.clear_model_cache()


def test_respond_chat_selects_model_and_forwards_generation_config(monkeypatch):
    model_calls = []
    respond_calls = []

    class FakeModel:
        def respond(self, chat, **kwargs):
            respond_calls.append(kwargs)
            return SimpleNamespace(content="answer")

    async def fake_get_model(*args):
        model_calls.append(args)
        return FakeModel()

    monkeypatch.setattr(lms, "get_model", fake_get_model)
    assert (
        asyncio.run(
            lms.respond_chat(
                lms.Chat("SYS"),
                timeout=3,
                model_key="model-x",
                config={"temperature": 0.2, "maxTokens": 10},
            )
        )
        == "answer"
    )
    assert model_calls == [("model-x",)]
    assert respond_calls == [{"config": {"temperature": 0.2, "maxTokens": 10}}]

    model_calls.clear()
    respond_calls.clear()
    assert asyncio.run(lms.respond_chat(lms.Chat("SYS"))) == "answer"
    assert model_calls == [()]
    assert respond_calls == [{}]


def test_prompt_wrappers_use_tracked_prompts(monkeypatch):
    seen = []

    class FakeModel:
        def respond(self, chat, on_message=None):
            seen.append(chat)
            return "wrapped"

    model = FakeModel()
    assert asyncio.run(lms.wrap_model_to_indian_translate(model, "hello")) == "wrapped"
    assert asyncio.run(lms.wrap_model_qa_insult(model)) == "wrapped"
    assert asyncio.run(lms.wrap_model_from_indian_translate(model, "namaskar")) == "wrapped"
    assert asyncio.run(lms.wrap_model(model, "query")) == "wrapped"

    system_prompts = []
    user_texts = []
    for chat in seen:
        messages = chat._get_history()["messages"]
        system_prompts.append(messages[0]["content"][0]["text"])
        user_texts.append(
            [
                part["text"]
                for entry in messages[1:]
                for part in entry["content"]
            ]
        )
    assert system_prompts == [
        prompts.load_prompt("translate_to_indian"),
        prompts.load_prompt("qa_insult"),
        prompts.load_prompt("translate_from_indian"),
        prompts.load_prompt("summarize_context"),
    ]
    assert user_texts[0] == ["hello"]
    assert user_texts[1] == []
    assert user_texts[2] == ["namaskar"]
    assert user_texts[3] == ["query"]


def test_audio_tasks_use_configured_persona_voice_and_length(tmp_path, monkeypatch):
    calls = []

    async def fake_audio_task(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(audio_worker, "audio_task", fake_audio_task)
    asyncio.run(audio_worker.derf_audio_task(None))
    asyncio.run(audio_worker.nic_audio_task(None))
    assert calls[-2]["tts_voice"] == "am_adam"
    assert calls[-1]["tts_voice"] == "af_nicole"

    path = _write_override(
        tmp_path,
        """
[personas.derf]
voice = "voice-derf"
max_spoken_chars = 4
[personas.nic]
voice = "voice-nic"
""",
    )
    monkeypatch.setenv(personas.CONFIG_ENV_VAR, str(path))
    personas.reload_personas()
    asyncio.run(audio_worker.derf_audio_task(None))
    asyncio.run(audio_worker.nic_audio_task(None))
    assert calls[-2]["tts_voice"] == "voice-derf"
    assert calls[-1]["tts_voice"] == "voice-nic"
    assert audio_worker._spoken_text("abcdefgh", "derf") == "abcd"
    assert audio_worker.resolve_tts_voice("missing", "fallback") == "fallback"


def test_persona_admin_command_permissions_and_required_fields():
    bot = _make_bot()
    cog = misc.MiscCog(bot)
    cmd = cog.persona
    assert "personas" in cmd.aliases
    assert _required_permissions(cmd).get("manage_messages") is True
    doc = inspect.cleandoc(cmd.help)
    assert "persona show [name]" in doc
    assert "persona reload" in doc
    assert "persona set <name> <field> <value>" in doc
    assert "in-memory" in doc

    check = cmd.checks[0]
    predicate = getattr(check, "predicate", None) or check
    admin_ctx = _make_context(manage_messages=True)
    assert asyncio.run(predicate(admin_ctx)) is True

    monkeypatch_owner = "42"
    old_owner = misc.config.OWNER_DISCORD_ID
    misc.config.OWNER_DISCORD_ID = monkeypatch_owner
    try:
        owner_ctx = _make_context(author_id=42, manage_messages=False)
        assert asyncio.run(predicate(owner_ctx)) is True
        other_ctx = _make_context(author_id=99, manage_messages=False)
        with pytest.raises(commands.MissingPermissions):
            asyncio.run(predicate(other_ctx))
    finally:
        misc.config.OWNER_DISCORD_ID = old_owner


def test_persona_admin_show_set_reload_and_errors(tmp_path, monkeypatch):
    bot = _make_bot()
    cog = misc.MiscCog(bot)
    ctx = _make_context()

    asyncio.run(cog.persona.callback(cog, ctx, "show", "derf"))
    text = ctx.send.await_args.args[0]
    assert "**Persona `derf`** (active)" in text
    assert prompts.prompt_info("derf").version in text
    assert "Voice: `am_adam`" in text
    assert "Model: `LM Studio default`" in text
    assert "Timeout: `120s`" in text
    assert "Max spoken chars: `2000`" in text
    assert "Birthright" not in text  # prompt body is not exposed

    ctx.send.reset_mock()
    asyncio.run(cog.persona.callback(cog, ctx, "show", "nic"))
    text = ctx.send.await_args.args[0]
    assert "Voice: `af_nicole`" in text
    assert "Persona `nic`" in text and "active" not in text

    ctx.send.reset_mock()
    asyncio.run(cog.persona.callback(cog, ctx, "set", "derf", "voice", "custom-voice"))
    text = ctx.send.await_args.args[0]
    assert "custom-voice" in text
    assert "in-memory only" in text
    assert personas.get_persona("derf").voice == "custom-voice"

    ctx.send.reset_mock()
    asyncio.run(cog.persona.callback(cog, ctx, "show"))
    assert "custom-voice" in ctx.send.await_args.args[0]

    ctx.send.reset_mock()
    asyncio.run(cog.persona.callback(cog, ctx, "set", "derf", "timeout_s", "-1"))
    assert "Could not set persona" in ctx.send.await_args.args[0]
    assert personas.get_persona("derf").timeout_s == 120.0

    ctx.send.reset_mock()
    asyncio.run(cog.persona.callback(cog, ctx, "set", "derf", "bogus", "1"))
    assert "Could not set persona" in ctx.send.await_args.args[0]

    ctx.send.reset_mock()
    asyncio.run(cog.persona.callback(cog, ctx, "reload"))
    text = ctx.send.await_args.args[0]
    assert "reloaded" in text
    assert prompts.prompt_info("derf").version in text
    assert personas.get_persona("derf").voice == "am_adam"

    ctx.send.reset_mock()
    asyncio.run(cog.persona.callback(cog, ctx))
    text = "\n".join(call.args[0] for call in ctx.send.await_args_list)
    assert "derf" in text and "nic" in text and "summarizer" in text

    # Invalid reload is reported without crashing and keeps prior config.
    path = _write_override(tmp_path, "[personas.derf]\ntimeout_s = -1\n")
    monkeypatch.setenv(personas.CONFIG_ENV_VAR, str(path))
    ctx.send.reset_mock()
    asyncio.run(cog.persona.callback(cog, ctx, "reload"))
    assert "Persona reload failed" in ctx.send.await_args.args[0]
    assert personas.get_persona("derf").voice == "am_adam"


def test_invalid_persona_show_reports_bounded_error(tmp_path, monkeypatch):
    path = _write_override(tmp_path, "[personas.derf]\ntimeout_s = -1\n")
    monkeypatch.setenv(personas.CONFIG_ENV_VAR, str(path))
    cog = misc.MiscCog(_make_bot())
    ctx = _make_context()
    asyncio.run(cog.persona.callback(cog, ctx, "show", "derf"))
    text = ctx.send.await_args.args[0]
    assert "Persona config error" in text
    assert len(text) <= 350


def test_health_embed_includes_active_persona_prompt_model_and_voice(monkeypatch):
    cog = misc.MiscCog(_make_bot(persona="nic", name="nic_bot"))
    ctx = _make_context()
    snapshot = {
        "redis": {"ok": True, "latency_ms": 1, "error": None},
        "api": {"ok": True, "status": "ok", "redis": True, "latency_ms": 1},
        "whisper": {"ok": True, "status_code": 200},
        "workers": {},
        "queues": {},
        "deadletters": {},
        "tts": {"provider": "kokoro", "ready": {}, "error": {}},
    }
    monkeypatch.setattr(misc, "collect_infra_health", lambda *a, **k: snapshot)
    monkeypatch.setattr(
        cog,
        "_discord_status",
        lambda ctx=None: {"latency_ms": 1, "connected": True, "voice": {}},
    )
    asyncio.run(cog.health.callback(cog, ctx))
    embed = ctx.send.await_args.kwargs["embed"]
    fields = {field.name: field.value for field in embed.fields}
    persona_field = fields["Persona"]
    assert "Active: `nic`" in persona_field
    assert f"Prompt: `nic` v`{prompts.prompt_info('nic').version}`" in persona_field
    assert "Voice: `af_nicole`" in persona_field
    assert "Model: `LM Studio default`" in persona_field
    assert len(persona_field) <= 1024
    assert isinstance(embed, discord.Embed)
