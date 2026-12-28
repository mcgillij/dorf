import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

# These tests import bot.config, which fails at import time without credentials.
# Set test defaults before any bot module is imported so `pytest` and
# `just test` work on a fresh checkout without a filled-in client/.env.
for _name, _value in {
    "DISCORD_BOT_TOKEN": "test-discord-token",
    "NIC_DISCORD_BOT_TOKEN": "test-nic-token",
    "VOICE_CHANNEL_ID": "0",
    "CHAT_CHANNEL_ID": "0",
    "GUILD_ID": "0",
}.items():
    os.environ.setdefault(_name, _value)

# Keep tests from creating or modifying a real chat history database in the
# repository checkout, and pin history defaults regardless of the outer env.
_CHAT_HISTORY_DIR = tempfile.mkdtemp(prefix="dorf-chat-history-")
atexit.register(shutil.rmtree, _CHAT_HISTORY_DIR, ignore_errors=True)
os.environ["CHAT_HISTORY_DB"] = os.path.join(_CHAT_HISTORY_DIR, "chat_history.db")
os.environ["PREFERENCES_DB"] = os.path.join(_CHAT_HISTORY_DIR, "preferences.db")
os.environ["NOTES_DB"] = os.path.join(_CHAT_HISTORY_DIR, "notes.db")
os.environ["MODERATION_DB"] = os.path.join(_CHAT_HISTORY_DIR, "moderation.db")
os.environ["REMINDERS_DB"] = os.path.join(_CHAT_HISTORY_DIR, "reminders.db")
os.environ["NOTES_DB"] = os.path.join(_CHAT_HISTORY_DIR, "notes.db")
os.environ["SERVER_CONFIG_DB"] = os.path.join(_CHAT_HISTORY_DIR, "server_config.db")
os.environ["DORF_SWEEP_BACKUP_DIR"] = os.path.join(
    _CHAT_HISTORY_DIR, "sweep-backups"
)
os.environ["VOICE_OPS_DB"] = os.path.join(_CHAT_HISTORY_DIR, "voice_ops.db")
os.environ["VOICE_RESPONSES_DB"] = os.path.join(_CHAT_HISTORY_DIR, "voice_responses.db")
os.environ["ADVENTURE_DB"] = os.path.join(_CHAT_HISTORY_DIR, "adventure.db")
_MIGRATION_BACKUP_DIR = tempfile.mkdtemp(prefix="dorf-migration-backups-")
atexit.register(shutil.rmtree, _MIGRATION_BACKUP_DIR, ignore_errors=True)
os.environ["DORF_MIGRATION_BACKUP_DIR"] = _MIGRATION_BACKUP_DIR
os.environ["CHAT_HISTORY_MAX_MESSAGES"] = "40"
os.environ["CHAT_HISTORY_MAX_AGE_DAYS"] = "14"
os.environ["CHAT_HISTORY_MAX_CHARS"] = "8000"
os.environ["CHAT_HISTORY_RETENTION_DAYS"] = "90"
os.environ["CHAT_HISTORY_SESSION_TTL_HOURS"] = "24"
os.environ["LLM_TIMEOUT_S"] = "120"
os.environ["LLM_MAX_CONCURRENCY"] = "2"
# Keep unit tests on deterministic local stubs even if a developer has a live
# LM Studio model loaded and MODEL_TOOL_SELECTION is enabled in the shell.
os.environ.setdefault("MODEL_TOOL_SELECTION", "0")

# Make `import bot...` work when pytest runs from client/ (or anywhere).
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


class _FakeRedis:
    """Minimal in-memory stand-in so tests can never reach production Redis.

    test_statemanager drives statemanager.update_state, which (since the
    Redis-backed avatar state) also writes a real `avatar_state` key — a
    bare `pytest` run once set avatar_state=talking in production for an
    hour and the desktop pet talked nonstop. The sqlite side is isolated
    via monkeypatched paths; redis is isolated here instead.
    """

    def __init__(self):
        self._data = {}
        self._ttls = {}

    def set(self, name, value, ex=None, nx=False, **_kwargs):
        if nx and name in self._data:
            return None
        self._data[name] = value
        if ex is not None:
            self._ttls[name] = ex
        return True

    def get(self, name):
        return self._data.get(name)

    def mget(self, names):
        return [self._data.get(name) for name in names]

    def getdel(self, name):
        return self._data.pop(name, None)

    def delete(self, *names):
        for name in names:
            self._data.pop(name, None)
            self._ttls.pop(name, None)
        return len(names)

    def ttl(self, name):
        if name not in self._data:
            return -2
        return self._ttls.get(name, -1)

    def expire(self, name, seconds):
        if name not in self._data:
            return False
        self._ttls[name] = seconds
        return True

    def incr(self, name, amount=1):
        value = int(self._data.get(name, 0)) + amount
        self._data[name] = str(value)
        return value

    def ping(self):
        return True

    def exists(self, *names):
        return sum(name in self._data for name in names)

    def llen(self, name):
        return len(self._data.get(name, []))

    def lrange(self, name, start, end):
        values = list(self._data.get(name, []))
        if end == -1:
            return values[start:]
        return values[start : end + 1]

    def lpush(self, name, *values):
        queue = self._data.setdefault(name, [])
        for value in values:
            queue.insert(0, value)
        return len(queue)

    def rpush(self, name, *values):
        queue = self._data.setdefault(name, [])
        queue.extend(values)
        return len(queue)

    def lrem(self, name, count, value):
        queue = self._data.get(name, [])
        removed = queue.count(value) if count == 0 else min(abs(count), queue.count(value))
        if count >= 0:
            self._data[name] = [item for item in queue if item != value]
        else:
            self._data[name] = []
        return removed

    def ltrim(self, name, start, end):
        queue = self._data.get(name, [])
        if end == -1:
            self._data[name] = queue[start:]
        else:
            self._data[name] = queue[start : end + 1]
        return True

    def lpop(self, name):
        queue = self._data.get(name, [])
        return queue.pop(0) if queue else None

    def rpop(self, name):
        queue = self._data.get(name, [])
        return queue.pop() if queue else None


