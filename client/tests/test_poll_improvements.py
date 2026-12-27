import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from bot import poll
from bot.poll import PollCog, PollView, parse_duration, parse_poll_args


class FakeResponse:
    def __init__(self, delay=0):
        self.messages = []
        self.delay = delay

    async def send_message(self, content=None, **kwargs):
        if self.delay:
            await asyncio.sleep(self.delay)
        self.messages.append((content, kwargs))


class FakeUser:
    def __init__(
        self,
        user_id,
        *,
        manage_messages=False,
        manage_guild=False,
        administrator=False,
        with_permissions=True,
    ):
        self.id = user_id
        if with_permissions:
            self.guild_permissions = SimpleNamespace(
                manage_messages=manage_messages,
                manage_guild=manage_guild,
                administrator=administrator,
            )


class FakeInteraction:
    def __init__(self, user, response=None):
        self.user = user
        self.response = response or FakeResponse()


async def create_poll(cog, raw, *, author_id=1, message=None):
    if message is None:
        message = SimpleNamespace(edit=AsyncMock())
    ctx = SimpleNamespace(
        author=SimpleNamespace(id=author_id),
        send=AsyncMock(return_value=message),
    )
    await cog.poll.callback(cog, ctx, question=raw)
    view = ctx.send.await_args.kwargs["view"]
    return ctx, message, view


async def settle(cog):
    for _ in range(3):
        if cog.active_polls:
            await asyncio.gather(*list(cog.active_polls), return_exceptions=True)
        await asyncio.sleep(0)


def test_parse_legacy_and_quoted_polls():
    legacy = parse_poll_args("Is tea good?")
    assert legacy.question == "Is tea good?"
    assert legacy.options == ("Yes", "No")
    assert legacy.duration == 300
    assert legacy.legacy_yes_no is True

    spec = parse_poll_args('"Lunch?" "Pizza" "Tacos" 5m')
    assert spec.question == "Lunch?"
    assert spec.options == ("Pizza", "Tacos")
    assert spec.duration == 300
    assert spec.legacy_yes_no is False

    timed_legacy = parse_poll_args('"Release today?" 2m')
    assert timed_legacy.options == ("Yes", "No")
    assert timed_legacy.duration == 120
    assert timed_legacy.legacy_yes_no is True


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("30s", 30),
        ("60s", 60),
        ("5m", 300),
        ("2h", 7200),
        ("90", 90),
        ("2H", 7200),
        ("1.5m", 90),
    ],
)
def test_parse_duration_valid(raw, expected):
    assert parse_duration(raw) == expected


@pytest.mark.parametrize(
    "raw,match",
    [
        ("", "empty"),
        ("29s", "at least"),
        ("0s", "at least"),
        ("25h", "at most"),
        ("5x", "Invalid duration"),
        ("abc", "Invalid duration"),
        ("-5m", "Invalid duration"),
    ],
)
def test_parse_duration_invalid(raw, match):
    with pytest.raises(ValueError, match=match):
        parse_duration(raw)


@pytest.mark.parametrize(
    "raw,match",
    [
        ("", "Give a question"),
        ('"Question?" "Only one"', "between 2 and 10"),
        ('"Question?" "A" "A"', "unique"),
        ('"Question?" "A', "quotes"),
        ('"Question?" "A" "B" 5s', "at least"),
        ('"Question?" "A" "B" 25h', "at most"),
        ('"Question?" "A" "B" 5x', "Invalid duration"),
        ('"" "A" "B"', "Question cannot be empty"),
        ('"Question?" "A" "B"', None),
    ],
)
def test_parse_poll_args_validation(raw, match):
    if match is None:
        spec = parse_poll_args(raw)
        assert spec.options == ("A", "B")
        assert spec.legacy_yes_no is False
    else:
        with pytest.raises(ValueError, match=match):
            parse_poll_args(raw)


def test_parse_options_count_bounds():
    ten_options = " ".join(f'"Option {index}"' for index in range(10))
    spec = parse_poll_args(f'"Question?" {ten_options}')
    assert len(spec.options) == 10

    eleven_options = " ".join(f'"Option {index}"' for index in range(11))
    with pytest.raises(ValueError, match="between 2 and 10"):
        parse_poll_args(f'"Question?" {eleven_options}')

    with pytest.raises(ValueError, match="between 2 and 10"):
        parse_poll_args('"Question?" "Option 1"')


