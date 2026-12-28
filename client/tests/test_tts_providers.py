"""Provider contract depth: base defaults, Kokoro metadata/options, Piper CLI,
startup voice validation, and the !voices command.

Torch-free: Kokoro tests mock the pipeline and never import torch/kokoro.
"""

import asyncio
import inspect
import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import bot.tts as tts_pkg
from bot.tts import health
from bot.tts.base import PROVIDER_CLASSES, TTSProvider, register_tts


class _AsyncRedis:
    def __init__(self):
        self.data = {}
        self.ttls = {}

    async def set(self, key, value, ex=None, nx=False):
        if nx and key in self.data:
            return None
        self.data[key] = value
        self.ttls[key] = ex
        return True

    async def eval(self, script, count, *args):
        return 1


@pytest.fixture(autouse=True)
def isolated_registry():
    classes = dict(PROVIDER_CLASSES)
    instances = dict(tts_pkg._INSTANCES)
    yield
    PROVIDER_CLASSES.clear()
    PROVIDER_CLASSES.update(classes)
    tts_pkg._INSTANCES.clear()
    tts_pkg._INSTANCES.update(instances)


@pytest.fixture
def piper_config(tmp_path, monkeypatch):
    bin_path = tmp_path / "piper"
    bin_path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    bin_path.chmod(0o755)
    model = tmp_path / "en_US-lessac-medium.onnx"
    model.write_bytes(b"onnx-model")
    monkeypatch.setenv("PIPER_BIN", str(bin_path))
    monkeypatch.setenv("PIPER_MODEL", str(model))
    monkeypatch.setenv(
        "PIPER_VOICES",
        f"en_US-lessac-medium={model},alt={model}",
    )
    monkeypatch.setenv("PIPER_LANG", "en_US")
    monkeypatch.setenv("PIPER_TIMEOUT_S", "5")
    return bin_path, model


def _tiny_bytes(path):
    Path(path).write_bytes(b"RIFF0000WAVE")


# ---------------------------------------------------------------------------
# Base provider contract
# ---------------------------------------------------------------------------


def test_base_provider_safe_defaults_keep_legacy_3_arg_provider(tmp_path):
    calls = []

    class Minimal(TTSProvider):
        name = "minimal"

        def synthesize(self, text, voice, output_wav):
            calls.append((text, voice, output_wav))
            _tiny_bytes(output_wav)

    provider = Minimal()
    caps = provider.capabilities()
    assert caps["provider"] == "minimal"
    assert caps["name"] == "minimal"
    assert caps["languages"] == []
    assert caps["speeds"]["supported"] is False
    assert caps["speaker"] is False
    assert caps["streaming"] is False
    assert caps["formats"] == ["wav"]
    assert caps["voice_count"] == 0
    assert provider.voices() == []
    provider.validate_voice("any-voice")
    with pytest.raises(ValueError):
        provider.validate_voice("   ")

    out = str(tmp_path / "unused.wav")
    provider.synthesize_with_options("hello", "any-voice", out)
    assert calls == [("hello", "any-voice", out)]
    with pytest.raises(ValueError, match="speed"):
        provider.synthesize_with_options("hello", "any-voice", out, speed=1.2)


def test_base_validate_voice_uses_optional_catalog():
    class Catalog(TTSProvider):
        name = "catalog"

        def synthesize(self, text, voice, output_wav):
            _tiny_bytes(output_wav)

        def voices(self):
            return [
                {
                    "id": "good",
                    "label": "Good",
                    "language": "en",
                    "gender": "neutral",
                    "description": "test",
                }
            ]

    provider = Catalog()
    provider.validate_voice("good")
    with pytest.raises(ValueError, match="good"):
        provider.validate_voice("bad")
    caps = provider.capabilities()
    assert caps["voice_count"] == 1
    assert caps["voices"] is True


def test_import_bot_tts_and_kokoro_module_do_not_load_torch():
    code = (
        "import sys, bot.tts, bot.tts.kokoro; "
        "assert 'bot.tts.piper' not in sys.modules; "
        "assert not any(m == 'kokoro' or m.startswith('kokoro.') or m == 'torch' "
        "for m in sys.modules)"
    )
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, PYTHONPATH=str(root))
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


# ---------------------------------------------------------------------------
# Kokoro capabilities / voices / options
# ---------------------------------------------------------------------------


