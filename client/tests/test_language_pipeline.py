import asyncio
import json
import logging
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot import (
    config,
    language,
    lms,
    preferences,
    preferences_cog,
    server_config,
    translate,
)
from bot.migrations import apply_migrations
from bot.pipelines import unified
from bot.voice_jobs import SpeechRequest, TTSJob, VoiceRoom
from bot.workers import process_response_worker as worker


class FakeAsyncRedis:
    def __init__(self):
        self.data = {}
        self.ttls = {}

    async def exists(self, key):
        return key in self.data

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value, ex=None, nx=False):
        if nx and key in self.data:
            return None
        self.data[key] = value
        if ex is not None:
            self.ttls[key] = ex
        return True

    async def delete(self, *keys):
        removed = 0
        for key in keys:
            if key in self.data:
                del self.data[key]
                removed += 1
        return removed

    async def eval(self, script, count, *args):
        if script == worker._PUBLISH_SPEECH:
            keys = args[:count]
            argv = args[count:]
            self.data[keys[1]] = argv[1]
            return 1
        return 1


def _queue(name="response_queue", fake=None):
    return SimpleNamespace(
        name=name,
        stage="text_response",
        redis=fake or FakeAsyncRedis(),
        inflight=f"{name}:inflight",
        settle=AsyncMock(),
    )


@pytest.fixture
def prefs_db(tmp_path, monkeypatch):
    path = tmp_path / "preferences.db"
    monkeypatch.delenv("PREFERENCES_DB", raising=False)
    monkeypatch.setattr(preferences, "PREFERENCES_DB", path)
    return path


def _bot(response="Hello"):
    return SimpleNamespace(
        llm=SimpleNamespace(get_response=AsyncMock(return_value=response)),
        persona="derf",
    )


def test_language_catalog_validation_resolution_and_detection():
    assert language.validate_language(" EN-us ") == "en-US"
    assert language.validate_language_preference("") == "auto"
    assert language.validate_language_preference(None) == "auto"
    assert language.validate_language_preference("marathi") == "mr"
    for bad in ("zz", "en--US", 42, [], "x" * 100):
        with pytest.raises(ValueError):
            language.validate_language(bad)
    with pytest.raises(ValueError):
        language.validate_language("auto", allow_auto=False)

    assert language.resolve_effective_language("mr", "en", "fr") == ("mr", "request")
    assert language.resolve_effective_language("auto", "en", "fr") == ("auto", "request")
    assert language.resolve_effective_language(None, "en", "fr") == ("en", "user")
    assert language.resolve_effective_language(None, "auto", "fr") == ("fr", "guild")
    assert language.resolve_effective_language(None, None, "auto") == ("auto", "auto")

    assert language.detect_language("Hello, how are you?") == "en"
    assert language.detect_language("नमस्कार, तू कसा आहेस?") == "mr"
    assert language.detect_language(
        "Image generated: /tmp/a/a/test/image.png (status: ok, 80 bytes)"
    ) == "en"
    assert language.detect_language("Это тест") == "ru"
    assert language.detect_language("こんにちは") == "ja"
    assert language.detect_language("Hola, ¿cómo estás?") == "es"

    plan = language.plan_language("नमस्कार", requested=None, user_preference=None)
    assert plan.effective == "auto"
    assert plan.input_language == "mr"
    assert plan.target_language == "mr"
    assert language.speech_language_for_plan(plan) == "mr"
    english_plan = language.plan_language("hello")
    assert english_plan.target_language == "en"
    assert language.speech_language_for_plan(english_plan) is None


def test_preferences_language_migration_preserves_old_rows(prefs_db):
    with closing(sqlite3.connect(prefs_db)) as conn, conn:
        apply_migrations(
            conn,
            preferences.PREFERENCES_MIGRATIONS[:1],
            preferences.PREFERENCES_DB_NAME,
            path=str(prefs_db),
        )
        conn.execute(
            "INSERT INTO user_preferences (user_id, timezone, units) "
            "VALUES (7, 'UTC', 'metric')"
        )
    preferences.init_preferences_db(prefs_db)
    old = preferences.get_preferences(7, db_path=prefs_db)
    assert old.timezone == "UTC"
    assert old.language == "auto"
    saved = preferences.set_preferences(7, db_path=prefs_db, language="mr")
    assert saved.language == "mr"
    assert preferences.get_preferences(7, db_path=prefs_db).language == "mr"
    with pytest.raises(ValueError):
        preferences.set_preferences(7, db_path=prefs_db, language="zz")