def test_parse_escapes_mentions_and_enforces_lengths():
    spec = parse_poll_args(
        '"Hi @everyone <@123456789012345678>" '
        '"Vote @here" "Role <@&123456789012345678>"'
    )
    assert "@everyone" not in spec.question
    assert "<@123456789012345678>" not in spec.question
    assert "\u200b" in spec.question
    assert "@here" not in spec.options[0]
    assert "<@&123456789012345678>" not in spec.options[1]

    max_question = "q" * poll.MAX_QUESTION_LENGTH
    max_option = "o" * poll.MAX_OPTION_LENGTH
    spec = parse_poll_args(f'"{max_question}" "{max_option}" "Other"')
    assert len(spec.question) == poll.MAX_QUESTION_LENGTH
    assert len(spec.options[0]) == poll.MAX_OPTION_LENGTH

    with pytest.raises(ValueError, match="at most 256"):
        parse_poll_args(f'"{"q" * (poll.MAX_QUESTION_LENGTH + 1)}" "A" "B"')
    with pytest.raises(ValueError, match="at most 80"):
        parse_poll_args(
            f'"Question?" "{"o" * (poll.MAX_OPTION_LENGTH + 1)}" "B"'
        )

    collapsible = parse_poll_args('"Question?" "Line one\nline two" "Other"')
    assert collapsible.options[0] == "Line one line two"


@pytest.mark.parametrize("raw", ["Tea? @everyone", '"Tea? @everyone"'])
def test_simple_yes_no_poll_gets_live_votes_and_escapes_send(raw, monkeypatch):
    monkeypatch.setattr(poll, "POLL_SECONDS", 0)

    async def scenario():
        cog = PollCog(None)
        ctx, message, view = await create_poll(cog, raw, author_id=10)
        sent = ctx.send.await_args
        assert sent.kwargs["allowed_mentions"].to_dict() == {"parse": []}
        assert "@everyone" not in sent.kwargs["embed"].description

        await view.yes_button.callback(FakeInteraction(FakeUser(42)))
        live = message.edit.await_args.kwargs["embed"]
        assert live.title == "📊 New Poll!"
        assert "Yes: 1 (100%)" in live.description
        assert "No: 0 (0%)" in live.description
        assert "allowed_mentions" in message.edit.await_args.kwargs

        await view.no_button.callback(FakeInteraction(FakeUser(43)))
        await asyncio.gather(*cog.active_polls, return_exceptions=True)
        assert not cog.active_polls

        final = message.edit.await_args.kwargs["embed"]
        assert final.title == "📋 Poll Ended!"
        assert "Yes: 1 (50%)" in final.description
        assert "No: 1 (50%)" in final.description
        assert view.is_finished() and view.is_closed
        assert all(child.disabled for child in view.children)
        assert view.voters == {}

        late = FakeInteraction(FakeUser(44))
        await view.no_button.callback(late)
        assert "ended" in late.response.messages[0][0]
        assert view.vote_counts == [1, 1]

    asyncio.run(scenario())


def test_custom_poll_editable_vote_and_live_results():
    async def scenario():
        cog = PollCog(None)
        _, message, view = await create_poll(
            cog, '"Lunch?" "Pizza" "Tacos" 30s', author_id=10
        )
        assert view.options == ["Pizza", "Tacos"]
        assert view.legacy_yes_no is False

        first = FakeInteraction(FakeUser(1))
        await view.option_buttons[0].callback(first)
        assert "Pizza" in first.response.messages[0][0]
        live = message.edit.await_args.kwargs["embed"].description
        assert "Pizza: 1 (100%)" in live
        assert "Tacos: 0 (0%)" in live

        second = FakeInteraction(FakeUser(2))
        await view.option_buttons[1].callback(second)
        live = message.edit.await_args.kwargs["embed"].description
        assert "Pizza: 1 (50%)" in live
        assert "Tacos: 1 (50%)" in live

        changed = FakeInteraction(FakeUser(1))
        await view.option_buttons[1].callback(changed)
        assert "changed" in changed.response.messages[0][0].lower()
        live = message.edit.await_args.kwargs["embed"].description
        assert "Pizza: 0 (0%)" in live
        assert "Tacos: 2 (100%)" in live
        assert len(view.voters) == 2
        assert sum(view.vote_counts) == 2

        edits_before = message.edit.await_count
        duplicate = FakeInteraction(FakeUser(1))
        await view.option_buttons[1].callback(duplicate)
        assert "already voted" in duplicate.response.messages[0][0]
        assert message.edit.await_count == edits_before
        assert view.vote_counts == [0, 2]

        await cog.cog_unload()
        assert not cog.active_polls

    asyncio.run(scenario())


def test_concurrent_votes_count_user_once():
    async def scenario():
        cog = PollCog(None)
        _, _, view = await create_poll(
            cog, '"Race?" "A" "B" 30s', author_id=1
        )
        first = FakeInteraction(FakeUser(7), FakeResponse(delay=0.01))
        second = FakeInteraction(FakeUser(7), FakeResponse())
        await asyncio.gather(
            view.option_buttons[0].callback(first),
            view.option_buttons[1].callback(second),
        )
        assert len(view.voters) == 1
        assert sum(view.vote_counts) == 1
        assert view.vote_counts == [0, 1]
        await cog.cog_unload()

    asyncio.run(scenario())


