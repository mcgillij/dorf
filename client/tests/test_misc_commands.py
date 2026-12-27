import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bot import misc


def make_context(*, prefix="!", author_id=42, guild_id=1):
    return SimpleNamespace(
        guild=SimpleNamespace(id=guild_id) if guild_id else None,
        channel=SimpleNamespace(id=10, send=AsyncMock()),
        author=SimpleNamespace(id=author_id, display_name="Author", mention="<@42>", bot=False),
        prefix=prefix,
        send=AsyncMock(),
    )


def make_bot(**overrides):
    bot = SimpleNamespace(
        name="derfbot",
        persona="derf",
        latency=0.123,
        help_command=None,
        launch_time=None,
    )
    for key, value in overrides.items():
        setattr(bot, key, value)
    return bot


def _sent_text(ctx):
    return "\n".join(call.args[0] for call in ctx.send.await_args_list)


def test_ping_reports_gateway_and_response_time():
    cog = misc.MiscCog(make_bot(latency=0.123))
    ctx = make_context()
    asyncio.run(cog.ping.callback(cog, ctx))
    text = _sent_text(ctx)
    assert "Pong!" in text
    assert "Gateway: 123ms" in text
    assert "Response:" in text and "ms" in text

    ctx.send.reset_mock()
    cog = misc.MiscCog(make_bot(latency=None))
    asyncio.run(cog.ping.callback(cog, ctx))
    assert "Gateway: n/a" in _sent_text(ctx)


def test_about_and_version_alias_show_safe_info(monkeypatch):
    monkeypatch.setenv("BOT_VERSION", "9.9.9")
    cog = misc.MiscCog(make_bot(name="nic_bot", persona="nic"))
    ctx = make_context(prefix="#")
    assert "version" in cog.about.aliases
    asyncio.run(cog.about.callback(cog, ctx))
    text = _sent_text(ctx)
    assert "nic_bot" in text
    assert "Nic, the DORF companion bot." in text
    assert "Persona: `nic` | Prefix: `#`" in text
    assert "Version: `9.9.9`" in text
    assert "Python:" in text
    assert "discord.py" in text
    assert "Uptime:" in text
    assert "test-discord-token" not in text

    monkeypatch.delenv("BOT_VERSION", raising=False)
    monkeypatch.delenv("DORF_VERSION", raising=False)
    monkeypatch.delenv("VERSION", raising=False)
    ctx.send.reset_mock()
    asyncio.run(cog.about.callback(cog, ctx))
    assert "Version: `0.1.0`" in _sent_text(ctx)


def test_uptime_uses_monotonic_clock_not_wall_clock(monkeypatch):
    cog = misc.MiscCog(make_bot())
    cog._started_monotonic = 1000.0
    # A wild launch_time must not affect monotonic uptime.
    cog.bot.launch_time = SimpleNamespace()
    monkeypatch.setattr(misc.time, "monotonic", lambda: 1000.0 + 3665)
    ctx = make_context()
    asyncio.run(cog.uptime.callback(cog, ctx))
    assert ctx.send.await_args.args[0] == "Uptime: 1h 1m 5s"

    ctx.send.reset_mock()
    cog._started_monotonic = None
    fixed_now = misc.discord.utils.utcnow()
    cog.bot.launch_time = fixed_now.replace(year=fixed_now.year - 1)
    asyncio.run(cog.uptime.callback(cog, ctx))
    assert "d " in ctx.send.await_args.args[0]


def test_check_bots_shows_configured_room_and_states_without_author_voice():
    channel = SimpleNamespace(id=2, name="voice", members=[])
    voice_client = SimpleNamespace(
        channel=channel,
        is_connected=lambda: True,
        is_listening=lambda: True,
        is_playing=lambda: False,
    )
    guild = SimpleNamespace(
        id=1,
        name="Test Guild",
        voice_client=voice_client,
        get_channel=lambda channel_id: channel if channel_id == 2 else None,
    )
    self_member = SimpleNamespace(
        id=100,
        bot=True,
        name="Derf",
        display_name="Derf",
        voice=SimpleNamespace(channel=channel),
    )
    peer_member = SimpleNamespace(
        id=200,
        bot=True,
        name="Nic",
        display_name="Nic",
        voice=SimpleNamespace(channel=channel),
    )
    human = SimpleNamespace(id=300, bot=False)
    channel.members = [self_member, peer_member, human]
    bot = make_bot(
        name="derfbot",
        user=SimpleNamespace(id=100, name="Derf"),
        get_guild=lambda guild_id: guild if guild_id == 1 else None,
        voice_session=SimpleNamespace(
            room=SimpleNamespace(guild_id=1, channel_id=2),
            captures_audio=True,
            _sink=object(),
            _capture_client=None,
        ),
    )
    cog = misc.MiscCog(bot)
    ctx = make_context()
    asyncio.run(cog.check_bots.callback(cog, ctx))
    text = _sent_text(ctx)
    assert "Configured room: Test Guild / #voice" in text
    assert "1 human listener(s)" in text
    assert "derfbot" in text and "connected in #voice" in text
    assert "listening" in text and "not playing" in text and "capture active" in text
    assert "**Nic**: in #voice (state unavailable from this bot)" in text
    assert "Derf:" not in text  # self line is shown once, not as a peer

    # No configured channel still returns a useful reply rather than raising.
    ctx.send.reset_mock()
    bot.get_guild = lambda guild_id: None
    bot.voice_session = SimpleNamespace(
        room=SimpleNamespace(guild_id=1, channel_id=2),
        captures_audio=False,
        _sink=None,
        _capture_client=None,
    )
    asyncio.run(cog.check_bots.callback(cog, ctx))
    text = _sent_text(ctx)
    assert "not found" in text
    assert "not connected" in text