class _FakeAsyncRedis:
    """Async counterpart used by worker modules that bind async_redis_client."""

    def __init__(self):
        self.sync = _FakeRedis()

    async def get(self, *args, **kwargs):
        return self.sync.get(*args, **kwargs)

    async def mget(self, *args, **kwargs):
        return self.sync.mget(*args, **kwargs)

    async def set(self, *args, **kwargs):
        return self.sync.set(*args, **kwargs)

    async def delete(self, *args, **kwargs):
        return self.sync.delete(*args, **kwargs)

    async def exists(self, *args, **kwargs):
        return self.sync.exists(*args, **kwargs)

    async def llen(self, *args, **kwargs):
        return self.sync.llen(*args, **kwargs)

    async def lrange(self, *args, **kwargs):
        return self.sync.lrange(*args, **kwargs)

    async def lpush(self, *args, **kwargs):
        return self.sync.lpush(*args, **kwargs)

    async def rpush(self, *args, **kwargs):
        return self.sync.rpush(*args, **kwargs)

    async def lrem(self, *args, **kwargs):
        return self.sync.lrem(*args, **kwargs)

    async def brpop(self, *_args, **_kwargs):
        return None

    async def blpop(self, *_args, **_kwargs):
        return None

    async def eval(self, *_args, **_kwargs):
        return None

    async def ping(self):
        return True

    async def aclose(self):
        return None


@pytest.fixture(autouse=True)
def _isolate_media_dir(tmp_path, monkeypatch):
    """Keep generated media files out of the checkout during unit tests."""
    monkeypatch.setenv("API_MEDIA_DIR", str(tmp_path / "api-media"))


@pytest.fixture(autouse=True)
def _isolate_server_config(tmp_path, monkeypatch):
    """Give every test a fresh server-config database and drop cached rules."""
    monkeypatch.setenv("SERVER_CONFIG_DB", str(tmp_path / "server_config.db"))
    monkeypatch.setenv("DORF_SWEEP_BACKUP_DIR", str(tmp_path / "sweep-backups"))
    from bot import server_config

    server_config.clear_cache()
    yield
    server_config.clear_cache()


@pytest.fixture(autouse=True)
def _isolate_metrics_db(tmp_path_factory, monkeypatch):
    """Keep background metric hooks out of the checkout and test tmp_path."""
    from bot import metrics

    path = tmp_path_factory.mktemp("metrics") / "metrics.db"
    monkeypatch.setattr(metrics, "METRICS_DB", path)


@pytest.fixture(autouse=True)
def _isolate_redis(monkeypatch):
    """Replace every imported redis client with in-memory fakes and reject live I/O.

    Modules bind `from bot.redis_client import redis_client` at import, so
    every loaded module is patched rather than a hand-maintained list. A
    guard on the redis client classes also fails any attempt to reach a real
    server from a unit test. The disposable-Redis integration suite opts out
    by setting DORF_TEST_REDIS_PORT.
    """
    fake = _FakeRedis()
    fake_async = _FakeAsyncRedis()
    import bot.redis_client as redis_module

    monkeypatch.setattr(redis_module, "redis_client", fake)
    monkeypatch.setattr(redis_module, "blocking_redis_client", fake)
    monkeypatch.setattr(redis_module, "async_redis_client", fake_async)

    replacements = {
        "redis_client": fake,
        "blocking_redis_client": fake,
        "async_redis_client": fake_async,
    }
    for module in list(sys.modules.values()):
        name = getattr(module, "__name__", "")
        if module is None or not (
            name.startswith(("bot", "whisper_worker", "derfbot")) or name == "__main__"
        ):
            continue
        for attribute, replacement in replacements.items():
            if hasattr(module, attribute):
                monkeypatch.setattr(module, attribute, replacement)

    if not os.getenv("DORF_TEST_REDIS_PORT"):
        import redis
        import redis.asyncio

        def refuse(*_args, **_kwargs):
            raise RuntimeError("Unit tests must not connect to a real Redis server")

        monkeypatch.setattr(redis.Redis, "execute_command", refuse)
        monkeypatch.setattr(redis.asyncio.Redis, "execute_command", refuse)
    yield
