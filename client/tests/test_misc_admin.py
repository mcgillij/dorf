import asyncio
import json
from collections import defaultdict
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse

from bot import admin_commands, misc


class FakeRedis:
    def __init__(self):
        self.lists = defaultdict(list)
        self.values = {}
        self.ttls = {}
        self.ping_error = None

    def ping(self):
        if self.ping_error is not None:
            raise self.ping_error
        return True

    def get(self, key):
        return self.values.get(key)

    def ttl(self, key):
        if key in self.ttls:
            return self.ttls[key]
        return -1 if key in self.values else -2

    def set_with_ttl(self, key, value, ttl):
        self.values[key] = value
        self.ttls[key] = ttl

    def llen(self, name):
        return len(self.lists[name])

    def lrange(self, name, start, end):
        values = list(self.lists[name])
        if start < 0:
            start = max(0, len(values) + start)
        if end < 0:
            end = len(values) + end
        if end < start:
            return []
        return values[start : end + 1]

    def lpush(self, name, *values):
        queue = self.lists[name]
        for value in values:
            queue.insert(0, value)
        return len(queue)

    def rpush(self, name, *values):
        self.lists[name].extend(values)
        return len(self.lists[name])

    def lrem(self, name, count, value):
        queue = self.lists[name]
        removed = 0
        if count == 0:
            kept = [item for item in queue if item != value]
            removed = len(queue) - len(kept)
            self.lists[name] = kept
            return removed
        if count > 0:
            kept = []
            for item in queue:
                if item == value and removed < count:
                    removed += 1
                    continue
                kept.append(item)
            self.lists[name] = kept
            return removed
        limit = -count
        kept_reversed = []
        for item in reversed(queue):
            if item == value and removed < limit:
                removed += 1
                continue
            kept_reversed.append(item)
        self.lists[name] = list(reversed(kept_reversed))
        return removed


class FakeHTTPResponse:
    def __init__(self, status=200, body=b""):
        self.status = status
        self._body = body if isinstance(body, bytes) else body.encode()

    def read(self, *args):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def make_context(*, prefix="!", author_id=42, guild_id=1):
    return SimpleNamespace(
        guild=SimpleNamespace(id=guild_id),
        channel=SimpleNamespace(id=10, send=AsyncMock()),
        author=SimpleNamespace(id=author_id, display_name="Admin", mention="<@42>", bot=False),
        prefix=prefix,
        send=AsyncMock(),
    )


class FakeChannel:
    def __init__(self, name="voice", members=None):
        self.id = 2
        self.name = name
        self.members = members or []


class FakeVoiceClient:
    def __init__(self, channel, *, connected=True, listening=True, playing=False):
        self.channel = channel
        self.connected = connected
        self.listening = listening
        self.playing = playing

    def is_connected(self):
        return self.connected

    def is_listening(self):
        return self.listening

    def is_playing(self):
        return self.playing


class FakeGuild:
    def __init__(self, channel, voice_client):
        self.id = 1
        self.name = "Test Guild"
        self.channel = channel
        self.voice_client = voice_client

    def get_channel(self, channel_id):
        return self.channel if channel_id == self.channel.id else None


def make_bot(**overrides):
    channel = FakeChannel()
    voice_client = FakeVoiceClient(channel)
    guild = FakeGuild(channel, voice_client)
    bot = SimpleNamespace(
        name="derfbot",
        persona="derf",
        latency=0.041,
        is_closed=lambda: False,
        get_guild=lambda guild_id: guild if guild_id == 1 else None,
        voice_session=SimpleNamespace(
            room=SimpleNamespace(guild_id=1, channel_id=2),
            captures_audio=True,
            _sink=object(),
            _capture_client=None,
        ),
        help_command=None,
        launch_time=None,
    )
    for key, value in overrides.items():
        setattr(bot, key, value)
    return bot, guild, channel, voice_client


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


def _embed_fields(embed):
    return {field.name: field.value for field in embed.fields}


def _find_button(view, label):
    return next(child for child in view.children if child.label == label)