def test_summarize_text_and_chunking(monkeypatch):
    calls = []

    async def fake_summarize(content, callback):
        calls.append((content, callback))
        return "summary " * 400

    monkeypatch.setattr(misc.lms, "summarize", fake_summarize)
    cog = misc.MiscCog(make_bot())
    ctx = make_context()
    asyncio.run(cog.summarize.callback(cog, ctx, text="  some long text  "))
    assert calls == [("some long text", None)]
    sent = [call.args[0] for call in ctx.send.await_args_list]
    assert len(sent) > 1
    assert all(len(chunk) <= 2000 for chunk in sent)
    assert sent[0].startswith("summary ")


def test_summarize_reply_and_fetched_reply(monkeypatch):
    async def fake_summarize(content, callback):
        assert content == "replied text"
        return "short summary"

    monkeypatch.setattr(misc.lms, "summarize", fake_summarize)
    cog = misc.MiscCog(make_bot())
    ctx = make_context()
    ctx.message = SimpleNamespace(referenced_message=SimpleNamespace(content="replied text"))
    asyncio.run(cog.summarize.callback(cog, ctx, text=None))
    assert ctx.send.await_args.args[0] == "short summary"

    ctx.send.reset_mock()
    ctx.channel.fetch_message = AsyncMock(
        return_value=SimpleNamespace(content="replied text")
    )
    ctx.message = SimpleNamespace(
        referenced_message=None,
        reference=SimpleNamespace(message_id=777),
    )
    asyncio.run(cog.summarize.callback(cog, ctx, text=None))
    ctx.channel.fetch_message.assert_awaited_once_with(777)
    assert ctx.send.await_args.args[0] == "short summary"


def test_summarize_url_uses_extracted_text_and_errors_are_clean(monkeypatch, caplog):
    calls = []

    async def fake_summarize(content, callback):
        calls.append(content)
        return "url summary"

    monkeypatch.setattr(misc.lms, "summarize", fake_summarize)
    monkeypatch.setattr(
        misc, "_fetch_readable_url", lambda url: "article body text"
    )
    cog = misc.MiscCog(make_bot())
    ctx = make_context()
    asyncio.run(cog.summarize.callback(cog, ctx, text="<https://example.com/a>"))
    assert calls == ["article body text"]
    assert ctx.send.await_args.args[0] == "url summary"

    # URL that returns no readable text.
    ctx.send.reset_mock()
    monkeypatch.setattr(misc, "_fetch_readable_url", lambda url: "")
    asyncio.run(cog.summarize.callback(cog, ctx, text="https://example.com/empty"))
    assert "extract readable text" in _sent_text(ctx)

    # URL fetch exception.
    def boom(url):
        raise RuntimeError("network down")

    ctx.send.reset_mock()
    monkeypatch.setattr(misc, "_fetch_readable_url", boom)
    asyncio.run(cog.summarize.callback(cog, ctx, text="https://example.com/boom"))
    assert "Could not fetch that URL" in _sent_text(ctx)


def test_summarize_handles_empty_too_long_and_lms_failure(monkeypatch, caplog):
    called = []

    async def fake_summarize(content, callback):
        called.append(content)
        raise RuntimeError("model down")

    monkeypatch.setattr(misc.lms, "summarize", fake_summarize)
    cog = misc.MiscCog(make_bot())
    ctx = make_context()

    asyncio.run(cog.summarize.callback(cog, ctx, text=None))
    assert "Nothing to summarize" in _sent_text(ctx)
    assert not called

    ctx.send.reset_mock()
    too_long = "secret-marker " * 2000
    asyncio.run(cog.summarize.callback(cog, ctx, text=too_long))
    assert "too long to summarize" in _sent_text(ctx)
    assert not called

    ctx.send.reset_mock()
    caplog.clear()
    secret = "do-not-log-this-content"
    asyncio.run(cog.summarize.callback(cog, ctx, text=secret))
    assert "Summarization failed" in _sent_text(ctx)
    assert called == [secret]
    assert secret not in caplog.text