def test_kokoro_capabilities_voices_match_contract_and_validate():
    from bot.contract import CONTRACT
    from bot.tts.kokoro import KokoroProvider

    provider = KokoroProvider()
    voices = provider.voices()
    ids = {voice["id"] for voice in voices}
    assert {"am_adam", "af_nicole"} <= ids
    for voice in voices:
        assert {
            "id",
            "label",
            "language",
            "gender",
            "description",
        } <= set(voice)
        assert all(voice[key] for key in ("id", "label", "language", "gender"))
    assert voices == CONTRACT["tts"]["providers"]["kokoro"]["voices"]

    caps = provider.capabilities()
    assert caps["provider"] == "kokoro"
    assert "en-US" in caps["languages"]
    assert caps["speeds"]["supported"] is True
    assert caps["speaker"] is False
    assert caps["streaming"] is False
    assert caps["formats"] == ["wav"]
    assert caps["voice_count"] == len(voices)

    provider.validate_voice("am_adam")
    with pytest.raises(ValueError, match="Unknown kokoro voice"):
        provider.validate_voice("not-a-voice")


def test_kokoro_synthesize_options_with_fake_pipeline(monkeypatch, tmp_path):
    import numpy as np
    from bot.tts import kokoro as kokoro_mod
    from bot.tts.kokoro import KokoroProvider

    calls = []

    class FakePipeline:
        def __call__(self, text, voice, **kwargs):
            calls.append((text, voice, kwargs))
            return [(None, "phonemes", np.zeros(8, dtype=np.float32))]

    fake = FakePipeline()
    monkeypatch.setattr(kokoro_mod, "_get_kokoro_pipeline", lambda *a, **k: fake)
    monkeypatch.setattr(kokoro_mod, "_PIPELINE", None)
    monkeypatch.setattr(kokoro_mod, "_LANG_PIPELINES", {})
    provider = KokoroProvider()

    first = tmp_path / "first.wav"
    provider.synthesize_with_options(
        "hello", "am_adam", str(first), speed=1.25, lang="en-US"
    )
    assert calls == [("hello", "am_adam", {"speed": 1.25})]
    assert first.exists() and first.stat().st_size > 0

    calls.clear()
    second = tmp_path / "second.wav"
    provider.synthesize("hello", "af_nicole", str(second))
    assert calls == [("hello", "af_nicole", {})]
    assert second.exists()

    for kwargs in (
        {"speed": 9.0},
        {"speed": "fast"},
        {"speaker": "1"},
        {"lang": "fr"},
    ):
        with pytest.raises(ValueError):
            provider.synthesize_with_options(
                "hello", "am_adam", str(tmp_path / "bad.wav"), **kwargs
            )
    with pytest.raises(ValueError, match="Unknown kokoro voice"):
        provider.synthesize("hello", "nope", str(tmp_path / "bad.wav"))


# ---------------------------------------------------------------------------
# Piper CLI provider
# ---------------------------------------------------------------------------


def test_piper_is_lazy_and_registers_on_demand(monkeypatch):
    monkeypatch.delitem(sys.modules, "bot.tts.piper", raising=False)
    monkeypatch.delitem(PROVIDER_CLASSES, "piper", raising=False)
    monkeypatch.delitem(tts_pkg._INSTANCES, "piper", raising=False)

    assert "bot.tts.piper" not in sys.modules
    assert "piper" in tts_pkg.available_provider_names()
    provider = tts_pkg.get_provider("piper")
    assert provider.name == "piper"
    assert "bot.tts.piper" in sys.modules


def test_piper_capabilities_voices_and_validation(piper_config):
    from bot.tts.piper import PiperProvider

    provider = PiperProvider()
    voices = provider.voices()
    ids = {voice["id"] for voice in voices}
    assert {"en_US-lessac-medium", "alt"} <= ids
    for voice in voices:
        assert {
            "id",
            "label",
            "language",
            "gender",
            "description",
        } <= set(voice)
        assert voice["language"] == "en_US"

    caps = provider.capabilities()
    assert caps["provider"] == "piper"
    assert caps["speaker"] is True
    assert caps["formats"] == ["wav"]
    assert caps["speeds"]["supported"] is True
    assert "en_US" in caps["languages"]
    assert caps["voice_count"] == 2
    assert caps["model_configured"] is True

    provider.validate_voice("alt")
    with pytest.raises(ValueError, match="Unknown piper voice"):
        provider.validate_voice("missing-voice")


def test_piper_unconfigured_reports_clear_errors(monkeypatch):
    from bot.tts.piper import PiperProvider

    for key in ("PIPER_MODEL", "PIPER_VOICES", "PIPER_VOICE"):
        monkeypatch.delenv(key, raising=False)
    provider = PiperProvider()
    assert provider.voices() == []
    assert provider.capabilities()["voice_count"] == 0
    with pytest.raises(ValueError, match="not configured"):
        provider.validate_voice("anything")
    with pytest.raises(ValueError, match="not configured"):
        provider.warm_up()
    assert provider.health()["ready"] is False


