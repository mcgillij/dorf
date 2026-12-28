import asyncio
import logging
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import lmstudio as lms
import pytest

from bot import adventure, adventure_store, config, db
from bot.migrations import migration_status
from bot.ui import PaginatedView


@pytest.fixture(autouse=True)
def isolate_adventure_db(tmp_path, monkeypatch):
    path = tmp_path / "adventure.db"
    monkeypatch.setenv("ADVENTURE_DB", str(path))
    monkeypatch.setattr(config, "GUILD_ID", "73")
    return path


@pytest.fixture(autouse=True)
def run_model_inline(monkeypatch):
    async def run(fn):
        return fn()

    monkeypatch.setattr(adventure.asyncio, "to_thread", run)


def prediction(text):
    return lms.PredictionResult(
        content=text,
        parsed=text,
        stats=None,
        model_info=None,
        load_config=None,
        prediction_config=None,
    )


class FakeUser:
    def __init__(self, user_id, name="Adventurer"):
        self.id = user_id
        self.display_name = name
        self.name = name
        self.mention = f"<@{user_id}>"

    def __str__(self):
        return self.display_name


class FakeMessage:
    def __init__(self, message_id, content):
        self.id = message_id
        self.content = content
        self.edits = []
        self.add_reaction = AsyncMock()

    async def edit(self, **kwargs):
        self.edits.append(kwargs)
        if "content" in kwargs:
            self.content = kwargs["content"]


class FakeChannel:
    def __init__(self, channel_id):
        self.id = channel_id


class FakeCtx:
    def __init__(self, user_id=42, *, guild_id=73, channel_id=10, name="Adventurer"):
        self.author = FakeUser(user_id, name)
        self.guild = (
            SimpleNamespace(id=guild_id, get_member=lambda uid: None)
            if guild_id is not None
            else None
        )
        self.channel = FakeChannel(channel_id)
        self.sent = []
        self._next_id = 100

    async def send(self, content=None, **kwargs):
        message = FakeMessage(self._next_id, content)
        self._next_id += 1
        self.sent.append(SimpleNamespace(content=content, kwargs=kwargs, message=message))
        return message


class FakeBot:
    def __init__(self, leveling=None, wait_for=None):
        self.leveling = leveling
        if wait_for is not None:
            self.wait_for = wait_for

    def get_cog(self, name):
        if name == "Leveling":
            return self.leveling
        return None


def make_interaction(user_id=42):
    return SimpleNamespace(
        user=SimpleNamespace(id=user_id),
        response=SimpleNamespace(
            edit_message=AsyncMock(),
            send_message=AsyncMock(),
        ),
    )


def button(view, text):
    return next(child for child in view.children if text in child.label)


def latest_choice_view(ctx):
    for sent in reversed(ctx.sent):
        view = sent.kwargs.get("view")
        if isinstance(view, adventure.AdventureChoiceView):
            return view
    return None


def last_content(ctx):
    return ctx.sent[-1].content


async def wait_for_condition(predicate, timeout=2.0, message="condition not met"):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError(message)
        await asyncio.sleep(0)


async def start_and_wait(cog, ctx, *args):
    task = asyncio.create_task(cog.adventure.callback(cog, ctx, *args))
    await wait_for_condition(
        lambda: latest_choice_view(ctx) is not None or task.done()
    )
    if task.done():
        await task
    return task


async def click_choice(ctx, task, label, *, user_id=42):
    view = latest_choice_view(ctx)
    assert view is not None
    interaction = make_interaction(user_id)
    await button(view, label).callback(interaction)
    await wait_for_condition(lambda: task.done() or latest_choice_view(ctx) is not view)
    return view, interaction


def make_leveling(granted=100):
    leveling = SimpleNamespace(
        get_user_stats=AsyncMock(return_value="Ranger"),
        add_xp=AsyncMock(return_value=granted),
    )
    return leveling


