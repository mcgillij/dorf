import asyncio
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from discord.ext import commands

from bot import config, faction


def _required_permissions(command):
    required = {}
    for check in command.checks:
        predicate = getattr(check, "predicate", None) or check
        code = getattr(predicate, "__code__", None)
        closure = getattr(predicate, "__closure__", None)
        if not code or not closure:
            continue
        for name, cell in zip(code.co_freevars, closure):
            if name == "perms":
                required.update(cell.cell_contents)
    return required


@pytest.fixture
def faction_env(tmp_path, monkeypatch):
    monkeypatch.setattr(faction, "FACTION_DB", tmp_path / "faction.db")
    monkeypatch.setattr(config, "GUILD_ID", "42")
    monkeypatch.setattr(config, "CHAT_CHANNEL_ID", 73)
    monkeypatch.setattr(faction.tasks.Loop, "start", Mock())
    channel = SimpleNamespace(guild=SimpleNamespace(id=42), send=AsyncMock())
    bot = SimpleNamespace(
        get_channel=Mock(return_value=channel),
        get_user=Mock(return_value=SimpleNamespace(display_name="Member")),
        fetch_user=AsyncMock(),
    )
    cog = faction.FactionCog(bot)
    ctx = SimpleNamespace(
        guild=SimpleNamespace(id=42, get_member=Mock(return_value=None)),
        author=SimpleNamespace(
            id=900,
            display_name="Admin",
            name="Admin",
            guild_permissions=SimpleNamespace(manage_guild=True),
        ),
        send=AsyncMock(),
    )
    yield cog, channel, ctx, bot


def _user_ctx(user_id=555, name="Player"):
    return SimpleNamespace(
        guild=SimpleNamespace(id=42, get_member=Mock(return_value=None)),
        author=SimpleNamespace(
            id=user_id,
            display_name=name,
            name=name,
            guild_permissions=SimpleNamespace(manage_guild=False),
        ),
        send=AsyncMock(),
    )


def test_war_extend_persists_custom_end_and_warnings_use_it(faction_env):
    cog, channel, ctx, _bot = faction_env
    start = datetime.now(timezone.utc)
    cog._advance_war(start=True)
    with closing(sqlite3.connect(faction.FACTION_DB)) as db:
        initial_end = datetime.fromisoformat(
            db.execute("SELECT ends_at FROM war_state WHERE id = 1").fetchone()[0]
        )
    asyncio.run(cog.extendwar.callback(cog, ctx, "2d"))
    assert "extended" in ctx.send.await_args.args[0]
    with closing(sqlite3.connect(faction.FACTION_DB)) as db:
        extended_end = datetime.fromisoformat(
            db.execute("SELECT ends_at FROM war_state WHERE id = 1").fetchone()[0]
        )
        assert timedelta(hours=47) < extended_end - initial_end < timedelta(hours=49)

        # A war started 8 days ago stays active when ends_at was extended.
        db.execute(
            "UPDATE war_state SET started_at = ?, ends_at = ?, warning_24h_sent = 0",
            (
                (start - timedelta(days=8)).isoformat(),
                (start + timedelta(hours=20)).isoformat(),
            ),
        )
        db.commit()
        assert cog._advance_war() is not None
        assert db.execute("SELECT COUNT(*) FROM war_matches").fetchone() == (0,)

    asyncio.run(cog._send_war_warnings())
    channel.send.assert_awaited_once()
    assert "24 hours" in channel.send.await_args.args[0]
    with closing(sqlite3.connect(faction.FACTION_DB)) as db:
        assert db.execute(
            "SELECT warning_24h_sent FROM war_state WHERE id = 1"
        ).fetchone() == (1,)

    # Extending past the warning window re-arms the warning for the new end.
    before = sqlite3.connect(faction.FACTION_DB)
    with before:
        before.execute(
            "UPDATE war_state SET warning_24h_sent = 1, warning_1h_sent = 1"
        )
    before.close()
    asyncio.run(cog.extendwar.callback(cog, ctx, "3d"))
    with closing(sqlite3.connect(faction.FACTION_DB)) as db:
        flags = db.execute(
            "SELECT warning_24h_sent, warning_12h_sent, warning_1h_sent FROM war_state"
        ).fetchone()
        assert flags == (0, 0, 0)

    asyncio.run(cog.war_status.callback(cog, ctx))
    embed = [call.kwargs["embed"] for call in ctx.send.await_args_list if "embed" in call.kwargs][0]
    fields = {field.name: field.value for field in embed.fields}
    assert "🏁 War Ends" in fields
    assert fields["⏳ Time Remaining"] != "The war has ended!"