def test_piper_warm_up_validates_binary_and_model(piper_config, tmp_path, monkeypatch):
    from bot.tts.piper import PiperProvider

    provider = PiperProvider()
    provider.warm_up()
    assert provider.health()["ready"] is True

    monkeypatch.setenv("PIPER_BIN", str(tmp_path / "missing-piper"))
    with pytest.raises(FileNotFoundError, match="Piper binary"):
        PiperProvider().warm_up()

    monkeypatch.setenv("PIPER_BIN", str(piper_config[0]))
    monkeypatch.setenv("PIPER_MODEL", str(tmp_path / "missing.onnx"))
    monkeypatch.delenv("PIPER_VOICES", raising=False)
    monkeypatch.delenv("PIPER_VOICE", raising=False)
    with pytest.raises(FileNotFoundError, match="Piper model"):
        PiperProvider().warm_up()


def test_piper_synthesize_argv_options_and_no_prompt_logs(
    piper_config, tmp_path, monkeypatch, caplog
):
    import bot.tts.piper as piper_mod
    from bot.tts.piper import PiperProvider

    bin_path, model = piper_config
    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        output = argv[argv.index("--output_file") + 1]
        _tiny_bytes(output)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(piper_mod.subprocess, "run", fake_run)
    provider = PiperProvider()
    out = tmp_path / "speech.wav"
    secret = "secret prompt; rm -rf / @everyone"
    with caplog.at_level(logging.DEBUG):
        provider.synthesize_with_options(
            secret,
            "en_US-lessac-medium",
            str(out),
            speed=1.25,
            speaker="7",
            lang="en_US",
        )
    argv, kwargs = calls[-1]
    assert argv[0] == str(bin_path)
    assert argv[argv.index("--model") + 1] == str(model)
    assert argv[argv.index("--output_file") + 1] == str(out)
    assert argv[argv.index("--speaker") + 1] == "7"
    assert argv[argv.index("--length_scale") + 1] == "0.800"
    assert kwargs["input"] == secret
    assert kwargs["shell"] is False
    assert kwargs["timeout"] == 5.0
    assert kwargs["check"] is False
    assert out.exists()
    assert secret not in caplog.text

    for bad in (
        {"speed": 5.0},
        {"lang": "fr"},
        {"speaker": "bad; rm -rf /"},
    ):
        with pytest.raises(ValueError):
            provider.synthesize_with_options(
                "hello", "alt", str(tmp_path / "bad.wav"), **bad
            )


def test_piper_synthesize_failure_timeout_and_missing_cleanup(
    piper_config, tmp_path, monkeypatch
):
    import bot.tts.piper as piper_mod
    from bot.tts.piper import PiperProvider

    provider = PiperProvider()

    def failing_run(argv, **kwargs):
        output = argv[argv.index("--output_file") + 1]
        _tiny_bytes(output)
        return SimpleNamespace(returncode=3, stdout="", stderr="password")

    monkeypatch.setattr(piper_mod.subprocess, "run", failing_run)
    out = tmp_path / "failed.wav"
    with pytest.raises(RuntimeError, match="status 3") as excinfo:
        provider.synthesize("hello", "alt", str(out))
    assert "password" not in str(excinfo.value)
    assert not out.exists()

    def timeout_run(argv, **kwargs):
        output = argv[argv.index("--output_file") + 1]
        _tiny_bytes(output)
        raise subprocess.TimeoutExpired(argv, 5)

    monkeypatch.setattr(piper_mod.subprocess, "run", timeout_run)
    out = tmp_path / "timeout.wav"
    with pytest.raises(TimeoutError, match="timed out"):
        provider.synthesize("hello", "alt", str(out))
    assert not out.exists()

    def missing_run(argv, **kwargs):
        output = argv[argv.index("--output_file") + 1]
        _tiny_bytes(output)
        raise FileNotFoundError("no piper")

    monkeypatch.setattr(piper_mod.subprocess, "run", missing_run)
    out = tmp_path / "missing.wav"
    with pytest.raises(FileNotFoundError, match="Piper binary"):
        provider.synthesize("hello", "alt", str(out))
    assert not out.exists()