def test_adventure_migrations_legacy_adoption_and_db_registration(tmp_path, monkeypatch):
    legacy_path = tmp_path / "legacy.db"
    with closing(sqlite3.connect(legacy_path)) as conn, conn:
        conn.execute(
            "CREATE TABLE adventure_quests ("
            "id INTEGER PRIMARY KEY, user_id INTEGER, wins INTEGER, losses INTEGER)"
        )
        conn.execute(
            "INSERT INTO adventure_quests(id, user_id, wins, losses) VALUES (1, 42, 2, 1)"
        )
        conn.execute(
            "CREATE TABLE adventure_history (id INTEGER PRIMARY KEY, user_id INTEGER)"
        )
    monkeypatch.setenv("ADVENTURE_DB", str(legacy_path))

    adventure_store.init_db()

    with closing(sqlite3.connect(legacy_path)) as conn:
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(adventure_quests)")
        }
        history_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(adventure_history)")
        }
        row = conn.execute(
            "SELECT user_id, wins, losses, scenario, difficulty, status "
            "FROM adventure_quests WHERE id = 1"
        ).fetchone()
        assert row == (42, 2, 1, "classic", "normal", "active")
        assert {
            "guild_id",
            "channel_id",
            "message_id",
            "turns",
            "chat_state",
            "last_prompt",
            "xp_earned",
            "created_at",
            "updated_at",
            "finished_at",
        } <= columns
        assert {"outcome", "xp_granted", "finished_at"} <= history_columns
        ledger = conn.execute(
            "SELECT version FROM schema_migrations ORDER BY version"
        ).fetchall()
        assert [row[0] for row in ledger] == [1, 2, 3]

    status = migration_status(
        legacy_path, adventure_store.ADVENTURE_MIGRATIONS, db_name="adventure.db"
    )
    assert status.up_to_date and status.applied_count == 3
    rerun = adventure_store.init_db()
    assert rerun is None

    specs = {spec.name: spec for spec in db.startup_database_specs()}
    assert "adventure.db" in specs
    assert specs["adventure.db"].path == str(legacy_path)
    assert specs["adventure.db"].migrations == adventure_store.ADVENTURE_MIGRATIONS
    assert any(
        str(path).endswith("adventure.db") for path in db.SQLITE_FILES
    )


def test_scenario_and_difficulty_math_and_validation():
    assert adventure_store.success_chance("Fight", "classic", "normal") == 0.5
    assert adventure_store.success_chance("Fight", "dungeon", "hard") == pytest.approx(0.25)
    assert adventure_store.success_chance("Run away", "classic", "easy") == 0.95
    assert adventure_store.success_chance("Run away", "classic", "hard") == 0.65
    assert adventure_store.reward_range(True, "classic", "normal") == (100, 150)
    assert adventure_store.reward_range(False, "classic", "normal") == (30, 50)
    hard_low, hard_high = adventure_store.reward_range(True, "classic", "hard")
    easy_low, easy_high = adventure_store.reward_range(True, "classic", "easy")
    assert hard_low > 100 and easy_low < 100 and hard_high > easy_high
    dungeon_low, dungeon_high = adventure_store.reward_range(True, "dungeon", "normal")
    assert dungeon_low > 100 and dungeon_high > 150
    assert adventure_store.normalize_scenario("bogus") is None
    assert adventure_store.normalize_difficulty("bogus") is None

    cog = adventure.Adventure(FakeBot())
    cog._model = Mock()
    ctx = FakeCtx()
    asyncio.run(cog.adventure.callback(cog, ctx, "start", "dungeon", "impossible"))
    assert "Invalid" in last_content(ctx)
    assert "classic" in last_content(ctx) and "hard" in last_content(ctx)
    assert cog._model.respond.call_count == 0
    assert adventure_store.get_active_quest(42) is None

    asyncio.run(cog.adventure.callback(cog, ctx, "start", "unknown"))
    assert "Invalid" in last_content(ctx)

    asyncio.run(cog.adventure.callback(cog, ctx, "help"))
    assert "Adventure controls" in last_content(ctx)
    assert "adventure_cancel" in last_content(ctx)