def test_extendwar_validation_and_expired_war(faction_env):
    cog, _channel, ctx, _bot = faction_env
    asyncio.run(cog.extendwar.callback(cog, ctx, "2d"))
    assert "No war" in ctx.send.await_args.args[0]

    cog._advance_war(start=True)
    for invalid in ("0", "-1", "abc", "1000d"):
        ctx.send.reset_mock()
        asyncio.run(cog.extendwar.callback(cog, ctx, invalid))
        message = ctx.send.await_args.args[0]
        assert "duration" in message or "cannot exceed" in message or "positive" in message

    with closing(sqlite3.connect(faction.FACTION_DB)) as db, db:
        db.execute(
            "UPDATE war_state SET ends_at = ?",
            ((datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(),),
        )
    ctx.send.reset_mock()
    asyncio.run(cog.extendwar.callback(cog, ctx, "1d"))
    assert "already reached its end time" in ctx.send.await_args.args[0]


def test_endwar_archives_once_announces_and_is_idempotent(faction_env):
    cog, channel, ctx, bot = faction_env
    cog._advance_war(start=True)
    now = datetime.now(timezone.utc)
    cog._score(77, ["🐺"], now)
    with closing(sqlite3.connect(faction.FACTION_DB)) as db:
        faction_id = db.execute(
            "SELECT faction_id FROM user_factions WHERE user_id = 77"
        ).fetchone()[0]
        db.execute(
            "UPDATE faction_scores SET usage_count = 9 WHERE faction_id = ?",
            (faction_id,),
        )
        db.commit()

    asyncio.run(cog.endwar.callback(cog, ctx))
    assert "ended the war" in ctx.send.await_args.args[0]
    assert "archived" in ctx.send.await_args.args[0]
    channel.send.assert_awaited_once()
    assert "The emoji war has ended" in channel.send.await_args.args[0]
    with closing(sqlite3.connect(faction.FACTION_DB)) as db:
        assert db.execute(
            "SELECT started_at, ends_at FROM war_state WHERE id = 1"
        ).fetchone() == (None, None)
        assert db.execute("SELECT COUNT(*) FROM faction_scores").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM user_factions").fetchone() == (0,)
        matches = db.execute(
            "SELECT started_at, ended_at, end_reason, winner_name, scores_json "
            "FROM war_matches"
        ).fetchall()
        assert len(matches) == 1
        assert matches[0][0] and matches[0][1]
        assert matches[0][2] == "ended"
        assert matches[0][3]
        assert db.execute("SELECT COUNT(*) FROM war_history").fetchone() == (3,)
        history_score = db.execute(
            "SELECT usage_count FROM war_history WHERE faction_id = ?",
            (faction_id,),
        ).fetchone()[0]
        assert history_score == 9

    # Repeated end/finalizer calls do not duplicate the archive.
    ctx.send.reset_mock()
    asyncio.run(cog.endwar.callback(cog, ctx))
    assert "No war" in ctx.send.await_args.args[0]
    asyncio.run(cog.check_war_end())
    restarted = faction.FactionCog(bot)
    asyncio.run(restarted.check_war_end())
    with closing(sqlite3.connect(faction.FACTION_DB)) as db:
        assert db.execute("SELECT COUNT(*) FROM war_matches").fetchone() == (1,)
        assert db.execute("SELECT COUNT(*) FROM war_history").fetchone() == (3,)

    ctx.send.reset_mock()
    asyncio.run(cog.show_war_history.callback(cog, ctx))
    text = ctx.send.await_args.args[0]
    assert "started" in text and "ended" in text and "Winner" in text
    assert "Atiyas" in text or "Rosies" in text or "Booms" in text


def test_cancelwar_discards_scores_without_history_or_announcement(faction_env):
    cog, channel, ctx, _bot = faction_env
    cog._advance_war(start=True)
    cog._score(77, ["🐺"], datetime.now(timezone.utc))
    asyncio.run(cog.cancelwar.callback(cog, ctx))
    assert "cancelled the active war" in ctx.send.await_args.args[0]
    assert "Discarded" in ctx.send.await_args.args[0]
    channel.send.assert_not_awaited()
    with closing(sqlite3.connect(faction.FACTION_DB)) as db:
        assert db.execute(
            "SELECT started_at, ends_at FROM war_state WHERE id = 1"
        ).fetchone() == (None, None)
        assert db.execute("SELECT COUNT(*) FROM faction_scores").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM user_factions").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM war_history").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM war_matches").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM war_announcements").fetchone() == (0,)
    ctx.send.reset_mock()
    asyncio.run(cog.cancelwar.callback(cog, ctx))
    assert "No war" in ctx.send.await_args.args[0]