def _interaction(user_id):
    return SimpleNamespace(
        user=SimpleNamespace(id=user_id),
        response=SimpleNamespace(edit_message=AsyncMock(), send_message=AsyncMock()),
    )


def test_health_admin_embed_reports_all_sections(monkeypatch):
    redis = FakeRedis()
    redis.lists["response_queue"].append("job")
    redis.lists["pet_check_queue"].extend(["a", "b"])
    redis.lists["whisper_dead_queue"].append("bad-whisper")
    redis.values["worker_ready:response_queue"] = "owner"
    redis.ttls["worker_ready:response_queue"] = 9
    redis.set_with_ttl("tts_ready:kokoro", "1", 8)
    redis.set_with_ttl("tts_error:kokoro", "last synthesis failed", 20)

    called_urls = []

    def fake_urlopen(url, timeout=None):
        called_urls.append(url)
        assert timeout == admin_commands.PROBE_TIMEOUT_S
        if url.endswith("/api/health"):
            return FakeHTTPResponse(200, json.dumps({"status": "ok", "redis": True}))
        if url == "http://127.0.0.1:9191/":
            return FakeHTTPResponse(200, b"ok")
        raise AssertionError(url)

    monkeypatch.setattr(admin_commands, "urlopen", fake_urlopen)
    monkeypatch.setattr(misc, "redis_client", redis)
    bot, guild, channel, voice_client = make_bot()
    cog = misc.MiscCog(bot)
    ctx = make_context()

    assert _required_permissions(cog.health).get("manage_messages") is True
    assert "status" in cog.health.aliases

    asyncio.run(cog.health.callback(cog, ctx))
    assert called_urls == [
        "http://127.0.0.1:8100/api/health",
        "http://127.0.0.1:9191/",
    ]
    embed = ctx.send.await_args.kwargs["embed"]
    assert embed.title == "derfbot health"
    fields = _embed_fields(embed)
    assert set(fields) == {
        "Core",
        "Workers",
        "TTS",
        "Queues",
        "Dead letters",
        "Discord",
        "Voice",
        "Persona",
    }
    assert "Active: `derf`" in fields["Persona"]
    assert "Prompt: `derf` v`" in fields["Persona"]
    assert "Voice: `am_adam`" in fields["Persona"]
    assert "Model: `LM Studio default`" in fields["Persona"]
    assert "Redis: OK" in fields["Core"]
    assert "API: OK (status=ok, redis=true" in fields["Core"]
    assert "Whisper: OK (HTTP 200)" in fields["Core"]
    assert "worker_ready:response_queue: ready (ttl 9s)" in fields["Workers"]
    assert "worker_ready:pet_check_queue: down" in fields["Workers"]
    assert "tts_ready:kokoro: present (ttl 8s)" in fields["TTS"]
    assert "tts_error:kokoro: present (ttl 20s)" in fields["TTS"]
    assert "response_queue: 1" in fields["Queues"]
    assert "pet_check_queue: 2" in fields["Queues"]
    assert "whisper_dead_queue: 1" in fields["Dead letters"]
    assert "Latency: 41ms" in fields["Discord"]
    assert "Gateway: connected" in fields["Discord"]
    assert "Test Guild / #voice" in fields["Voice"]
    assert "capture active" in fields["Voice"]
    assert embed.description.startswith("Process uptime: ")
    assert all(len(value) <= 1024 for value in fields.values())


def test_health_tolerates_old_api_and_custom_endpoints(monkeypatch):
    redis = FakeRedis()
    monkeypatch.setattr(
        admin_commands,
        "urlopen",
        lambda url, timeout=None: FakeHTTPResponse(
            200, '{"status": "ok", "redis": true}'
        ),
    )
    monkeypatch.setenv("DORF_API_URL", "http://api.internal:9000/")
    monkeypatch.setenv("WHISPER_URL", "http://stt.internal:9191/inference")
    snapshot = admin_commands.collect_infra_health(
        redis, tts_provider="kokoro"
    )
    assert snapshot["api"]["ok"] is True
    assert snapshot["api"]["url"] == "http://api.internal:9000/api/health"
    assert snapshot["whisper"]["ok"] is True
    assert snapshot["whisper"]["url"] == "http://stt.internal:9191/"
    assert snapshot["tts"]["ready"]["present"] is False
    assert snapshot["tts"]["error"]["present"] is False