def test_defaults_and_explicit_start_persist_scenario_difficulty_and_prompt():
    cog = adventure.Adventure(FakeBot())
    cog._model = Mock(return_value=None)
    cog._model.respond.side_effect = [prediction("A road forks.")]
    ctx = FakeCtx()

    async def scenario():
        task = await start_and_wait(cog, ctx)
        active = adventure_store.get_active_quest(42)
        assert active["scenario"] == "classic"
        assert active["difficulty"] == "normal"
        state = adventure_store.decode_chat_state(active["chat_state"])
        assert "Classic Quest" in state["system"]
        assert "Normal" in state["system"]
        assert state["last_prompt"] == "A road forks."
        view = latest_choice_view(ctx)
        assert [child.label for child in view.children] == [
            "Run away",
            "Stealth",
            "Fight",
        ]
        await cog.adventure_cancel.callback(cog, ctx)
        await asyncio.wait_for(task, 2)

    asyncio.run(scenario())
    assert "cancelled" in last_content(ctx).lower()


def test_explicit_start_scenario_difficulty_and_cancel_round_trip():
    cog = adventure.Adventure(FakeBot())
    cog._model = Mock()
    cog._model.respond.side_effect = [prediction("A dungeon mouth opens.")]
    ctx = FakeCtx()

    async def scenario():
        task = await start_and_wait(cog, ctx, "start", "dungeon", "hard")
        active = adventure_store.get_active_quest(42)
        assert active["scenario"] == "dungeon"
        assert active["difficulty"] == "hard"
        state = adventure_store.decode_chat_state(active["chat_state"])
        assert "Dungeon Crawl" in state["system"]
        assert "Hard" in state["system"]

        await cog.adventure_status.callback(cog, ctx)
        status = last_content(ctx)
        assert "Dungeon Crawl" in status
        assert "Hard" in status
        assert "0 wins, 0 losses" in status
        assert "A dungeon mouth opens." in status

        await cog.adventure_cancel.callback(cog, ctx)
        await asyncio.wait_for(task, 2)
        assert "cancelled" in last_content(ctx).lower()
        assert adventure_store.get_active_quest(42) is None
        assert not cog.active_quests
        stats = adventure_store.get_user_stats(42)
        assert stats["cancelled"] == 1
        assert stats["history"][0]["outcome"] == "cancelled"

    asyncio.run(scenario())


def test_buttons_invoker_check_completion_stats_xp_once_and_no_content_logs(
    monkeypatch, caplog
):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(config, "GUILD_ID", "73")
    monkeypatch.setattr(adventure.random, "random", lambda: 0.1)
    monkeypatch.setattr(adventure.random, "randint", lambda low, high: low)
    leveling = make_leveling(granted=111)
    cog = adventure.Adventure(FakeBot(leveling))
    cog._model = Mock()
    secret = "CANARY_NARRATIVE_THAT_MUST_NOT_BE_LOGGED"
    cog._model.respond.side_effect = [
        prediction(f"Scene one {secret}"),
        prediction("Scene two"),
        prediction("Scene three"),
        prediction("The ending."),
    ]
    ctx = FakeCtx()

    async def scenario():
        task = await start_and_wait(cog, ctx, "dungeon", "hard")
        view1 = latest_choice_view(ctx)

        other = make_interaction(999)
        assert await view1.interaction_check(other) is False
        assert other.response.send_message.await_args.kwargs["ephemeral"] is True
        await button(view1, "Fight").callback(other)
        assert view1.choice is None
        assert not any(child.disabled for child in view1.children)

        first_interaction = None
        for turn in range(3):
            view = latest_choice_view(ctx)
            interaction = make_interaction(42)
            if turn == 0:
                first_interaction = interaction
            await button(view, "Fight").callback(interaction)
            assert view.choice == "Fight"
            assert all(child.disabled for child in view.children)
            assert interaction.response.edit_message.await_args.kwargs["view"] is view
            await wait_for_condition(
                lambda: task.done() or latest_choice_view(ctx) is not view
            )
            # Duplicate clicks are rejected without changing the choice.
            await button(view, "Run away").callback(interaction)
            assert view.choice == "Fight"

        await asyncio.wait_for(task, 2)
        assert first_interaction.response.edit_message.await_count >= 1
        assert cog._model.respond.call_count == 4
        assert leveling.get_user_stats.await_count == 1
        assert leveling.add_xp.await_count == 1
        # classic normal Fight was 100..150; dungeon hard scales it to 154..231.
        assert leveling.add_xp.await_args.args == (42, 154)
        assert leveling.add_xp.await_args.kwargs == {"guild": ctx.guild}
        sent = [item.content for item in ctx.sent]
        assert any("Victory!" in text for text in sent)
        assert any("111 XP" in text for text in sent)
        assert not cog.active_quests
        assert cog._runtimes == {}
        assert adventure_store.get_active_quest(42) is None
        stats = adventure_store.get_user_stats(42)
        assert stats["victories"] == 1
        assert stats["total"] == 1
        assert stats["xp_granted"] == 111
        entry = stats["history"][0]
        assert entry["scenario"] == "dungeon"
        assert entry["difficulty"] == "hard"
        assert entry["outcome"] == "victory"
        assert entry["wins"] == 3 and entry["losses"] == 0
        assert secret not in caplog.text

        # Personal stats command renders summary and bounded history.
        stats_ctx = FakeCtx()
        await cog.adventure_stats.callback(cog, stats_ctx)
        text = last_content(stats_ctx)
        assert "Adventure Stats" in text
        assert "Total adventures: **1**" in text
        assert "Victories: **1**" in text
        assert "Win rate: **100.0%**" in text
        assert "Total XP granted: **111**" in text
        assert "Dungeon Crawl" in text and "Hard" in text
        assert isinstance(stats_ctx.sent[-1].kwargs["view"], PaginatedView)

    asyncio.run(scenario())


