from unittest.mock import Mock

import pytest

from bot.tools import remote


def test_remote_argv_quotes_args_for_the_remote_shell(monkeypatch):
    monkeypatch.setattr(remote, "SSH_HOSTS", ["ryzen"])
    argv = remote.remote_argv("ryzen", ["docker", "ps", "-a", "--format", "{{json .}}"])
    assert argv[:2] == ["ssh", "-o"]
    assert "BatchMode=yes" in argv
    assert "ConnectTimeout=5" in argv
    assert argv[-3:-1] == ["--", "ryzen"]
    # Every arg is single-quoted so templates survive the remote login shell.
    assert argv[-1] == "docker ps -a --format '{{json .}}'"


def test_resolve_hosts_skips_this_machine_under_its_own_name(monkeypatch):
    monkeypatch.setattr(remote, "SSH_HOSTS", ["ryzen", "ymir"])
    # Simulate the bot running on ymir: ymir must not be queried twice.
    monkeypatch.setattr(remote.socket, "gethostname", lambda: "Ymir")
    assert remote.resolve_hosts(None) == ["local", "ryzen"]


def test_unknown_host_is_rejected_before_subprocess(monkeypatch):
    monkeypatch.setattr(remote, "SSH_HOSTS", ["ymir"])
    run = Mock()
    monkeypatch.setattr(remote.subprocess, "run", run)
    assert remote.resolve_hosts(["ymir", "local", "ymir"]) == ["ymir", "local"]
    with pytest.raises(ValueError, match="SSH_HOSTS"):
        remote.resolve_hosts(["unconfigured.example"])
    with pytest.raises(ValueError, match="SSH_HOSTS"):
        remote.run_remote("unconfigured.example", ["df", "-h"])
    run.assert_not_called()


def test_parse_host_param_defaults_on_llm_filler_words():
    assert remote.parse_host_param("") is None
    assert remote.parse_host_param(None) is None
    for filler in ("all", "everything", "ALL", "any", "*"):
        assert remote.parse_host_param(filler) is None, filler
    assert remote.parse_host_param("all, ryzen") == ["ryzen"]
    assert remote.parse_host_param("ryzen") == ["ryzen"]
    assert remote.parse_host_param("ryzen,ymir") == ["ryzen", "ymir"]


def test_run_on_hosts_never_raises_for_a_down_host(monkeypatch):
    def ok(args, timeout=10):
        return "total 0"

    def down(host, args, timeout=10):
        raise RuntimeError("Connection refused")

    monkeypatch.setattr(remote, "run_local", ok)
    monkeypatch.setattr(remote, "run_remote", down)
    results = remote.run_on_hosts(["local", "ryzen"], ["df", "-h"])
    assert results["local"] == "total 0"
    assert results["ryzen"].startswith("unreachable (")


def test_cached_degrades_to_no_cache_when_redis_is_down(monkeypatch):
    class BrokenRedis:
        def get(self, key):
            raise ConnectionError("down")

        def set(self, key, value, ex=None):
            raise ConnectionError("down")

    monkeypatch.setattr(remote, "redis_client", BrokenRedis())
    calls = []
    result = remote.cached("k", 60, lambda: calls.append(1) or "fresh")
    assert result == "fresh"
    assert len(calls) == 1


def test_cached_returns_stored_value_within_ttl(monkeypatch):
    class FakeCache:
        def __init__(self):
            self.data = {}

        def get(self, key):
            return self.data.get(key)

        def set(self, key, value, ex=None):
            self.data[key] = value

    fake = FakeCache()
    monkeypatch.setattr(remote, "redis_client", fake)
    calls = []

    def produce():
        calls.append(1)
        return "fresh"

    assert remote.cached("k", 60, produce) == "fresh"
    assert remote.cached("k", 60, produce) == "fresh"
    assert len(calls) == 1


def test_host_checks_run_in_bounded_parallel_and_preserve_order():
    from threading import Barrier, Lock

    hosts = list(range(8))
    gate = Barrier(4, timeout=2)
    lock = Lock()
    active = peak = 0

    def check(host):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        gate.wait()
        with lock:
            active -= 1
        if host == 2:
            raise TimeoutError
        return host

    rows = remote.map_hosts(hosts, check, lambda host, exc: None)
    assert peak == 4
    assert rows == [0, 1, None, 3, 4, 5, 6, 7]