def test_health_partial_failure_is_bounded_and_graceful(monkeypatch):
    redis = FakeRedis()
    redis.ping_error = ConnectionError("redis down")

    def fake_urlopen(url, timeout=None):
        if urlparse(url).path == "/api/health":
            raise URLError("api down")
        raise HTTPError(url, 503, "unavailable", {}, None)

    monkeypatch.setattr(admin_commands, "urlopen", fake_urlopen)
    monkeypatch.setattr(misc, "redis_client", redis)
    bot, guild, channel, voice_client = make_bot(
        voice_session=SimpleNamespace(
            room=SimpleNamespace(guild_id=1, channel_id=2),
            captures_audio=True,
            _sink=None,
            _capture_client=None,
        )
    )
    voice_client.connected = False
    cog = misc.MiscCog(bot)
    ctx = make_context()

    asyncio.run(cog.health.callback(cog, ctx))
    embed = ctx.send.await_args.kwargs["embed"]
    fields = _embed_fields(embed)
    assert "Redis: FAIL (ConnectionError)" in fields["Core"]
    assert "API: FAIL (URLError)" in fields["Core"]
    assert "Whisper: FAIL (HTTP 503)" in fields["Core"]
    assert "unavailable (Redis down)" in fields["Workers"]
    assert "unavailable (Redis down)" in fields["Queues"]
    assert "unavailable (Redis down)" in fields["Dead letters"]
    assert "tts_ready:kokoro: unavailable (Redis down)" in fields["TTS"]
    assert "State: disconnected" in fields["Voice"]
    assert all(len(value) <= 1024 for value in fields.values())


def test_health_api_degraded_and_tts_absent(monkeypatch):
    redis = FakeRedis()
    monkeypatch.setattr(
        admin_commands,
        "urlopen",
        lambda url, timeout=None: FakeHTTPResponse(
            200, '{"status": "degraded", "redis": false}'
        ),
    )
    monkeypatch.setattr(misc, "redis_client", redis)
    bot, guild, channel, voice_client = make_bot()
    cog = misc.MiscCog(bot)
    ctx = make_context()
    asyncio.run(cog.health.callback(cog, ctx))
    fields = _embed_fields(ctx.send.await_args.kwargs["embed"])
    assert "API: FAIL (status=degraded)" in fields["Core"]
    assert "tts_ready:kokoro: absent" in fields["TTS"]
    assert "tts_error:kokoro: absent" in fields["TTS"]


def _deadletter_redis():
    redis = FakeRedis()
    for index in range(7):
        redis.lists["whisper_dead_queue"].append(
            json.dumps(
                {
                    "trace_id": f"trace{index}",
                    "dead_reason": "timeout",
                    "attempt": 5,
                }
            )
        )
    redis.lists["voice_response_dead_queue"].append(
        json.dumps(
            {
                "raw": json.dumps({"unique_id": "uid123", "message": "hello"}),
                "queue": "response_queue",
                "stage": "text_response",
                "dead_reason": "invalid_job",
                "attempt": 3,
            }
        )
    )
    redis.lists["voice_speech_dead_queue"].append(
        json.dumps(
            {
                "queue": "audio_queue",
                "stage": "synthesis",
                "dead_reason": "synthesis_failed",
                "unique_id": "speech1",
                "trace_id": "speechtrace",
                "attempt": 2,
                "raw": json.dumps(
                    {
                        "persona": "derf",
                        "unique_id": "speech1",
                        "line_number": 1,
                        "text": "hello",
                        "attempt": 2,
                    }
                ),
            }
        )
    )
    return redis


