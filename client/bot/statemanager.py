import asyncio
import logging
from contextlib import asynccontextmanager, closing
from threading import Lock

from discord.ext import commands

from bot.config import AvatarState
from bot.constants import AVATAR_STATE_DB_PATH
from bot.db import open_db
from bot.redis_client import redis_client

logger = logging.getLogger(__name__)

# Redis transport for the Godot pet (read via GET /api/avatar_state). The
# SQLite file remains as diagnostics/history; the old shared-file handshake
# with the pet is retired — the pet polls the api over HTTP instead.
AVATAR_STATE_KEY = "avatar_state"
AVATAR_STATE_TTL_S = 3600


def _initialize_database(db_path=AVATAR_STATE_DB_PATH):
    """Creates the database and table if they don't exist."""
    with closing(open_db(db_path)) as conn:
        cursor = conn.cursor()
        # Wait instead of failing with "database is locked" when another
        # process holds a write lock on the shared DB file.
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS avatar_state (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                state TEXT NOT NULL CHECK(state IN ('idle', 'talking', 'thinking', 'drawing')),
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.commit()
        # Only seed IDLE when the table is empty; seeding on every cog load
        # appended fake state events that could shadow the real latest state.
        cursor.execute("SELECT COUNT(*) FROM avatar_state")
        if cursor.fetchone()[0] == 0:
            cursor.execute(
                # test entries
                # "INSERT INTO avatar_state (state) VALUES (?)", (AvatarState.TALKING.value,)
                # "INSERT INTO avatar_state (state) VALUES (?)", (AvatarState.THINKING.value,)
                "INSERT INTO avatar_state (state) VALUES (?)",
                (AvatarState.IDLE.value,),
            )
            conn.commit()


def update_state(state: AvatarState):
    """Updates the avatar state (Redis for the pet, SQLite for history)."""
    # getattr() also accepts plain strings ("talking") alongside AvatarState
    # members, so standalone callers don't have to build the enum.
    state_value = getattr(state, "value", state)
    try:
        redis_client.set(AVATAR_STATE_KEY, state_value, ex=AVATAR_STATE_TTL_S)
    except Exception:
        # Redis down must never take the bot down; the pet just freezes on
        # its last state until the next successful write.
        logger.warning("avatar_state redis write failed", exc_info=True)
    with closing(open_db(AVATAR_STATE_DB_PATH)) as conn:
        cursor = conn.cursor()
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.execute("INSERT INTO avatar_state (state) VALUES (?)", (state_value,))
        conn.commit()
        # The table is append-only and grew unbounded (1 row per state
        # change); prune to the most recent 100 after each insert.
        cursor.execute(
            "DELETE FROM avatar_state WHERE id NOT IN "
            "(SELECT id FROM avatar_state ORDER BY id DESC LIMIT 100)"
        )
        conn.commit()


def get_current_state() -> str:
    """Retrieves the most recent avatar state from the database."""
    with closing(open_db(AVATAR_STATE_DB_PATH)) as conn:
        cursor = conn.cursor()
        cursor.execute("PRAGMA busy_timeout=5000")
        # Order by the AUTOINCREMENT id, not updated_at: CURRENT_TIMESTAMP
        # has 1-second resolution, so same-second writes tie and the winner
        # is arbitrary (a stale state could win).
        cursor.execute("SELECT state FROM avatar_state ORDER BY id DESC LIMIT 1")
        row = cursor.fetchone()
        return row[0] if row else AvatarState.IDLE.value


@asynccontextmanager
async def avatar_activity(bot, state: AvatarState):
    """Own only this operation's state, including on failure and cancellation."""
    # Look up the optional cog for every operation, including after a reload.
    get_cog = getattr(bot, "get_cog", None)
    manager = get_cog("StateManager") if get_cog else getattr(bot, "statemanager", None)
    if manager is None:
        yield
        return
    owner = object()

    async def publish(value):
        try:
            write = asyncio.create_task(asyncio.to_thread(manager.update_state, value, owner=owner))
            await asyncio.shield(write)
        except asyncio.CancelledError:
            # A thread outlives cancellation. Finish the write before releasing
            # this owner, or a delayed "thinking" could overwrite the cleanup.
            await asyncio.gather(write, return_exceptions=True)
            raise
        except Exception:
            logger.warning("avatar_state.write_failed state=%s", value.value)

    try:
        await publish(state)
        yield
    finally:
        await publish(AvatarState.IDLE)


class StateManager(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        # Jobs started by an older cog may finish after it has been reloaded.
        if not hasattr(bot, "_avatar_activities"):
            bot._avatar_activities = (Lock(), {})
        self._state_lock, self._active = bot._avatar_activities
        self.db_path = AVATAR_STATE_DB_PATH
        self._initialize_database()

    def _initialize_database(self):
        """Creates the database and table if they don't exist."""
        _initialize_database(self.db_path)

    def update_state(self, state: AvatarState, *, owner=None):
        # Different owners keep older completions from hiding active work.
        with self._state_lock:
            if state == AvatarState.IDLE:
                self._active.pop(owner, None)
            else:
                self._active[owner] = state
            for priority in (AvatarState.TALKING, AvatarState.DRAWING, AvatarState.THINKING):
                if priority in self._active.values():
                    update_state(priority)
                    return
            update_state(AvatarState.IDLE)

    def update_state_idle(self):
        logger.info("Updating state to IDLE")
        self.update_state(AvatarState.IDLE)

    def update_state_thinking(self):
        logger.info("Updating state to THINKING")
        self.update_state(AvatarState.THINKING)

    def update_state_talking(self):
        logger.info("Updating state to TALKING")
        self.update_state(AvatarState.TALKING)

    def update_state_drawing(self):
        logger.info("Updating state to DRAWING")
        self.update_state(AvatarState.DRAWING)

    def get_current_state(self) -> str:
        """Retrieves the most recent avatar state from the database."""
        return get_current_state()


async def setup(bot):
    await bot.add_cog(StateManager(bot))
    logger.info("StateManager Cog loaded.")
