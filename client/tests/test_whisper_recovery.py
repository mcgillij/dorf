import asyncio
import json
import os
import sqlite3
from collections import defaultdict
from contextlib import closing
from types import SimpleNamespace
from threading import Event
from unittest.mock import AsyncMock, Mock

import pytest

from bot.db import SQLiteDB
from bot.voice_jobs import VoiceRoom


class DispatchRedis:
    def __init__(self, module):
        self.module = module
        self.values = {}
        self.queues = defaultdict(list)
        self.dispatch_failure = None
        self.now_us = 10_000

    def get(self, key):
        return self.values.get(key)

    def mget(self, keys):
        return [self.get(key) for key in keys]

    def llen(self, key):
        return len(self.queues[key])

    def lrange(self, key, start, end):
        return self.queues[key][start:end + 1 if end != -1 else None]

    def eval(self, script, key_count, *parts):
        keys = parts[:key_count]
        args = parts[key_count:]
        module = self.module
        token = args[-2] if script in (module._DISPATCH_LUA, module._MOVE_JOB_LUA) else args[-1]
        if self.get(keys[-1]) != token:
            return None if script == module._PREPARE_DISPATCH_LUA else -1
        if script == module._LOCK_RELEASE_LUA:
            self.values.pop(keys[0])
            return 1
        if script == module._PREPARE_DISPATCH_LUA:
            return self.values.setdefault(keys[0], args[0])

        inflight = self.queues[keys[0]]
        if script == module._REAP_JOB_LUA:
            if not inflight:
                return None
            raw = inflight.pop()
            self.queues[keys[1]].insert(0, raw)
            return raw
        raw = args[0]
        if script == module._DISPATCH_LUA:
            if self.dispatch_failure == "before":
                raise ConnectionError("Before dispatch")
            _, destination, done, pending, session, timestamp, _ = keys
            already_dispatched = done in self.values
            if raw not in inflight:
                return 2 if already_dispatched else 0
            if not already_dispatched:
                self.queues[destination].append(args[1])
                self.values[done] = "1"
                captured = args[6]
                if captured > self.values.get(timestamp, 0) and captured + args[3] * 1_000_000 > self.now_us:
                    self.values[session] = args[2]
                    self.values[timestamp] = captured
            inflight.remove(raw)
            self.values.pop(pending, None)
            if self.dispatch_failure == "after":
                raise ConnectionError("Reply lost after dispatch")
            return 2 if already_dispatched else 1

        if script == module._MOVE_JOB_LUA:
            if raw not in inflight:
                return 0
            self.queues[keys[1]].insert(0, args[1])
            if args[3]:
                del self.queues[keys[1]][args[3]:]
            inflight.remove(raw)
            return 1
        if script == module._ACK_JOB_LUA:
            if raw not in inflight:
                return 0
            inflight.remove(raw)
            return 1
        raise AssertionError("Unexpected script")


def transcripts(path):
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute("SELECT user_id, message, trace_id FROM voice_responses").fetchall()


def test_transcript_migration_preserves_existing_rows_and_deduplicates_trace(tmp_path):
    db_path = tmp_path / "legacy.db"
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("""
            CREATE TABLE voice_responses (
                id INTEGER PRIMARY KEY, user_id TEXT, message TEXT, datetime TEXT
            )
        """)
        conn.execute("INSERT INTO voice_responses VALUES (1, '7', 'legacy', '2026-01-01')")

    db = SQLiteDB(db_path)
    db.create_table()
    db.create_table()
    db.insert_entry("7", "first", trace_id="trace")
    db.insert_entry("7", "different retry", trace_id="trace")
    db.insert_entry("7", "another legacy entry")

    assert transcripts(db_path) == [
        ("7", "legacy", None),
        ("7", "first", "trace"),
        ("7", "another legacy entry", None),
    ]