def test_deadletters_permissions_and_pagination(monkeypatch):
    redis = _deadletter_redis()
    redis.lists["whisper_dead_queue"].append(
        "not-json\nwith newline and a very long tail " + ("x" * 300)
    )
    monkeypatch.setattr(misc, "redis_client", redis)
    bot, *_ = make_bot()
    cog = misc.MiscCog(bot)
    ctx = make_context(prefix="!")

    assert _required_permissions(cog.deadletters).get("manage_messages") is True
    assert _required_permissions(cog.health).get("manage_messages") is True

    asyncio.run(cog.deadletters.callback(cog, ctx, "whisper", "1"))
    text = ctx.send.await_args.args[0]
    assert "whisper (STT)" in text
    assert "8 dead job(s) - page 1/2" in text
    assert "#1" in text and "#5" in text and "#6" not in text
    assert "trace0" in text and "reason=timeout" in text and "attempts=5" in text

    ctx.send.reset_mock()
    asyncio.run(cog.deadletters.callback(cog, ctx, "stt", "2"))
    text = ctx.send.await_args.args[0]
    assert "page 2/2" in text
    assert "#6" in text and "#8" in text
    # Raw unknown payloads are collapsed and truncated.
    assert "not-json with newline" in text
    assert "x" * 100 not in text

    ctx.send.reset_mock()
    asyncio.run(cog.deadletters.callback(cog, ctx, "2"))
    text = ctx.send.await_args.args[0]
    assert "Dead letters" in text
    assert "trace6" in text
    assert "whisper (STT): 8" in text
    assert "responses: 1" in text
    assert "speech (TTS/playback): 1" in text

    ctx.send.reset_mock()
    asyncio.run(cog.deadletters.callback(cog, ctx, "whisper", "99"))
    assert "Page 99 does not exist" in ctx.send.await_args.args[0]

    ctx.send.reset_mock()
    asyncio.run(cog.deadletters.callback(cog, ctx, "bogus"))
    assert "Unknown dead-letter queue" in ctx.send.await_args.args[0]


def test_deadletters_requeue_confirmation_permissions_and_mapping(monkeypatch):
    redis = _deadletter_redis()
    monkeypatch.setattr(misc, "redis_client", redis)
    bot, *_ = make_bot()
    cog = misc.MiscCog(bot)
    ctx = make_context(prefix="!")

    asyncio.run(cog.deadletters.callback(cog, ctx, "requeue", "whisper", "1"))
    prompt = ctx.send.await_args
    view = prompt.kwargs["view"]
    assert "Requeue 1 dead letter(s) from whisper (STT)" in prompt.args[0]
    assert "whisper_queue" in prompt.args[0]
    assert len(redis.lists["whisper_dead_queue"]) == 7
    assert len(redis.lists["whisper_queue"]) == 0

    other = _interaction(999)
    assert asyncio.run(view.interaction_check(other)) is False
    assert other.response.send_message.await_args.kwargs["ephemeral"] is True

    confirm = _find_button(view, "Confirm")
    interaction = _interaction(ctx.author.id)
    asyncio.run(confirm.callback(interaction))
    content = interaction.response.edit_message.await_args.kwargs["content"]
    assert "Requeued 1 dead letter(s)" in content
    assert "`whisper_queue` (1)" in content
    assert len(redis.lists["whisper_dead_queue"]) == 6
    requeued = json.loads(redis.lists["whisper_queue"][0])
    assert requeued["trace_id"] == "trace0"
    assert "dead_reason" not in requeued and "attempt" not in requeued

    # Wrapper records requeue their original payload to the recorded queue.
    ctx.send.reset_mock()
    asyncio.run(cog.deadletters.callback(cog, ctx, "requeue", "response", "1"))
    view = ctx.send.await_args.kwargs["view"]
    asyncio.run(_find_button(view, "Confirm").callback(_interaction(ctx.author.id)))
    assert redis.lists["response_queue"][0] == json.dumps(
        {"unique_id": "uid123", "message": "hello"}
    )
    assert len(redis.lists["voice_response_dead_queue"]) == 0