def test_cancel_is_owner_only_and_releases_running_view_and_lock():
    leveling = make_leveling()
    cog = adventure.Adventure(FakeBot(leveling))
    cog._model = Mock()
    cog._model.respond.side_effect = [prediction("A long road."), prediction("Never used.")]
    ctx = FakeCtx()

    async def scenario():
        task = await start_and_wait(cog, ctx)
        view = latest_choice_view(ctx)

        other_ctx = FakeCtx(user_id=77)
        await cog.adventure_cancel.callback(cog, other_ctx)
        assert "don't have an active adventure" in last_content(other_ctx)
        assert adventure_store.get_active_quest(42) is not None

        await cog.adventure_cancel.callback(cog, ctx)
        await asyncio.wait_for(task, 2)
        assert all(child.disabled for child in view.children)
        assert view.finished
        assert any(
            "view" in edit for message in ctx.sent for edit in message.message.edits
        )
        assert "cancelled" in last_content(ctx).lower()
        assert not cog.active_quests
        assert not cog._running
        assert leveling.add_xp.await_count == 0
        stats = adventure_store.get_user_stats(42)
        assert stats["cancelled"] == 1

        await cog.adventure_cancel.callback(cog, ctx)
        assert "don't have an active adventure" in last_content(ctx)

    asyncio.run(scenario())


def test_timeout_disables_buttons_and_records_timeout(monkeypatch):
    monkeypatch.setattr(adventure, "QUEST_TIMEOUT_SECONDS", 0.05)
    leveling = make_leveling()
    cog = adventure.Adventure(FakeBot(leveling))
    cog._model = Mock()
    cog._model.respond.side_effect = [prediction("A tense moment.")]
    ctx = FakeCtx()

    async def scenario():
        task = await start_and_wait(cog, ctx)
        await asyncio.wait_for(task, 2)
        view = latest_choice_view(ctx)
        assert view.finished
        assert all(child.disabled for child in view.children)
        prompt_message = next(
            item.message
            for item in ctx.sent
            if isinstance(item.kwargs.get("view"), adventure.AdventureChoiceView)
        )
        assert any("view" in edit for edit in prompt_message.edits)
        assert "hesitated too long" in last_content(ctx)
        assert not cog.active_quests
        assert adventure_store.get_active_quest(42) is None
        stats = adventure_store.get_user_stats(42)
        assert stats["timeouts"] == 1
        assert stats["history"][0]["outcome"] == "timeout"
        assert leveling.add_xp.await_count == 0

    asyncio.run(scenario())