def test_rollover_archives_extended_war_only_once(faction_env):
    cog, _channel, _ctx, _bot = faction_env
    now = datetime.now(timezone.utc)
    with closing(sqlite3.connect(faction.FACTION_DB)) as db, db:
        db.execute(
            "UPDATE war_state SET started_at = ?, ends_at = ?",
            (
                (now - timedelta(days=9)).isoformat(),
                (now - timedelta(seconds=1)).isoformat(),
            ),
        )
        db.execute(
            "INSERT INTO faction_scores(faction_id, emoji, usage_count) VALUES (1, '🐺', 4)"
        )
    cog._advance_war()
    cog._advance_war()
    with closing(sqlite3.connect(faction.FACTION_DB)) as db:
        assert db.execute("SELECT COUNT(*) FROM war_matches").fetchone() == (1,)
        match = db.execute(
            "SELECT end_reason, ended_at FROM war_matches"
        ).fetchone()
        assert match[0] == "expired"
        ended = datetime.fromisoformat(match[1])
        assert ended <= now


def test_user_faction_choose_change_optout_leave_and_score(faction_env):
    cog, _channel, _ctx, _bot = faction_env
    cog._advance_war(start=True)
    player = _user_ctx(555, "Player")

    asyncio.run(cog.joinfaction.callback(cog, player, faction_name="rosies"))
    assert "joined" in player.send.await_args.args[0]
    with closing(sqlite3.connect(faction.FACTION_DB)) as db:
        assert db.execute(
            "SELECT faction_id FROM user_factions WHERE user_id = 555"
        ).fetchone() == (2,)

    asyncio.run(cog.joinfaction.callback(cog, player, faction_name="🐺"))
    assert "changed faction" in player.send.await_args.args[0]
    with closing(sqlite3.connect(faction.FACTION_DB)) as db:
        assert db.execute(
            "SELECT faction_id FROM user_factions WHERE user_id = 555"
        ).fetchone() == (1,)

    player.send.reset_mock()
    asyncio.run(cog.joinfaction.callback(cog, player, faction_name="nope"))
    assert "Unknown faction" in player.send.await_args.args[0]

    # Opting out keeps the assignment but ignores message and reaction events.
    asyncio.run(cog.optoutfaction.callback(cog, player, "on"))
    assert "preserved" in player.send.await_args.args[0]
    event_time = datetime.now(timezone.utc)
    message = SimpleNamespace(
        author=SimpleNamespace(id=555, bot=False),
        guild=SimpleNamespace(id=42),
        channel=SimpleNamespace(id=1),
        content="🐺🐺",
        created_at=event_time,
    )
    asyncio.run(cog.on_message(message))
    reaction = SimpleNamespace(
        message=SimpleNamespace(id=999, guild=SimpleNamespace(id=42)),
        emoji="🐺",
    )
    asyncio.run(cog.on_reaction_add(reaction, SimpleNamespace(id=555, bot=False)))
    with closing(sqlite3.connect(faction.FACTION_DB)) as db:
        assert db.execute("SELECT COUNT(*) FROM faction_scores").fetchone() == (0,)
        assert db.execute(
            "SELECT faction_id FROM user_factions WHERE user_id = 555"
        ).fetchone() == (1,)
        assert db.execute(
            "SELECT COUNT(*) FROM faction_optouts WHERE user_id = 555"
        ).fetchone() == (1,)

    asyncio.run(cog.factioninfo.callback(cog, player, 1))
    embed = player.send.await_args.kwargs["embed"]
    assert any("Opted out" in field.value for field in embed.fields)
    player.send.reset_mock()
    asyncio.run(cog.myfaction.callback(cog, player))
    assert "Opted out" in player.send.await_args.args[0]

    # Opting back in resumes scoring for the preserved faction.
    asyncio.run(cog.optoutfaction.callback(cog, player, "off"))
    asyncio.run(cog.on_message(message))
    with closing(sqlite3.connect(faction.FACTION_DB)) as db:
        assert db.execute(
            "SELECT usage_count FROM faction_scores WHERE faction_id = 1"
        ).fetchone() == (2,)

    asyncio.run(cog.leavefaction.callback(cog, player))
    assert "left" in player.send.await_args.args[0]
    with closing(sqlite3.connect(faction.FACTION_DB)) as db:
        assert db.execute(
            "SELECT COUNT(*) FROM user_factions WHERE user_id = 555"
        ).fetchone() == (0,)
        assert db.execute(
            "SELECT COUNT(*) FROM faction_optouts WHERE user_id = 555"
        ).fetchone() == (1,)
    assert cog._score(555, ["🐺"], datetime.now(timezone.utc)) is None
    with closing(sqlite3.connect(faction.FACTION_DB)) as db:
        assert db.execute(
            "SELECT usage_count FROM faction_scores WHERE faction_id = 1"
        ).fetchone() == (2,)

    # Joining explicitly clears opt-out and starts scoring again.
    asyncio.run(cog.joinfaction.callback(cog, player, faction_name="Booms"))
    assert "opt-out was cleared" in player.send.await_args.args[0]
    asyncio.run(cog.on_message(message))
    with closing(sqlite3.connect(faction.FACTION_DB)) as db:
        assert db.execute(
            "SELECT usage_count FROM faction_scores WHERE faction_id = 3"
        ).fetchone() == (2,)