def test_requeue_mapping_for_personas_voice_and_speech_refusal():
    # Generic response payloads use the invoking bot's text response queue.
    raw = json.dumps({"unique_id": "u1", "message": "hi", "dead_reason": "x", "attempt": 3})
    assert admin_commands.build_requeue_payload(raw, "response", "derf")[0] == "response_queue"
    assert (
        admin_commands.build_requeue_payload(raw, "response", "nic")[0]
        == "response_nic_queue"
    )

    # Full voice response jobs go back to the matching voice queue.
    voice_raw = json.dumps(
        {
            "unique_id": "u2",
            "trace_id": "t2",
            "message": "hi",
            "guild_id": 1,
            "channel_id": 2,
            "started_at_us": 123,
            "attempt": 3,
            "dead_reason": "pipeline_error",
        }
    )
    dest, payload, error = admin_commands.build_requeue_payload(
        voice_raw, "response", "derf"
    )
    assert error is None
    assert dest == "voice_response_queue"
    assert json.loads(payload)["attempt"] == 1
    dest, _payload, error = admin_commands.build_requeue_payload(
        voice_raw, "response", "nic"
    )
    assert error is None and dest == "voice_nic_response_queue"

    # Speech jobs infer destination from persona when the record has no queue.
    speech_record = json.dumps(
        {
            "stage": "synthesis",
            "dead_reason": "synthesis_failed",
            "raw": json.dumps({"persona": "nic", "attempt": 2, "text": "hi"}),
        }
    )
    dest, payload, error = admin_commands.build_requeue_payload(
        speech_record, "speech", "derf"
    )
    assert error is None
    assert dest == "audio_nic_queue"
    assert json.loads(payload)["attempt"] == 1

    # Unknown persona is refused rather than misrouted.
    refused = json.dumps(
        {"stage": "synthesis", "dead_reason": "synthesis_failed", "raw": "opaque"}
    )
    dest, payload, error = admin_commands.build_requeue_payload(
        refused, "speech", "derf"
    )
    assert dest is None and payload is None
    assert "cannot infer persona" in error

    # Mismatched persona and recorded queue is refused.
    mismatched = json.dumps(
        {
            "queue": "audio_queue",
            "stage": "synthesis",
            "raw": json.dumps({"persona": "nic", "attempt": 2}),
        }
    )
    dest, _payload, error = admin_commands.build_requeue_payload(
        mismatched, "speech", "derf"
    )
    assert dest is None and "does not match" in error


def test_speech_requeue_refusal_and_all_actions(monkeypatch):
    redis = _deadletter_redis()
    redis.lists["voice_speech_dead_queue"].append(
        json.dumps({"stage": "synthesis", "dead_reason": "x", "raw": "opaque"})
    )
    monkeypatch.setattr(misc, "redis_client", redis)
    bot, *_ = make_bot()
    cog = misc.MiscCog(bot)
    ctx = make_context(prefix="!")

    asyncio.run(cog.deadletters.callback(cog, ctx, "requeue", "speech", "2"))
    assert "Refused to requeue" in ctx.send.await_args.args[0]
    assert "view" not in ctx.send.await_args.kwargs
    assert len(redis.lists["voice_speech_dead_queue"]) == 2

    # Requeue all speech entries skips the unmappable one and asks first.
    ctx.send.reset_mock()
    asyncio.run(cog.deadletters.callback(cog, ctx, "requeue", "speech", "all"))
    prompt = ctx.send.await_args
    assert "Skipping 1 unmappable" in prompt.args[0]
    view = prompt.kwargs["view"]
    assert len(redis.lists["audio_queue"]) == 0
    asyncio.run(_find_button(view, "Confirm").callback(_interaction(ctx.author.id)))
    assert len(redis.lists["audio_queue"]) == 1
    assert len(redis.lists["voice_speech_dead_queue"]) == 1

    # Purge all whisper dead letters is confirmed and removes all selected.
    ctx.send.reset_mock()
    asyncio.run(cog.deadletters.callback(cog, ctx, "purge", "whisper", "all"))
    prompt = ctx.send.await_args
    view = prompt.kwargs["view"]
    assert "Purge 7 dead letter(s)" in prompt.args[0]
    cancel = _find_button(view, "Cancel")
    interaction = _interaction(ctx.author.id)
    asyncio.run(cancel.callback(interaction))
    assert "cancelled" in interaction.response.edit_message.await_args.kwargs["content"]
    assert len(redis.lists["whisper_dead_queue"]) == 7

    ctx.send.reset_mock()
    asyncio.run(cog.deadletters.callback(cog, ctx, "purge", "whisper", "all"))
    view = ctx.send.await_args.kwargs["view"]
    interaction = _interaction(ctx.author.id)
    asyncio.run(_find_button(view, "Confirm").callback(interaction))
    assert "Purged 7 dead letter(s)" in interaction.response.edit_message.await_args.kwargs["content"]
    assert len(redis.lists["whisper_dead_queue"]) == 0

    # All actions are capped.
    for index in range(5):
        redis.lists["whisper_dead_queue"].append(
            json.dumps({"trace_id": f"cap{index}", "dead_reason": "x", "attempt": 1})
        )
    plan = admin_commands.build_deadletter_plan(
        redis, ["whisper"], "requeue", "all", "derf", max_items=2
    )
    assert plan["truncated"] is True
    assert len(plan["entries"]) == 2