def test_fallback_chain_loads_piper_only_after_primary_fails(
    piper_config, tmp_path, monkeypatch
):
    monkeypatch.delitem(sys.modules, "bot.tts.piper", raising=False)
    monkeypatch.delitem(PROVIDER_CLASSES, "piper", raising=False)
    monkeypatch.delitem(tts_pkg._INSTANCES, "piper", raising=False)

    bin_path, _model = piper_config
    bin_path.write_text(
        "#!/bin/sh\n"
        "while [ $# -gt 0 ]; do\n"
        "  if [ \"$1\" = \"--output_file\" ]; then\n"
        "    shift\n"
        "    printf 'RIFF0000WAVE' > \"$1\"\n"
        "  fi\n"
        "  shift\n"
        "done\n",
        encoding="utf-8",
    )
    bin_path.chmod(0o755)

    def primary_synthesize(text, voice, output):
        Path(output).write_bytes(b"RIFF-partial")
        raise RuntimeError("primary exploded")

    class Primary(TTSProvider):
        name = "primary_fail"

        def synthesize(self, text, voice, output):
            primary_synthesize(text, voice, output)

    register_tts(Primary)
    monkeypatch.setattr(tts_pkg, "TTS_PROVIDER", "primary_fail")
    monkeypatch.setenv("TTS_FALLBACK_PROVIDER", "piper")
    out = tmp_path / "fallback.wav"
    tts_pkg.synthesize("hello", "en_US-lessac-medium", str(out))
    assert out.exists()
    assert "bot.tts.piper" in sys.modules


def test_fallback_backend_not_imported_when_primary_succeeds(
    piper_config, tmp_path, monkeypatch
):
    monkeypatch.delitem(sys.modules, "bot.tts.piper", raising=False)
    monkeypatch.delitem(PROVIDER_CLASSES, "piper", raising=False)
    monkeypatch.delitem(tts_pkg._INSTANCES, "piper", raising=False)

    class PrimaryOk(TTSProvider):
        name = "primary_ok"

        def synthesize(self, text, voice, output):
            _tiny_bytes(output)

    register_tts(PrimaryOk)
    monkeypatch.setattr(tts_pkg, "TTS_PROVIDER", "primary_ok")
    monkeypatch.setenv("TTS_FALLBACK_PROVIDER", "piper")
    out = tmp_path / "primary.wav"
    tts_pkg.synthesize("hello", "en_US-lessac-medium", str(out))
    assert out.exists()
    assert "bot.tts.piper" not in sys.modules


# ---------------------------------------------------------------------------
# Startup voice validation and error markers
# ---------------------------------------------------------------------------


def _register_strict(name="strict"):
    class Strict(TTSProvider):
        def __init__(self):
            self.warmed = False

        def synthesize(self, text, voice, output_wav):
            self._validate(voice)
            _tiny_bytes(output_wav)

        def warm_up(self):
            self.warmed = True

        def voices(self):
            return [
                {
                    "id": "good",
                    "label": "Good",
                    "language": "en",
                    "gender": "neutral",
                    "description": "allowed",
                }
            ]

    Strict.name = name
    return register_tts(Strict)


def test_startup_rejects_invalid_active_voice_and_publishes_error():
    provider_cls = _register_strict()
    redis = _AsyncRedis()
    payload = asyncio.run(
        health.warm_up_and_publish(redis, "strict", "bad-voice")
    )
    assert payload is None
    assert health.tts_ready_key("strict") not in redis.data
    key = health.tts_error_key("strict")
    record = json.loads(redis.data[key])
    assert record["provider"] == "strict"
    assert record["voice"] == "bad-voice"
    assert record["error_type"] == "ValueError"
    assert "bad-voice" in record["message"]
    assert len(record["message"]) <= health.TTS_ERROR_MESSAGE_MAX
    assert record["source"] == "warmup"
    assert redis.ttls[key] == health.TTS_ERROR_TTL_S
    assert tts_pkg.get_provider("strict").warmed is False
    assert provider_cls is PROVIDER_CLASSES["strict"]


def test_startup_valid_voice_publishes_ready(monkeypatch):
    _register_strict()
    monkeypatch.setattr(tts_pkg, "validate_persona_voices", lambda *a, **k: [])
    redis = _AsyncRedis()
    payload = asyncio.run(health.warm_up_and_publish(redis, "strict", "good"))
    assert payload is not None
    assert health.tts_ready_key("strict") in redis.data
    assert health.tts_error_key("strict") not in redis.data
    assert tts_pkg.get_provider("strict").warmed is True