def test_server_config_guild_language_round_trip(tmp_path):
    path = tmp_path / "server_config.db"
    assert server_config.get_guild_language(42, db_path=path) == "auto"
    assert not path.exists()
    saved = server_config.set_guild_language(42, "mr", updated_by=9, db_path=path)
    assert saved == "mr"
    assert server_config.get_guild_language(42, db_path=path) == "mr"
    assert server_config.get_guild_language(43, db_path=path) == "auto"
    assert server_config.set_guild_language(42, "auto", db_path=path) == "auto"
    assert server_config.get_guild_language(42, db_path=path) == "auto"
    with pytest.raises(ValueError):
        server_config.set_guild_language(42, "bogus", db_path=path)


def _ctx(prefix="!", user_id=7, manage=False, guild_id=1):
    return SimpleNamespace(
        prefix=prefix,
        author=SimpleNamespace(
            id=user_id,
            display_name="Author",
            name="author",
            guild_permissions=SimpleNamespace(manage_guild=manage),
        ),
        guild=SimpleNamespace(id=guild_id) if guild_id else None,
        channel=SimpleNamespace(id=2),
        send=AsyncMock(),
        bot=SimpleNamespace(persona="derf"),
    )


def test_language_command_user_guild_permissions_and_prefs(prefs_db, monkeypatch):
    monkeypatch.setattr(config, "GUILD_ID", "1")
    cog = preferences_cog.PreferencesCog(SimpleNamespace(persona="derf"))
    ctx = _ctx()
    asyncio.run(cog.language_command.callback(cog, ctx))
    text = "\n".join(call.args[0] for call in ctx.send.await_args_list)
    assert "Your language: `auto`" in text
    assert "Server default: `auto`" in text
    ctx.send.reset_mock()

    asyncio.run(cog.language_command.callback(cog, ctx, "set", "mr"))
    assert "language is set to `mr`" in ctx.send.await_args.args[0]
    assert preferences.get_preferences(7).language == "mr"
    ctx.send.reset_mock()

    asyncio.run(cog.language_command.callback(cog, ctx, "set", "bogus"))
    assert "Unsupported language" in ctx.send.await_args.args[0]
    ctx.send.reset_mock()

    asyncio.run(cog.language_command.callback(cog, ctx, "list"))
    assert "`mr`" in ctx.send.await_args.args[0] and "`en-US`" in ctx.send.await_args.args[0]
    ctx.send.reset_mock()

    # Guild default requires Manage Server.
    asyncio.run(cog.language_command.callback(cog, ctx, "guild", "mr"))
    assert "Manage Server" in ctx.send.await_args.args[0]
    assert server_config.get_guild_language(1) == "auto"
    ctx.send.reset_mock()

    admin_ctx = _ctx(manage=True)
    asyncio.run(cog.language_command.callback(cog, admin_ctx, "guild", "mr"))
    assert "Server default language set to `mr`" in admin_ctx.send.await_args.args[0]
    assert server_config.get_guild_language(1) == "mr"
    admin_ctx.send.reset_mock()

    asyncio.run(cog.language_command.callback(cog, admin_ctx, "guild", "show"))
    text = admin_ctx.send.await_args.args[0]
    assert "Server default: `mr`" in text and "Your language: `mr`" in text
    admin_ctx.send.reset_mock()

    asyncio.run(cog.language_command.callback(cog, admin_ctx, "prefs"))
    # Unknown action is treated as a language code and rejected.
    assert "Unsupported language" in admin_ctx.send.await_args.args[0]
    admin_ctx.send.reset_mock()
    asyncio.run(cog.prefs_command.callback(cog, admin_ctx))
    prefs_text = "\n".join(call.args[0] for call in admin_ctx.send.await_args_list)
    assert "Language: `mr`" in prefs_text


def test_translate_commands_keep_old_aliases():
    cog = translate.Translate(None)
    to_english = cog.translate_to_english
    to_marathi = cog.translate_to_indian
    assert to_english.name == "to_english"
    assert {"translate_to_english", "translate_indian", "tr", "archa"} <= set(to_english.aliases)
    assert to_marathi.name == "to_marathi"
    assert {"translate_to_marathi", "translate_english", "tra", "rarcha"} <= set(
        to_marathi.aliases
    )


