import bot.tools.docker_status as ds


class _FakeCache:
    """In-memory stand-in for docker_status's redis binding."""

    def __init__(self):
        self._data = {}

    def get(self, key):
        return self._data.get(key)

    def set(self, key, value, ex=None):
        self._data[key] = value
        return True


def _container(name="jellyfin", image="jellyfin/jellyfin:latest", state="running", status="Up 6 days (healthy)", created=None):
    data = {"Names": name, "Image": image, "State": state, "Status": status}
    if created:
        data["CreatedAt"] = created
    return data


def test_render_host_counts_and_columns():
    containers = [
        _container(),
        _container(name="watchtower", image="containrrr/watchtower", state="exited", status="Exited (0) 2 days ago"),
    ]
    lines = ds._render_host("ymir", containers)
    assert lines[0] == "ymir: 1 running, 1 stopped"
    header = lines[1]
    for column in ("NAME", "IMAGE", "STATE", "STATUS"):
        assert column in header
    assert any("jellyfin" in line for line in lines)
    assert any("exited" in line for line in lines)


def test_render_host_collapses_old_stopped_containers():
    containers = [_container()]
    for i in range(12):
        containers.append(
            _container(
                name=f"cruft-{i}",
                image=f"img-{i}",
                state="exited",
                status=f"Exited (0) {i} years ago",
                created=f"20{26 - i}-01-01 00:00:00 UTC",
            )
        )
    lines = ds._render_host("ryzen", containers)
    assert lines[0] == "ryzen: 1 running, 12 stopped"
    assert "(…and 4 older stopped containers not shown)" in lines
    # newest stopped container is shown, oldest is collapsed
    assert any("cruft-0" in line for line in lines)
    assert not any("cruft-11" in line for line in lines)


def test_docker_ps_args_are_read_only():
    assert ds._DOCKER_PS_ARGS == ["docker", "ps", "-a", "--format", "{{json .}}"]


def test_unreachable_host_becomes_a_line_not_an_error(monkeypatch):
    def boom(host):
        raise RuntimeError("Connection refused")

    monkeypatch.setattr(ds, "_query_host", boom)
    report = ds._query_hosts(["ryzen"])
    assert "ryzen: unreachable" in report


def test_cache_reuses_report_within_ttl(monkeypatch):
    monkeypatch.setattr(ds, "redis_client", _FakeCache())
    calls = []

    def fake_query(hosts):
        calls.append(list(hosts))
        return "ymir: 1 running, 0 stopped"

    monkeypatch.setattr(ds, "_query_hosts", fake_query)
    first = ds.collect_docker_status(["ymir"])
    second = ds.collect_docker_status(["ymir"])
    assert first == second == "ymir: 1 running, 0 stopped"
    assert len(calls) == 1


def test_cache_is_per_host_set(monkeypatch):
    monkeypatch.setattr(ds, "redis_client", _FakeCache())
    monkeypatch.setattr(ds, "_query_hosts", lambda hosts: f"report for {hosts}")
    all_hosts = ds.collect_docker_status(["ymir"])
    one_host = ds.collect_docker_status(["ryzen"])
    assert "ymir" in all_hosts and "ryzen" not in all_hosts
    assert "ryzen" in one_host and "ymir" not in one_host


def test_cache_failure_does_not_break_the_tool(monkeypatch):
    class BrokenRedis:
        def get(self, key):
            raise ConnectionError("redis down")

        def set(self, key, value, ex=None):
            raise ConnectionError("redis down")

    monkeypatch.setattr(ds, "redis_client", BrokenRedis())
    monkeypatch.setattr(ds, "_query_hosts", lambda hosts: "ymir: 1 running, 0 stopped")
    assert ds.collect_docker_status(["ymir"]) == "ymir: 1 running, 0 stopped"


def test_malformed_docker_data_is_confined_to_one_host(monkeypatch):
    hosts = ["one", "bad", "two"]
    monkeypatch.setattr(ds, "_query_host", lambda host: [None] if host == "bad" else [_container()])
    sections = ds._query_hosts(hosts).split("\n\n")
    assert sections[0].startswith("one: 1 running")
    assert sections[1].startswith("bad: unreachable")
    assert sections[2].startswith("two: 1 running")