def test_opted_out_unassigned_factioninfo_does_not_autoassign(faction_env):
    cog, _channel, _ctx, _bot = faction_env
    player = _user_ctx(777, "Opted")
    asyncio.run(cog.optoutfaction.callback(cog, player, "on"))
    player.send.reset_mock()
    asyncio.run(cog.factioninfo.callback(cog, player))
    assert "opted out" in player.send.await_args.args[0].lower()
    with closing(sqlite3.connect(faction.FACTION_DB)) as db:
        assert db.execute(
            "SELECT COUNT(*) FROM user_factions WHERE user_id = 777"
        ).fetchone() == (0,)

    player.send.reset_mock()
    asyncio.run(cog.optoutfaction.callback(cog, player))
    assert "opt-out is **on**" in player.send.await_args.args[0]
    player.send.reset_mock()
    asyncio.run(cog.optoutfaction.callback(cog, player, "bogus"))
    assert "Use `!optoutfaction on`" in player.send.await_args.args[0]


def test_war_admin_commands_require_manage_guild(faction_env):
    cog, _channel, _ctx, _bot = faction_env
    for command in (
        cog.startwar,
        cog.endwar,
        cog.cancelwar,
        cog.extendwar,
        cog.faction_assign,
        cog.factionscore,
    ):
        assert _required_permissions(command).get("manage_guild") is True
    denied = SimpleNamespace(
        author=SimpleNamespace(guild_permissions=SimpleNamespace(manage_guild=False)),
        permissions=SimpleNamespace(manage_guild=False),
    )
    check = getattr(cog.endwar.checks[0], "predicate", None) or cog.endwar.checks[0]
    with pytest.raises(commands.MissingPermissions):
        asyncio.run(check(denied))