def test_direct_choice_view_invoker_disable_and_timeout():
    view = adventure.AdventureChoiceView(42)
    other = make_interaction(99)
    assert asyncio.run(view.interaction_check(other)) is False
    assert other.response.send_message.await_args.kwargs["ephemeral"] is True
    asyncio.run(button(view, "Fight").callback(other))
    assert view.choice is None
    assert not any(child.disabled for child in view.children)

    owner = make_interaction(42)
    asyncio.run(button(view, "Stealth").callback(owner))
    assert view.choice == "Stealth"
    assert view.finished
    assert all(child.disabled for child in view.children)
    assert owner.response.edit_message.await_args.kwargs["view"] is view

    again = make_interaction(42)
    asyncio.run(button(view, "Fight").callback(again))
    assert view.choice == "Stealth"
    assert again.response.send_message.await_args.kwargs["ephemeral"] is True

    timeout_view = adventure.AdventureChoiceView(42)
    message = SimpleNamespace(edit=AsyncMock(side_effect=RuntimeError("gone")))
    timeout_view.message = message
    asyncio.run(timeout_view.on_timeout())
    assert timeout_view.finished
    assert all(child.disabled for child in timeout_view.children)
    message.edit.assert_awaited_once_with(view=timeout_view)


def test_interaction_edit_falls_back_to_message_edit_and_ephemeral():
    view = adventure.AdventureChoiceView(42)
    message = SimpleNamespace(edit=AsyncMock())
    view.message = message
    interaction = SimpleNamespace(
        user=SimpleNamespace(id=42),
        response=SimpleNamespace(
            edit_message=AsyncMock(side_effect=RuntimeError("expired")),
            send_message=AsyncMock(),
        ),
    )
    asyncio.run(button(view, "Run away").callback(interaction))
    assert view.choice == "Run away"
    assert all(child.disabled for child in view.children)
    message.edit.assert_awaited_once_with(view=view)

    view2 = adventure.AdventureChoiceView(42)
    interaction2 = SimpleNamespace(
        user=SimpleNamespace(id=42),
        response=SimpleNamespace(
            edit_message=AsyncMock(side_effect=RuntimeError("expired")),
            send_message=AsyncMock(side_effect=RuntimeError("nope")),
        ),
    )
    asyncio.run(button(view2, "Fight").callback(interaction2))
    assert view2.choice == "Fight"


def test_persisted_quest_resumes_after_restart_with_fresh_message_ids(
    monkeypatch, isolate_adventure_db
):
    monkeypatch.setattr(adventure.random, "random", lambda: 0.1)
    monkeypatch.setattr(adventure.random, "randint", lambda low, high: low)
    leveling = make_leveling(granted=100)
    cog1 = adventure.Adventure(FakeBot(leveling))
    cog1._model = Mock()
    cog1._model.respond.side_effect = [
        prediction("Scene one."),
        prediction("Scene two."),
    ]
    ctx1 = FakeCtx()

    async def first_run():
        task = await start_and_wait(cog1, ctx1)
        await click_choice(ctx1, task, "Fight")
        await wait_for_condition(
            lambda: task.done()
            or (
                latest_choice_view(ctx1) is not None
                and latest_choice_view(ctx1).choice is None
            )
        )
        active = adventure_store.get_active_quest(42)
        assert active["wins"] == 1
        assert active["turns"] == 1
        assert active["last_prompt"] == "Scene two."
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert 42 in cog1.active_quests
        return active

    active = asyncio.run(first_run())
    assert active["status"] == "active"

    # Simulate stale old channel/message IDs from before the restart.
    with closing(sqlite3.connect(isolate_adventure_db)) as conn, conn:
        conn.execute(
            "UPDATE adventure_quests SET channel_id = 999999, message_id = 888888 "
            "WHERE id = ?",
            (active["id"],),
        )

    cog2 = adventure.Adventure(FakeBot(leveling))
    assert 42 in cog2.active_quests
    cog2._model = Mock()
    cog2._model.respond.side_effect = [
        prediction("Scene three."),
        prediction("The ending."),
    ]
    ctx2 = FakeCtx(channel_id=222)

    async def second_run():
        task = asyncio.create_task(cog2.adventure.callback(cog2, ctx2))
        await wait_for_condition(lambda: latest_choice_view(ctx2) is not None)
        assert cog2._model.respond.call_count == 0
        resume_text = last_content(ctx2)
        assert "Resuming your adventure!" in resume_text
        assert "Wins: **1**" in resume_text
        assert "Scene two." in resume_text
        resumed = adventure_store.get_active_quest(42)
        assert resumed["channel_id"] == 222
        assert resumed["message_id"] == ctx2.sent[-1].message.id

        await click_choice(ctx2, task, "Fight")
        await click_choice(ctx2, task, "Fight")
        await asyncio.wait_for(task, 2)
        assert cog2._model.respond.call_count == 2
        assert not cog2.active_quests
        assert adventure_store.get_active_quest(42) is None
        stats = adventure_store.get_user_stats(42)
        assert stats["victories"] == 1
        assert stats["history"][0]["wins"] == 3
        assert leveling.add_xp.await_count == 1

    asyncio.run(second_run())