@pytest.fixture
def recovery(monkeypatch, tmp_path):
    # Import initializes the worker's database. Keep its default path isolated.
    monkeypatch.chdir(tmp_path)
    import whisper_worker as worker

    db_path = tmp_path / "test.db"
    db = SQLiteDB(db_path)
    db.create_table()
    audio_path = tmp_path / "chunk.wav"
    audio_path.write_bytes(b"stub audio")
    redis = DispatchRedis(worker)
    monkeypatch.setattr(worker, "redis_client", redis)
    monkeypatch.setattr(worker, "blocking_redis_client", redis)
    monkeypatch.setattr(worker, "db", db)
    monkeypatch.setattr(worker, "VOICE_ROOM", VoiceRoom(1, 10))
    monkeypatch.setattr(worker, "_wav_info", lambda _: {})
    path_info = {
        "user_id": 7,
        "audio_path": str(audio_path),
        "guild_id": 1,
        "channel_id": 10,
        "trace_id": "trace",
        "captured_at_us": 1_000,
    }

    def start_worker():
        current = worker.WhisperWorker()
        redis.values[worker._WORKER_LOCK_KEY] = current._lock_token
        return current

    def inflight(raw):
        redis.queues[worker.WHISPER_INFLIGHT_QUEUE].append(raw)

    return SimpleNamespace(
        module=worker,
        redis=redis,
        db_path=db_path,
        audio_path=audio_path,
        path_info=path_info,
        start_worker=start_worker,
        inflight=inflight,
        whisper=SimpleNamespace(get_text=AsyncMock(return_value="Derf, tell me a story")),
    )


def test_restart_after_sqlite_commit_reuses_transcript_and_route(recovery):
    module, redis = recovery.module, recovery.redis
    raw = json.dumps(recovery.path_info)
    recovery.inflight(raw)
    session_key = "voice_session:1:10:7"
    redis.values[session_key] = "nic"
    recovery.whisper.get_text.return_value = "What happens next?"

    async def scenario():
        first = recovery.start_worker()
        redis.dispatch_failure = "before"
        with pytest.raises(ConnectionError):
            await first._process_job(recovery.whisper, raw, recovery.path_info)
        assert transcripts(recovery.db_path) == [("7", "What happens next?", "trace")]
        assert redis.queues[module.WHISPER_INFLIGHT_QUEUE] == [raw]
        assert recovery.audio_path.exists()

        # The follow-up's original routing window has now expired.
        redis.values.pop(session_key)
        redis.dispatch_failure = None
        second = recovery.start_worker()
        assert await second._requeue_stranded_inflight() == 1
        assert redis.queues[module.WHISPER_QUEUE].pop() == raw
        recovery.inflight(raw)
        await second._process_job(recovery.whisper, raw, recovery.path_info)

    asyncio.run(scenario())
    recovery.whisper.get_text.assert_awaited_once()
    assert redis.queues[module.WHISPER_INFLIGHT_QUEUE] == []
    assert redis.queues[module.VOICE_RESPONSE_QUEUE] == []
    assert len(redis.queues[module.VOICE_NIC_RESPONSE_QUEUE]) == 1
    payload = json.loads(redis.queues[module.VOICE_NIC_RESPONSE_QUEUE][0])
    assert payload["trace_id"] == "trace"
    assert payload["started_at_us"] == 1_000
    assert transcripts(recovery.db_path) == [("7", "What happens next?", "trace")]
    assert not recovery.audio_path.exists()


@pytest.mark.parametrize("text", ["Hey Dwarf, can you hear me? Hey Nick, can you hear me?", "Hey Nick, you bot", "Nick, can you ask Derf a question?"])
def test_direct_address_routes_to_nick(recovery, text):
    module = recovery.module
    raw = json.dumps(recovery.path_info)
    recovery.inflight(raw)
    recovery.whisper.get_text.return_value = text

    asyncio.run(recovery.start_worker()._process_job(recovery.whisper, raw, recovery.path_info))

    assert not recovery.redis.queues[module.VOICE_RESPONSE_QUEUE]
    assert len(recovery.redis.queues[module.VOICE_NIC_RESPONSE_QUEUE]) == 1