def test_persona_voice_validation_helper_and_startup_marker(monkeypatch):
    _register_strict()
    provider = tts_pkg.get_provider("strict")
    issues = tts_pkg.validate_persona_voices(provider=provider)
    personas = {issue["persona"] for issue in issues}
    assert {"derf", "nic"} <= personas
    for issue in issues:
        assert issue["provider"] == "strict"
        assert issue["error_type"] == "ValueError"

    monkeypatch.setattr(tts_pkg, "TTS_PROVIDER", "strict")
    redis = _AsyncRedis()
    payload = asyncio.run(health.warm_up_and_publish(redis, "strict", "good"))
    assert payload is not None
    key = health.tts_error_key("strict")
    record = json.loads(redis.data[key])
    assert record["provider"] == "strict"
    assert record["error_type"] == "ValueError"
    assert record["voice"] in {"am_adam", "af_nicole"}
    assert record["persona"] in {"derf", "nic", "summarizer"}


def test_validate_configured_voices_publishes_bounded_marker():
    _register_strict()
    redis = _AsyncRedis()
    issues = asyncio.run(
        health.validate_configured_voices(
            redis, "strict", ["good", "nope"], source="startup"
        )
    )
    assert len(issues) == 1
    assert issues[0]["voice"] == "nope"
    record = json.loads(redis.data[health.tts_error_key("strict")])
    assert record["provider"] == "strict"
    assert record["voice"] == "nope"
    assert record["error_type"] == "ValueError"
    assert record["source"] == "startup"
    assert len(record["message"]) <= health.TTS_ERROR_MESSAGE_MAX


# ---------------------------------------------------------------------------
# !voices command
# ---------------------------------------------------------------------------


def _make_context():
    return SimpleNamespace(
        prefix="!",
        send=AsyncMock(),
    )


def _sent_text(ctx):
    return "\n".join(call.args[0] for call in ctx.send.await_args_list)


def test_voices_command_lists_capabilities_voices_and_filters(monkeypatch):
    from bot import misc

    class FakeVoices(TTSProvider):
        name = "fakevoices"

        def synthesize(self, text, voice, output_wav):
            _tiny_bytes(output_wav)

        def voices(self):
            return [
                {
                    "id": "voice_a",
                    "label": "Voice A",
                    "language": "en-US",
                    "gender": "female",
                    "description": "First test voice",
                },
                {
                    "id": "voice_b",
                    "label": "Voice B",
                    "language": "en-US",
                    "gender": "male",
                    "description": "Second test voice",
                },
            ]

        def capabilities(self):
            return {
                "provider": "fakevoices",
                "label": "Fake Voices",
                "languages": ["en-US"],
                "speeds": {
                    "supported": True,
                    "min": 0.5,
                    "max": 2.0,
                    "default": 1.0,
                },
                "speaker": True,
                "streaming": False,
                "formats": ["wav"],
            }

    register_tts(FakeVoices)
    monkeypatch.setattr(misc, "TTS_PROVIDER", "fakevoices")
    monkeypatch.setattr(tts_pkg, "validate_persona_voices", lambda *a, **k: [])
    bot = SimpleNamespace(name="derfbot", help_command=None)
    cog = misc.MiscCog(bot)
    assert cog.voices.name == "voices"
    doc = inspect.cleandoc(cog.voices.help)
    assert "voices <provider>" in doc
    ctx = _make_context()

    asyncio.run(cog.voices.callback(cog, ctx, provider="fakevoices"))
    text = _sent_text(ctx)
    assert "fakevoices" in text and "(active)" in text
    assert "Fake Voices" in text
    assert "Languages: en-US" in text
    assert "Speeds: 0.5-2.0 (default 1.0)" in text
    assert "Speaker: yes" in text
    assert "`voice_a`" in text and "`voice_b`" in text
    assert all(call.kwargs.get("allowed_mentions") is not None for call in ctx.send.await_args_list)

    ctx.send.reset_mock()
    asyncio.run(cog.voices.callback(cog, ctx, provider="@everyone"))
    text = _sent_text(ctx)
    assert "Unknown TTS provider" in text
    assert "@everyone" not in text
    assert "fakevoices" in text

    ctx.send.reset_mock()
    original_get = tts_pkg.get_provider

    def failing_get(name=""):
        if name == "kokoro":
            raise ImportError("kokoro backend missing")
        return original_get(name)

    monkeypatch.setattr(tts_pkg, "get_provider", failing_get)
    asyncio.run(cog.voices.callback(cog, ctx, provider="kokoro"))
    text = _sent_text(ctx)
    assert "unavailable" in text
    assert "ImportError" in text
    assert "am_adam" in text  # contract catalog remains visible