def test_stale_persisted_quest_is_closed_gracefully():
    old = datetime.now(timezone.utc) - timedelta(days=2)
    row = adventure_store.create_quest(
        42, 73, 10, "wilds", "easy", now=old, last_prompt="Old scene"
    )
    assert row is not None
    assert adventure_store.get_active_quest(42) is not None

    cog = adventure.Adventure(FakeBot())
    assert not cog.active_quests
    assert adventure_store.get_active_quest(42) is None
    with closing(sqlite3.connect(adventure_store.resolve_db_path())) as conn:
        status = conn.execute(
            "SELECT status FROM adventure_quests WHERE id = ?", (row["id"],)
        ).fetchone()[0]
    assert status == "timed_out"
    stats = adventure_store.get_user_stats(42)
    assert stats["timeouts"] == 1
    ctx = FakeCtx()
    asyncio.run(cog.adventure_status.callback(cog, ctx))
    assert "no active adventure" in last_content(ctx)


def test_stats_pagination_and_other_member():
    cog = adventure.Adventure(FakeBot())
    for index in range(7):
        start = adventure_store.create_quest(42, 73, 10, "classic", "normal")
        adventure_store.finish_quest(
            start["id"],
            "victory" if index % 2 == 0 else "defeat",
            xp_granted=10 + index,
        )
    other = adventure_store.create_quest(43, 73, 10, "wilds", "easy")
    adventure_store.finish_quest(other["id"], "defeat", xp_granted=5)

    ctx = FakeCtx()
    asyncio.run(cog.adventure_stats.callback(cog, ctx))
    first = ctx.sent[0]
    text = first.content
    assert "Page 1/2" in text
    assert "Total adventures: **7**" in text
    assert "Victories: **4**" in text
    assert "Defeats: **3**" in text
    assert "Win rate: **57.1%**" in text
    assert "Total XP granted: **91**" in text
    view = first.kwargs["view"]
    interaction = make_interaction(42)
    asyncio.run(button(view, "Next").callback(interaction))
    page_two = interaction.response.edit_message.await_args.kwargs["content"]
    assert "Page 2/2" in page_two
    assert "History" in page_two

    other_ctx = FakeCtx()
    asyncio.run(cog.adventure_stats.callback(cog, other_ctx, "43"))
    other_text = last_content(other_ctx)
    assert "<@43>" in other_text
    assert "Total adventures: **1**" in other_text
    assert "Wildwood Expedition" in other_text

    member_ctx = FakeCtx()
    asyncio.run(
        cog.adventure_stats.callback(
            cog, member_ctx, SimpleNamespace(id=43, display_name="Bob")
        )
    )
    assert "Bob" in last_content(member_ctx)
    bad_ctx = FakeCtx()
    asyncio.run(cog.adventure_stats.callback(cog, bad_ctx, "not-a-member"))
    assert "Could not find that member" in last_content(bad_ctx)