def test_errors_command_is_admin_only_and_shows_metadata_digest(monkeypatch):
    bot, _, _, _ = make_bot()
    cog = misc.MiscCog(bot)
    ctx = make_context()
    digest = {
        "total_lines": 5,
        "files_scanned": ["bot.log"],
        "groups": [
            {
                "logger": "bot.lms",
                "level": "ERROR",
                "event": "model.failed",
                "count": 4,
                "last_seen": "2026-12-27 12:00:00,000",
            }
        ],
    }
    seen = {}

    def fake_digest(*, max_groups):
        seen["max_groups"] = max_groups
        return digest

    monkeypatch.setattr(misc, "recent_error_digest", fake_digest)

    assert _required_permissions(cog.errors).get("manage_messages") is True
    asyncio.run(cog.errors.callback(cog, ctx, limit=99))
    assert seen["max_groups"] == 20
    text = "\n".join(call.args[0] for call in ctx.send.await_args_list)
    assert "4x" in text and "model.failed" in text and "5 matching" in text
    assert "private" not in text

    ctx.send.reset_mock()
    monkeypatch.setattr(
        misc,
        "recent_error_digest",
        lambda **_: {"total_lines": 0, "groups": [], "files_scanned": []},
    )
    asyncio.run(cog.errors.callback(cog, ctx, limit=10))
    assert "No recent" in ctx.send.await_args.args[0]


def test_health_formats_structured_tts_markers(monkeypatch):
    redis = FakeRedis()
    redis.set_with_ttl(
        "tts_ready:kokoro",
        json.dumps({"status": "ready", "provider": "kokoro", "voice": "am_adam"}),
        12,
    )
    redis.set_with_ttl(
        "tts_error:kokoro",
        json.dumps(
            {
                "error_type": "RuntimeError",
                "message": "model not warmed",
                "provider": "kokoro",
            }
        ),
        30,
    )
    monkeypatch.setattr(misc, "redis_client", redis)
    monkeypatch.setattr(
        admin_commands,
        "urlopen",
        lambda url, timeout=None: FakeHTTPResponse(200, '{"status":"ok","redis":true}'),
    )
    bot, *_ = make_bot()
    cog = misc.MiscCog(bot)
    ctx = make_context()
    asyncio.run(cog.health.callback(cog, ctx))
    fields = _embed_fields(ctx.send.await_args.kwargs["embed"])
    assert "tts_ready:kokoro: present (ttl 12s) = ready" in fields["TTS"]
    assert "error_type=RuntimeError" in fields["TTS"]
    assert "message=model not warmed" in fields["TTS"]