def test_reordered_turns_cannot_reverse_or_inherit_a_later_session(recovery):
    module, redis = recovery.module, recovery.redis
    worker = recovery.start_worker()
    worker._session_ttl_s = 60
    session_key = "voice_session:1:10:7"

    async def deliver(trace_id, capture, text):
        recovery.audio_path.write_bytes(b"audio")
        data = {**recovery.path_info, "trace_id": trace_id, "captured_at_us": capture}
        raw = json.dumps(data)
        recovery.inflight(raw)
        recovery.whisper.get_text.return_value = text
        await worker._process_job(recovery.whisper, raw, data)

    async def scenario():
        await deliver("new", 2000, "Nick, say hello")
        await deliver("retry", 1000, "Derf, say hello")
        await deliver("old", 1500, "What next?")
        await deliver("follow", 3000, "What next?")
        assert redis.values[session_key] == "nic"
        assert redis.values[f"{session_key}:captured_at_us"] == 3000
        assert [json.loads(raw)["trace_id"] for raw in redis.queues[module.VOICE_NIC_RESPONSE_QUEUE]] == ["new", "follow"]
        assert [json.loads(raw)["trace_id"] for raw in redis.queues[module.VOICE_RESPONSE_QUEUE]] == ["retry"]
        redis.values.pop(session_key)
        redis.values.pop(f"{session_key}:captured_at_us")
        redis.now_us = 61_000_000
        await deliver("expired", 4000, "Derf, say hello")
        assert session_key not in redis.values

    asyncio.run(scenario())


def test_lost_dispatch_reply_cannot_resurrect_or_duplicate_job(recovery):
    module, redis = recovery.module, recovery.redis
    raw = json.dumps(recovery.path_info)
    recovery.inflight(raw)

    async def scenario():
        first = recovery.start_worker()
        redis.dispatch_failure = "after"
        with pytest.raises(ConnectionError):
            await first._process_job(recovery.whisper, raw, recovery.path_info)
        await first._retry_job(raw, recovery.path_info, "processing_failed")
        assert redis.queues[module.WHISPER_QUEUE] == []
        assert redis.queues[module.WHISPER_DEAD_QUEUE] == []

        recovery.inflight(raw)
        second = recovery.start_worker()
        await second._process_job(recovery.whisper, raw, recovery.path_info)

    asyncio.run(scenario())
    assert len(redis.queues[module.VOICE_RESPONSE_QUEUE]) == 1
    assert redis.queues[module.WHISPER_INFLIGHT_QUEUE] == []
    assert transcripts(recovery.db_path) == [("7", "Derf, tell me a story", "trace")]
    recovery.whisper.get_text.assert_awaited_once()


def test_pending_stop_uses_original_cutoff_after_restart(recovery):
    module, redis = recovery.module, recovery.redis
    legacy = {
        key: val
        for key, val in recovery.path_info.items()
        if key not in ("captured_at_us", "trace_id")
    }
    stopped_at_us = recovery.audio_path.stat().st_mtime_ns // 1_000
    raw = json.dumps(legacy)
    recovery.inflight(raw)
    recovery.whisper.get_text.return_value = "Nic stop"

    async def scenario():
        first = recovery.start_worker()
        redis.dispatch_failure = "before"
        with pytest.raises(ConnectionError):
            await first._process_job(recovery.whisper, raw, legacy)
        recovery.audio_path.unlink()
        redis.dispatch_failure = None
        second = recovery.start_worker()
        await second._process_job(recovery.whisper, raw, legacy)

    asyncio.run(scenario())
    assert len(redis.queues[module.VOICE_CONTROL_NIC_QUEUE]) == 1
    payload = json.loads(redis.queues[module.VOICE_CONTROL_NIC_QUEUE][0])
    assert payload["stopped_at_us"] == stopped_at_us
    assert payload["target"] == "nic"
    assert payload["trace_id"]
    assert transcripts(recovery.db_path) == []
    recovery.whisper.get_text.assert_awaited_once()