def test_vote_still_counts_when_live_edit_fails():
    async def scenario():
        cog = PollCog(None)
        message = SimpleNamespace(edit=AsyncMock(side_effect=RuntimeError("boom")))
        _, _, view = await create_poll(
            cog, '"Lunch?" "Pizza" "Tacos" 30s', message=message
        )
        interaction = FakeInteraction(FakeUser(1))
        await view.option_buttons[0].callback(interaction)
        assert view.vote_counts == [1, 0]
        assert view.voters == {1: 0}
        assert interaction.response.messages
        await cog.cog_unload()

    asyncio.run(scenario())


def test_early_close_requires_creator_or_moderator_and_cleans_up():
    async def scenario():
        cog = PollCog(None)
        _, message, view = await create_poll(
            cog, '"Close?" "A" "B" 30s', author_id=10
        )
        await view.option_buttons[0].callback(FakeInteraction(FakeUser(1)))
        message.edit.reset_mock()

        outsider = FakeInteraction(SimpleNamespace(id=20))
        await view.close_button.callback(outsider)
        assert not view.is_closed and not view.is_finished()
        assert "creator" in outsider.response.messages[0][0]
        assert message.edit.await_count == 0

        # A user without guild permissions (e.g. DM) is denied safely.
        plain_user = FakeInteraction(FakeUser(21, with_permissions=False))
        await view.close_button.callback(plain_user)
        assert not view.is_closed
        assert "creator" in plain_user.response.messages[0][0]

        creator = FakeInteraction(FakeUser(10, with_permissions=False))
        await view.close_button.callback(creator)
        assert view.is_closed and view.is_finished()
        assert all(child.disabled for child in view.children)
        assert view.voters == {}
        assert "closed" in creator.response.messages[0][0]

        final = message.edit.await_args.kwargs["embed"]
        assert final.title == "📋 Poll Ended!"
        assert "A: 1 (100%)" in final.description
        assert "B: 0 (0%)" in final.description

        await settle(cog)
        assert view.task.cancelled()
        assert not cog.active_polls

        late = FakeInteraction(FakeUser(30))
        await view.option_buttons[1].callback(late)
        assert "ended" in late.response.messages[0][0]
        assert view.vote_counts == [1, 0]

        denied_after = FakeInteraction(SimpleNamespace(id=20))
        await view.close_button.callback(denied_after)
        assert "ended" in denied_after.response.messages[0][0]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "permissions",
    [
        {"manage_messages": True},
        {"manage_guild": True},
        {"administrator": True},
    ],
)
def test_moderator_permissions_can_end_poll(permissions):
    async def scenario():
        cog = PollCog(None)
        _, message, view = await create_poll(
            cog, '"Close?" "A" "B" 30s', author_id=10
        )
        moderator = FakeInteraction(FakeUser(20, **permissions))
        await view.close_button.callback(moderator)
        assert view.is_closed
        assert message.edit.await_args.kwargs["embed"].title == "📋 Poll Ended!"
        await settle(cog)
        assert view.task.cancelled()
        assert not cog.active_polls

    asyncio.run(scenario())


def test_poll_command_reports_friendly_validation_errors():
    async def scenario():
        cog = PollCog(None)
        invalid = [
            "",
            '"Question?" "Only one"',
            '"Question?" "A" "B" 5s',
            '"Question?" "A" "B" 25h',
            '"Question?" "A" "B" 5x',
            '"Question?" "A" "A"',
            '"Question?" "A',
            f'"{"q" * (poll.MAX_QUESTION_LENGTH + 1)}" "A" "B"',
        ]
        for raw in invalid:
            ctx = SimpleNamespace(author=SimpleNamespace(id=1), send=AsyncMock())
            await cog.poll.callback(cog, ctx, question=raw)
            assert "❌" in ctx.send.await_args.args[0]
            assert "view" not in ctx.send.await_args.kwargs
        assert not cog.active_polls

    asyncio.run(scenario())


def test_active_poll_limit_is_enforced(monkeypatch):
    monkeypatch.setattr(poll, "MAX_ACTIVE_POLLS", 1)

    async def scenario():
        cog = PollCog(None)
        _, _, view = await create_poll(cog, '"First?" "A" "B" 30s', author_id=1)
        assert len(cog.active_polls) == 1

        ctx = SimpleNamespace(author=SimpleNamespace(id=2), send=AsyncMock())
        await cog.poll.callback(cog, ctx, question="Is tea good?")
        assert "Too many active polls" in ctx.send.await_args.args[0]
        assert len(cog.active_polls) == 1

        await cog.cog_unload()
        assert not cog.active_polls
        assert view.is_closed

    asyncio.run(scenario())


def test_poll_view_defaults_are_compatible():
    view = PollView()
    assert view.options == ["Yes", "No"]
    assert view.votes_yes == 0 and view.votes_no == 0
    assert view.yes_button.label == "👍 Yes"
    assert view.no_button.label == "👎 No"
    assert len(view.children) == 3
    assert discord.ButtonStyle.success == view.yes_button.style