def test_translation_wrappers_and_privacy(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    calls = []

    async def to_indian(text):
        calls.append(("to_indian", text))
        return "मराठी उत्तर"

    async def to_english(text):
        calls.append(("to_english", text))
        return "English answer"

    async def generic(text, target, *, source_language=None):
        calls.append(("generic", target, source_language))
        return "translated"

    monkeypatch.setattr(lms, "translate_to_indian", to_indian)
    monkeypatch.setattr(lms, "translate_to_english", to_english)
    monkeypatch.setattr(lms, "translate_generic", generic)

    secret = "private-language-marker"
    result, applied = asyncio.run(
        language.translate_text_content(f"{secret} hello", "mr", source_language="en")
    )
    assert result == "मराठी उत्तर" and applied is True
    result, applied = asyncio.run(
        language.translate_text_content("नमस्कार", "en", source_language="mr")
    )
    assert result == "English answer" and applied is True
    result, applied = asyncio.run(
        language.translate_text_content(secret, "es", source_language="en")
    )
    assert result == "translated" and applied is True
    assert calls == [
        ("to_indian", f"{secret} hello"),
        ("to_english", "नमस्कार"),
        ("generic", "es", "en"),
    ]

    async def fail_translation(text):
        raise RuntimeError(f"{secret} failed")

    monkeypatch.setattr(lms, "translate_to_indian", fail_translation)
    plan = language.plan_language("hello", requested="mr")
    translated, metadata = asyncio.run(language.translate_for_plan(secret, plan))
    assert translated == secret
    assert metadata["status"] == "failed"
    assert metadata["error_type"] == "RuntimeError"
    assert secret not in caplog.text


def test_tts_language_plan_supported_fallback_and_voice_selection():
    class FakeProvider:
        name = "fake"

        def __init__(self, languages, voices):
            self._languages = languages
            self._voices = voices

        def capabilities(self):
            return {"languages": self._languages}

        def voices(self):
            return self._voices

    english = FakeProvider(
        ["en-US"], [{"id": "en_voice", "language": "en-US"}]
    )
    plan = language.plan_tts_language(
        "fake", "en_voice", "mr", provider=english
    )
    assert plan.supported is False
    assert plan.fallback_reason == "unsupported_language"
    assert plan.voice == "en_voice" and plan.lang is None

    multilingual = FakeProvider(
        ["en-US", "mr"],
        [
            {"id": "en_voice", "language": "en-US"},
            {"id": "mr_voice", "language": "mr"},
        ],
    )
    plan = language.plan_tts_language(
        "fake", "en_voice", "mr", provider=multilingual
    )
    assert plan.supported is True
    assert plan.voice == "mr_voice" and plan.lang == "mr"

    no_voice = FakeProvider(["mr"], [{"id": "en_voice", "language": "en-US"}])
    plan = language.plan_tts_language(
        "fake", "en_voice", "mr", provider=no_voice
    )
    assert plan.supported is False
    assert plan.fallback_reason == "no_voice_for_language"
    assert plan.voice == "en_voice" and plan.lang is None

    auto = language.plan_tts_language(
        "fake", "en_voice", "auto", provider=english
    )
    assert auto.supported is True and auto.lang is None and auto.fallback_reason is None


def test_worker_language_precedence_helpers_and_default_english(monkeypatch):
    publish = AsyncMock(return_value=1)
    monkeypatch.setattr(worker, "_publish_result", publish)
    translate_mock = AsyncMock(return_value="translated")
    monkeypatch.setattr(lms, "translate_to_indian", translate_mock)
    fake = FakeAsyncRedis()
    queue = _queue(fake=fake)
    bot = _bot("hello")
    asyncio.run(
        worker._answer_request(
            queue,
            json.dumps({"unique_id": "en1", "message": "hi", "source": "godot"}),
            "response",
            bot,
        )
    )
    assert publish.await_args.args[3] == "hello"
    translate_mock.assert_not_awaited()
    stage = json.loads(fake.data["request_stage:en1"])
    assert stage["language"]["resolved"] == "auto"
    assert stage["language"]["target_language"] == "en"
    assert stage["effective_language"] == "en"


@pytest.mark.parametrize(
    "requested,user_pref,guild_pref,expected_source,expected_target,expected_translate",
    [
        ("mr", "en", "fr", "request", "mr", "to_indian"),
        (None, "mr", "fr", "user", "mr", "to_indian"),
        (None, "auto", "mr", "guild", "mr", "to_indian"),
    ],
)
def test_worker_resolves_request_user_guild_language_and_translates(
    monkeypatch,
    requested,
    user_pref,
    guild_pref,
    expected_source,
    expected_target,
    expected_translate,
):
    publish = AsyncMock(return_value=1)
    monkeypatch.setattr(worker, "_publish_result", publish)
    calls = []

    async def to_indian(text):
        calls.append(("to_indian", text))
        return "नमस्कार"

    monkeypatch.setattr(lms, "translate_to_indian", to_indian)
    monkeypatch.setattr(
        worker.preferences,
        "get_preferences",
        lambda _uid: preferences.UserPreferences(user_id=42, language=user_pref),
    )
    monkeypatch.setattr(
        worker.server_config, "get_guild_language", lambda _gid: guild_pref
    )
    fake = FakeAsyncRedis()
    queue = _queue(fake=fake)
    bot = _bot("Hello")
    payload = {
        "unique_id": "lang1",
        "message": "hello",
        "source": "godot",
        "discord_author_id": 42,
        "discord_guild_id": 7,
    }
    if requested is not None:
        payload["language"] = requested
    asyncio.run(worker._answer_request(queue, json.dumps(payload), "response", bot))
    assert calls == [(expected_translate, "Hello")]
    assert publish.await_args.args[3] == "नमस्कार"
    stage = json.loads(fake.data["request_stage:lang1"])
    assert stage["language"]["source"] == expected_source
    assert stage["language"]["target_language"] == expected_target
    assert stage["language"]["translation"]["status"] == "applied"
    assert stage["effective_language"] == expected_target
    pet_audio = publish.await_args.args[4] if len(publish.await_args.args) > 4 else None
    assert "नमस्कार" in json.dumps(payload) or pet_audio is not None


def test_worker_auto_detects_marathi_input_and_translates_reply(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    publish = AsyncMock(return_value=1)
    monkeypatch.setattr(worker, "_publish_result", publish)
    translated = "नमस्कार उत्तर"
    monkeypatch.setattr(
        lms, "translate_to_indian", AsyncMock(return_value=translated)
    )
    fake = FakeAsyncRedis()
    queue = _queue(fake=fake)
    bot = _bot("Hello answer")
    secret = "private-marathi-input"
    asyncio.run(
        worker._answer_request(
            queue,
            json.dumps(
                {"unique_id": "auto1", "message": f"नमस्कार {secret}", "source": "godot"}
            ),
            "response",
            bot,
        )
    )
    assert publish.await_args.args[3] == translated
    stage = json.loads(fake.data["request_stage:auto1"])
    assert stage["language"]["input_language"] == "mr"
    assert stage["language"]["target_language"] == "mr"
    assert stage["language"]["translation"]["status"] == "applied"
    assert secret not in caplog.text


def test_worker_translation_failure_keeps_answer_and_records_status(monkeypatch, caplog):
    monkeypatch.setattr(worker, "_publish_result", AsyncMock(return_value=1))
    monkeypatch.setattr(
        lms, "translate_to_indian", AsyncMock(side_effect=RuntimeError("secret fail"))
    )
    fake = FakeAsyncRedis()
    queue = _queue(fake=fake)
    bot = _bot("Hello")
    asyncio.run(
        worker._answer_request(
            queue,
            json.dumps(
                {"unique_id": "fail1", "message": "hello", "source": "godot", "language": "mr"}
            ),
            "response",
            bot,
        )
    )
    assert worker._publish_result.await_args.args[3] == "Hello"
    stage = json.loads(fake.data["request_stage:fail1"])
    assert stage["language"]["translation"]["status"] == "failed"
    assert "secret fail" not in caplog.text


def test_desktop_context_injection_and_invalid_context_deadletters(monkeypatch):
    monkeypatch.setattr(worker, "_publish_result", AsyncMock(return_value=1))
    monkeypatch.setattr(worker, "uses_tools", lambda _m: False)
    monkeypatch.setattr(worker, "model_tool_selection_enabled", lambda: False)
    bot = _bot("follow answer")
    fake = FakeAsyncRedis()
    queue = _queue(fake=fake)
    valid = {
        "unique_id": "ctx1",
        "message": "follow up",
        "source": "godot",
        "context": {"question": "Earlier Q", "answer": "Earlier A"},
    }
    asyncio.run(worker._answer_request(queue, json.dumps(valid), "response", bot))
    message = bot.llm.get_response.await_args.args[0]
    assert "Earlier question: Earlier Q" in message
    assert "Earlier reply: Earlier A" in message
    assert "Follow-up question: follow up" in message

    invalid = {
        "unique_id": "ctx-bad",
        "message": "follow up",
        "source": "godot",
        "context": {"question": "q", "answer": "x" * 4001},
    }
    asyncio.run(worker._answer_request(queue, json.dumps(invalid), "response", bot))
    queue.settle.assert_awaited()
    assert queue.settle.await_args.args[1] == worker.VOICE_RESPONSE_DEAD_QUEUE


def test_desktop_quick_check_requires_diagnostics_and_mobile_card_unchanged(monkeypatch):
    card = {"kind": "gpu", "checked_at": 1, "rows": []}
    check = AsyncMock(return_value=("One GPU", card))
    monkeypatch.setitem(worker.CHECKS, "gpu load", ("checking_gpu", check))
    monkeypatch.setattr(worker, "_publish_result", AsyncMock(return_value=1))
    monkeypatch.setattr(worker, "uses_tools", lambda _m: False)
    monkeypatch.setattr(worker, "model_tool_selection_enabled", lambda: False)

    fake = FakeAsyncRedis()
    queue = _queue(name=worker.PET_CHECK_QUEUE, fake=fake)
    bot = _bot("model answer")
    desktop = {
        "unique_id": "desk-check",
        "message": "GPU load",
        "source": "godot",
        "allow_diagnostics": True,
    }
    asyncio.run(worker._answer_request(queue, json.dumps(desktop), "response", bot))
    check.assert_awaited_once()
    assert worker._publish_result.await_args.args[3] == "One GPU"
    bot.llm.get_response.assert_not_awaited()

    check.reset_mock()
    legacy = {
        "unique_id": "legacy-check",
        "message": "GPU load",
        "source": "godot",
    }
    response_queue = _queue(name="response_queue", fake=FakeAsyncRedis())
    asyncio.run(worker._answer_request(response_queue, json.dumps(legacy), "response", bot))
    check.assert_not_awaited()
    assert worker._publish_result.await_args.args[3] == "model answer"

    mobile = {
        "unique_id": "mobile-check",
        "message": "GPU load",
        "source": "android",
        "allow_diagnostics": True,
    }
    check.reset_mock()
    mobile_queue = _queue(name=worker.PET_CHECK_QUEUE, fake=FakeAsyncRedis())
    asyncio.run(worker._answer_request(mobile_queue, json.dumps(mobile), "response", bot))
    check.assert_awaited_once()
    result = json.loads(worker._publish_result.await_args.args[3])
    assert result == {"response": "One GPU", "card": card, "speech_on_demand": True}


def test_desktop_speech_false_defers_tts_job(monkeypatch):
    publish = AsyncMock(return_value=1)
    monkeypatch.setattr(worker, "_publish_result", publish)
    monkeypatch.setattr(worker, "uses_tools", lambda _m: False)
    monkeypatch.setattr(worker, "model_tool_selection_enabled", lambda: False)
    fake = FakeAsyncRedis()
    queue = _queue(fake=fake)
    bot = _bot("desktop reply")
    quiet = {
        "unique_id": "quiet-desktop",
        "message": "hello",
        "source": "godot",
        "speech": False,
    }
    asyncio.run(worker._answer_request(queue, json.dumps(quiet), "response", bot))
    assert publish.await_args.args[2] == "pet_response:quiet-desktop"
    assert publish.await_args.args[3] == "desktop reply"
    assert publish.await_args.kwargs.get("pet_audio") is None

    loud = {
        "unique_id": "loud-desktop",
        "message": "hello",
        "source": "godot",
    }
    asyncio.run(worker._answer_request(queue, json.dumps(loud), "response", bot))
    pet_audio = json.loads(publish.await_args.kwargs.get("pet_audio"))
    assert pet_audio["unique_id"] == "loud-desktop"


def _tiny_wav(path):
    import io
    import wave

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(24000)
        wav.writeframes(b"\0\0")
    Path(path).write_bytes(buf.getvalue())


def _stage(fake, uid, **fields):
    stage = {
        "request_id": uid,
        "stage": "ready",
        "source": "godot",
        "client": "godot",
        "queue": "response_queue",
        "queued_at": time.time() - 1,
        "updated_at": time.time() - 1,
        "cancelled": False,
    }
    stage.update(fields)
    fake.data[f"request_stage:{uid}"] = json.dumps(stage)


def test_pet_tts_language_fallback_and_supported_language_metadata(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("AUDIO_OUTPUT_DIR", str(tmp_path))
    fake = FakeAsyncRedis()
    uid = "tts-lang"
    _stage(fake, uid)
    queue = SimpleNamespace(
        name=worker.PET_TTS_QUEUE,
        redis=fake,
        inflight=f"{worker.PET_TTS_QUEUE}:inflight",
        settle=AsyncMock(),
    )
    calls = []

    def synth(text, voice, output_wav, **kwargs):
        calls.append((voice, kwargs))
        _tiny_wav(output_wav)

    monkeypatch.setattr(worker, "synthesize", synth)
    fallback_plan = language.TTSLanguagePlan(
        language="mr",
        lang=None,
        voice=worker.TTS_VOICE,
        supported=False,
        fallback_reason="unsupported_language",
        provider="kokoro",
    )
    monkeypatch.setattr(
        worker.language_module, "plan_tts_language", lambda *_a, **_k: fallback_plan
    )
    job = json.dumps(
        {
            "unique_id": uid,
            "response": "hello",
            "expires_at": time.time() + 60,
            "language": "mr",
        }
    )
    asyncio.run(worker._serve_pet_tts(queue, job))
    assert calls == [(worker.TTS_VOICE, {})]
    assert fake.data[f"pet_tts:{uid}"]
    stage = json.loads(fake.data[f"request_stage:{uid}"])
    assert stage["language"]["tts"]["fallback_reason"] == "unsupported_language"
    assert stage["language"]["tts"]["supported"] is False

    cleared = FakeAsyncRedis()
    uid2 = "tts-lang-supported"
    _stage(cleared, uid2)
    queue2 = SimpleNamespace(
        name=worker.PET_TTS_QUEUE,
        redis=cleared,
        inflight=f"{worker.PET_TTS_QUEUE}:inflight",
        settle=AsyncMock(),
    )
    calls.clear()
    supported_plan = language.TTSLanguagePlan(
        language="mr",
        lang="mr",
        voice="mr_voice",
        supported=True,
        fallback_reason=None,
        provider="fake",
    )
    monkeypatch.setattr(
        worker.language_module, "plan_tts_language", lambda *_a, **_k: supported_plan
    )
    job2 = json.dumps(
        {
            "unique_id": uid2,
            "response": "hello",
            "expires_at": time.time() + 60,
            "language": "mr",
        }
    )
    asyncio.run(worker._serve_pet_tts(queue2, job2))
    assert calls == [("mr_voice", {"lang": "mr"})]
    stage2 = json.loads(cleared.data[f"request_stage:{uid2}"])
    assert stage2["language"]["tts"]["voice"] == "mr_voice"
    assert stage2["language"]["tts"]["lang"] == "mr"
    assert stage2["language"]["tts"]["supported"] is True


def test_unified_voice_pipeline_translates_and_tags_tts_language(monkeypatch):
    async def to_indian(text):
        assert text == "Hello"
        return "नमस्कार"

    monkeypatch.setattr(lms, "translate_to_indian", to_indian)
    push = AsyncMock()
    monkeypatch.setattr(unified, "_redis_lpush", push)
    send = AsyncMock()
    bot = SimpleNamespace(
        llm=SimpleNamespace(get_response=AsyncMock(return_value="Hello"))
    )
    room = VoiceRoom(1, 10)
    speech = SpeechRequest(room, "derf", "trace", 100)
    ctx = unified.RequestContext(
        "trace",
        guild_id=1,
        channel_id=10,
        source="voice",
        persona="derf",
        speech=speech,
        user_language="mr",
    )
    result = asyncio.run(
        unified.run_unified_response_pipeline(
            bot_instance=bot,
            send=send,
            prompt_text="हॅलो",
            unique_id="uid1",
            summarizer_queue_name="summarizer_queue",
            audio_queue_name="audio_queue",
            ctx=ctx,
            echo_prompt_to_chat=False,
        )
    )
    assert result == "नमस्कार"
    assert send.await_args.args[0] == "नमस्कार"
    assert push.await_args.args[0] == "audio_queue"
    job = TTSJob.decode(push.await_args.args[1], room=room, persona="derf")
    assert job.text == "नमस्कार"
    assert job.speech.language == "mr"