@pytest.mark.parametrize(
    "text,is_stop",
    [
        ("Hey Nick, please stop speaking!", True),
        ("Stop, Nick, please.", True),
        ("Could you shut-up, Nick?", True),
        ("Nick, where's my stop?", False),
        ("Nick, don't stop.", False),
        ("Nick, stop Derf.", False),
    ],
)
def test_stop_dispatch_requires_a_whole_utterance(recovery, text, is_stop):
    module = recovery.module
    raw = json.dumps(recovery.path_info)
    recovery.inflight(raw)
    recovery.whisper.get_text.return_value = text

    asyncio.run(recovery.start_worker()._process_job(recovery.whisper, raw, recovery.path_info))

    assert bool(recovery.redis.queues[module.VOICE_CONTROL_NIC_QUEUE]) is is_stop
    assert bool(recovery.redis.queues[module.VOICE_NIC_RESPONSE_QUEUE]) is not is_stop


@pytest.mark.parametrize("text", ["   ", "An utterance without a wake word"])
def test_silent_and_unrouted_audio_are_acknowledged_and_removed(recovery, text):
    redis = recovery.redis
    raw = json.dumps(recovery.path_info)
    recovery.inflight(raw)
    recovery.whisper.get_text.return_value = text

    asyncio.run(recovery.start_worker()._process_job(recovery.whisper, raw, recovery.path_info))

    assert not any(redis.queues.values())
    assert not recovery.audio_path.exists()
    assert transcripts(recovery.db_path) == []


@pytest.mark.parametrize(
    "text,expected_queue",
    [
        ("you", None),
        ("Nick, tell me a story", None),
        ("Please stop.", "VOICE_CONTROL_NIC_QUEUE"),
        ("Derf, stop speaking.", "VOICE_CONTROL_DERF_QUEUE"),
    ],
)
def test_audio_during_playback_only_routes_stop_commands(recovery, text, expected_queue):
    module, redis = recovery.module, recovery.redis
    recovery.path_info["playing_persona"] = "nic"
    redis.values["voice_session:1:10:7"] = "derf"
    raw = json.dumps(recovery.path_info)
    recovery.inflight(raw)
    recovery.whisper.get_text.return_value = text

    asyncio.run(recovery.start_worker()._process_job(recovery.whisper, raw, recovery.path_info))

    assert not redis.queues[module.VOICE_NIC_RESPONSE_QUEUE]
    assert not redis.queues[module.VOICE_RESPONSE_QUEUE]
    assert not redis.queues[module.WHISPER_INFLIGHT_QUEUE]
    assert not recovery.audio_path.exists()
    if expected_queue is None:
        assert not any(redis.queues.values())
    else:
        (payload,) = redis.queues[getattr(module, expected_queue)]
        assert json.loads(payload)["stopped_at_us"] == recovery.path_info["captured_at_us"]


def test_lost_worker_lease_leaves_job_for_current_worker(recovery):
    module, redis = recovery.module, recovery.redis
    raw = json.dumps(recovery.path_info)
    recovery.inflight(raw)
    first = recovery.start_worker()
    second = recovery.start_worker()

    async def scenario():
        with pytest.raises(module.WorkerLeaseLost):
            await first._requeue_stranded_inflight()
        with pytest.raises(module.WorkerLeaseLost):
            await first._process_job(recovery.whisper, raw, recovery.path_info)
        assert redis.queues[module.WHISPER_INFLIGHT_QUEUE] == [raw]
        assert transcripts(recovery.db_path) == []
        await second._process_job(recovery.whisper, raw, recovery.path_info)

    asyncio.run(scenario())
    assert len(redis.queues[module.VOICE_RESPONSE_QUEUE]) == 1
    assert redis.queues[module.WHISPER_INFLIGHT_QUEUE] == []


def test_retry_limit_moves_the_job_to_dead_letter_once(recovery):
    module, redis = recovery.module, recovery.redis
    raw = json.dumps(recovery.path_info)
    recovery.inflight(raw)
    worker = recovery.start_worker()
    worker._max_attempts = 2
    worker._retry_backoff_s = 0
    recovery.whisper.get_text.side_effect = module.WhisperRequestError("http_503")

    async def scenario():
        await worker._process_job(recovery.whisper, raw, recovery.path_info)
        retry = redis.queues[module.WHISPER_QUEUE].pop()
        assert json.loads(retry)["attempt"] == 2
        recovery.inflight(retry)
        await worker._process_job(recovery.whisper, retry, json.loads(retry))
        await worker._process_job(recovery.whisper, retry, json.loads(retry))

    asyncio.run(scenario())
    assert redis.queues[module.WHISPER_INFLIGHT_QUEUE] == []
    assert redis.queues[module.WHISPER_QUEUE] == []
    assert len(redis.queues[module.WHISPER_DEAD_QUEUE]) == 1
    assert json.loads(redis.queues[module.WHISPER_DEAD_QUEUE][0])["dead_reason"] == "http_503"
    assert recovery.audio_path.exists()