def test_admin_faction_assign_and_score_adjustments(faction_env):
    cog, _channel, ctx, _bot = faction_env
    cog._advance_war(start=True)
    member = SimpleNamespace(id=77, display_name="Bob")
    asyncio.run(cog.faction_assign.callback(cog, ctx, member, faction_name="Booms"))
    assert "assigned" in ctx.send.await_args.args[0]
    with closing(sqlite3.connect(faction.FACTION_DB)) as db:
        assert db.execute(
            "SELECT faction_id FROM user_factions WHERE user_id = 77"
        ).fetchone() == (3,)

    ctx.send.reset_mock()
    asyncio.run(cog.factionscore.callback(cog, ctx, "add", "Atiyas", 50))
    assert "score 0 → 50" in ctx.send.await_args.args[0]
    with closing(sqlite3.connect(faction.FACTION_DB)) as db:
        assert db.execute(
            "SELECT SUM(usage_count) FROM faction_scores WHERE faction_id = 1"
        ).fetchone() == (50,)

    ctx.send.reset_mock()
    asyncio.run(cog.factionscore.callback(cog, ctx, "remove", "Atiyas", 999))
    assert "score 50 → 0" in ctx.send.await_args.args[0]
    assert "clamped" in ctx.send.await_args.args[0]
    with closing(sqlite3.connect(faction.FACTION_DB)) as db:
        assert db.execute(
            "SELECT COALESCE(SUM(usage_count), 0) FROM faction_scores WHERE faction_id = 1"
        ).fetchone() == (0,)

    ctx.send.reset_mock()
    asyncio.run(cog.factionscore.callback(cog, ctx, "set", "Rosies", 25))
    assert "score 0 → 25" in ctx.send.await_args.args[0]
    with closing(sqlite3.connect(faction.FACTION_DB)) as db:
        assert db.execute(
            "SELECT SUM(usage_count) FROM faction_scores WHERE faction_id = 2"
        ).fetchone() == (25,)

    for action, amount in (("add", -5), ("add", 0), ("remove", 0)):
        ctx.send.reset_mock()
        asyncio.run(cog.factionscore.callback(cog, ctx, action, "Rosies", amount))
        assert "negative" in ctx.send.await_args.args[0].lower() or "greater than zero" in ctx.send.await_args.args[0].lower()

    ctx.send.reset_mock()
    asyncio.run(cog.factionscore.callback(cog, ctx, "add", "Missing", 5))
    assert "Unknown faction" in ctx.send.await_args.args[0]

    # Adjustments are included in archived war history.
    asyncio.run(cog.endwar.callback(cog, ctx))
    with closing(sqlite3.connect(faction.FACTION_DB)) as db:
        assert db.execute(
            "SELECT usage_count FROM war_history WHERE faction_id = 2"
        ).fetchone() == (25,)

    ctx.send.reset_mock()
    asyncio.run(cog.factionscore.callback(cog, ctx, "add", "Rosies", 5))
    assert "No war is currently active" in ctx.send.await_args.args[0]

    # Other-guild member targets are rejected.
    cog._advance_war(start=True)
    other_member = SimpleNamespace(
        id=88, display_name="Other", guild=SimpleNamespace(id=999)
    )
    ctx.send.reset_mock()
    asyncio.run(cog.faction_assign.callback(cog, ctx, other_member, faction_name="Rosies"))
    assert "not in this server" in ctx.send.await_args.args[0]


def test_war_history_paginates_matches_and_legacy_rows(faction_env):
    cog, _channel, ctx, _bot = faction_env
    with closing(sqlite3.connect(faction.FACTION_DB)) as db, db:
        for index in range(4):
            ended = (datetime.now(timezone.utc) - timedelta(days=index + 1)).isoformat()
            db.execute(
                """INSERT INTO war_matches
                   (started_at, ended_at, end_reason, winner_faction_id,
                    winner_name, winner_symbol, scores_json)
                   VALUES (?, ?, 'ended', 1, 'Atiyas', '🐺', ?)""",
                (
                    (datetime.now(timezone.utc) - timedelta(days=index + 8)).isoformat(),
                    ended,
                    '[{"faction_id": 1, "name": "Atiyas", "symbol": "🐺", "score": 10}]',
                ),
            )
        legacy_ended = (datetime.now(timezone.utc) - timedelta(days=20)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        db.executemany(
            "INSERT INTO war_history (ended_at, faction_id, usage_count) VALUES (?, ?, ?)",
            [(legacy_ended, 1, 7), (legacy_ended, 2, 3)],
        )

    asyncio.run(cog.show_war_history.callback(cog, ctx, 1))
    first = ctx.send.await_args.args[0]
    assert "War History" in first and "page 1/2" in first
    assert "Winner" in first
    ctx.send.reset_mock()
    asyncio.run(cog.show_war_history.callback(cog, ctx, 2))
    second = ctx.send.await_args.args[0]
    assert "Legacy war" in second
    assert "Atiyas" in second and "Rosies" in second
    assert "page 2/2" in second