def test_concurrent_same_user_lock_rejects_second_quest():
    cog = adventure.Adventure(FakeBot())
    cog._model = Mock()
    cog._model.respond.side_effect = [prediction("Scene one."), prediction("Unused.")]
    ctx = FakeCtx()

    async def scenario():
        task = await start_and_wait(cog, ctx)
        assert cog._model.respond.call_count == 1
        second = FakeCtx(user_id=42, name="Same")
        await cog.adventure.callback(cog, second)
        assert last_content(second) == "You're already on an adventure!"
        assert len(adventure_store.list_active_quests()) == 1
        assert cog._model.respond.call_count == 1
        await cog.adventure_cancel.callback(cog, ctx)
        await asyncio.wait_for(task, 2)
        assert not cog._running
        assert adventure_store.get_active_quest(42) is None

    asyncio.run(scenario())


def test_active_cap_and_history_retention_caps(monkeypatch):
    monkeypatch.setattr(adventure_store, "MAX_ACTIVE_QUESTS", 2)
    first = adventure_store.create_quest(1, 73, 10, "classic", "normal")
    second = adventure_store.create_quest(2, 73, 10, "classic", "normal")
    third = adventure_store.create_quest(3, 73, 10, "classic", "normal")
    active_ids = {row["id"] for row in adventure_store.list_active_quests()}
    assert second["id"] in active_ids and third["id"] in active_ids
    assert first["id"] not in active_ids
    expired = adventure_store.get_quest(first["id"])
    assert expired["status"] == "timed_out"
    assert adventure_store.get_user_stats(1)["timeouts"] == 1

    monkeypatch.setattr(adventure_store, "MAX_HISTORY_PER_USER", 2)
    for outcome in ("victory", "defeat", "victory"):
        quest = adventure_store.create_quest(
            9, 73, 10, "classic", "normal", max_active=10
        )
        adventure_store.finish_quest(quest["id"], outcome, xp_granted=1)
    history = adventure_store.get_user_stats(9)["history"]
    assert len(history) == 2
    assert history[0]["outcome"] == "victory"
    assert history[1]["outcome"] == "defeat"


def test_blank_model_response_releases_quest_and_records_error():
    cog = adventure.Adventure(FakeBot())
    cog._model = Mock()
    cog._model.respond.return_value = prediction("  \n")
    ctx = FakeCtx()

    with pytest.raises(RuntimeError, match="empty"):
        asyncio.run(cog.adventure.callback(cog, ctx))

    assert not ctx.sent
    assert not cog.active_quests
    assert not cog._running
    assert adventure_store.get_active_quest(42) is None
    stats = adventure_store.get_user_stats(42)
    assert stats["errors"] == 1
    assert stats["history"][0]["outcome"] == "error"


def test_reaction_fallback_still_works_and_disables_buttons(monkeypatch):
    monkeypatch.setattr(adventure.random, "random", lambda: 0.0)
    monkeypatch.setattr(adventure.random, "randint", lambda low, high: low)
    leveling = make_leveling()
    sent_message = FakeMessage(555, None)
    ctx = FakeCtx()
    ctx.send = AsyncMock(return_value=sent_message)
    reaction = SimpleNamespace(emoji="⚔️", message=sent_message)
    bot = FakeBot(
        leveling=leveling,
        wait_for=AsyncMock(return_value=(reaction, ctx.author)),
    )
    cog = adventure.Adventure(bot)
    cog._model = Mock()
    cog._model.respond.side_effect = [
        prediction("Scene one."),
        prediction("Scene two."),
        prediction("Scene three."),
        prediction("The end."),
    ]

    async def scenario():
        task = asyncio.create_task(cog.adventure.callback(cog, ctx))
        await asyncio.wait_for(task, 2)
        assert bot.wait_for.await_count == 3
        assert leveling.add_xp.await_count == 1
        assert not cog.active_quests
        # The view attached to the last chunk was disabled after each reaction.
        view_calls = [
            call.kwargs["view"]
            for call in ctx.send.await_args_list
            if "view" in call.kwargs
        ]
        assert len(view_calls) == 3
        assert all(view.finished for view in view_calls)
        assert all(
            child.disabled for view in view_calls for child in view.children
        )

    asyncio.run(scenario())