def test_release_removes_only_the_current_workers_lease(recovery):
    lease = recovery.module._WORKER_LOCK_KEY
    first = recovery.start_worker()
    second = recovery.start_worker()

    async def scenario():
        await first._release_singleton_lock()
        assert recovery.redis.get(lease) == second._lock_token
        await second._release_singleton_lock()

    asyncio.run(scenario())
    assert recovery.redis.get(lease) is None


def test_cancellation_waits_for_pending_redis_pop(recovery):
    started = Event()
    finish = Event()

    def pop():
        started.set()
        finish.wait(timeout=2)

    async def scenario():
        command = asyncio.create_task(recovery.module._finish_redis_call_on_cancel(pop))
        try:
            assert await asyncio.to_thread(started.wait, 1)
            command.cancel()
            await asyncio.sleep(0)
            assert not command.done()
        finally:
            finish.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(command, timeout=1)

    asyncio.run(scenario())


def test_busy_queue_still_reaps_stranded_claims_and_sweeps(recovery, monkeypatch):
    module, redis = recovery.module, recovery.redis
    worker = recovery.start_worker()
    worker._lease_s = 120
    redis.ping = Mock(return_value=True)
    worker._acquire_singleton_lock = AsyncMock()
    worker._refresh_singleton_lock = AsyncMock(return_value=True)
    worker._sweep_history = AsyncMock()
    clock = [0]
    monkeypatch.setattr(module, "monotonic", lambda: clock[0])
    pending = redis.queues[module.WHISPER_QUEUE]
    pending.extend(['{"n": 2}', '{"n": 1}'])
    delivered = []

    def pop(src, dst, timeout):
        if len(delivered) == 3:
            raise asyncio.CancelledError
        raw = redis.queues[src].pop()
        redis.queues[dst].insert(0, raw)
        return raw

    async def process(client, raw, data):
        if not clock[0]:
            # Simulate an interrupted handoff leaving its claim behind.
            clock[0] = 121
            pending.insert(0, '{"n": 3}')
            return
        assert await worker._ack_job(raw)
        delivered.append(data["n"])

    redis.brpoplpush = pop
    worker._process_job = process
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(asyncio.wait_for(worker.process_audio(), timeout=3))
    assert delivered == [2, 3, 1]
    assert not redis.queues[module.WHISPER_INFLIGHT_QUEUE]
    worker._sweep_history.assert_awaited_once()


def test_sweep_preserves_queued_and_inflight_audio_and_checks_lease(recovery, tmp_path):
    module, redis = recovery.module, recovery.redis
    worker = recovery.start_worker()
    worker._audio_root = str(tmp_path)
    for name, queue in [
        ("queued", module.WHISPER_QUEUE), ("active", module.WHISPER_INFLIGHT_QUEUE), ("old", None)
    ]:
        path = tmp_path / f"chunk-{name}.wav"
        path.write_bytes(b"audio")
        os.utime(path, (0, 0))
        if queue:
            redis.queues[queue].append(json.dumps({"audio_path": path.name}))
    redis.queues[module.WHISPER_QUEUE].extend(["bad-json"] * 501)
    other = recovery.start_worker()
    with pytest.raises(module.WorkerLeaseLost):
        worker._sweep_old_audio_sync()
    other._audio_root = str(tmp_path)
    assert other._sweep_old_audio_sync() == (1, 5, 0)
    assert (tmp_path / "chunk-queued.wav").exists()
    assert (tmp_path / "chunk-active.wav").exists()
    assert not (tmp_path / "chunk-old.wav").exists()
