import bot.tools.container_logs as cl


def test_strips_ansi_codes():
    assert cl._strip_ansi("Error: \x1b[31mred text\x1b[0m done") == "Error: red text done"


def test_lines_are_bounded():
    assert cl._logs_args("wiki", 50)[-2] == "50"
    assert cl._logs_args("wiki", 50)[-1] == "wiki"


def test_lines_are_clamped_when_reading(monkeypatch):
    seen = {}

    def run_local(args):
        seen["tail"] = args[-2]
        return "ok"

    monkeypatch.setattr(cl.remote, "run_local", run_local)
    cl.get_container_logs("wiki", lines=999, host="local")
    assert seen["tail"] == "200"
    cl.get_container_logs("wiki", lines=1, host="local")
    assert seen["tail"] == "10"


def test_falls_back_to_other_hosts(monkeypatch):
    def run_local(args):
        raise RuntimeError("Error response from daemon: No such container: wiki")

    def run_remote(host, args):
        return "Dec 01 10:00:00 wiki started\x1b[0m"

    monkeypatch.setattr(cl.remote, "run_local", run_local)
    monkeypatch.setattr(cl.remote, "run_remote", run_remote)
    report = cl.get_container_logs("wiki", lines=50, host="")
    assert report.startswith("ryzen — wiki (last 50 lines):")
    assert "\x1b[" not in report


def test_not_found_on_any_host(monkeypatch):
    def fail(args):
        raise RuntimeError("Error response from daemon: No such container: wiki")

    def fail_remote(host, args):
        raise RuntimeError("Error response from daemon: No such container: wiki")

    monkeypatch.setattr(cl.remote, "run_local", fail)
    monkeypatch.setattr(cl.remote, "run_remote", fail_remote)
    report = cl.get_container_logs("wiki")
    assert "not found on any host" in report


def test_unreachable_hosts_reported(monkeypatch):
    def down(args):
        raise RuntimeError("ssh: connect timed out")

    monkeypatch.setattr(cl.remote, "run_local", down)
    monkeypatch.setattr(cl.remote, "run_remote", down)
    report = cl.get_container_logs("wiki")
    assert "could not read logs" in report
    assert "connect timed out" in report


def test_empty_container_name_rejected():
    assert "required" in cl.get_container_logs("")


def test_output_is_capped(monkeypatch):
    def big(args):
        return "x" * 50000

    monkeypatch.setattr(cl.remote, "run_local", big)
    report = cl.get_container_logs("chatty", lines=200, host="local")
    # header + at most _MAX_CHARS of body
    assert len(report) <= len("local — chatty (last 200 lines):\n") + cl._MAX_CHARS + 1
