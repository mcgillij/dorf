import bot.tools.container_logs as cl


def test_strips_ansi_codes():
    assert cl._strip_ansi("Error: \x1b[31mred text\x1b[0m done") == "Error: red text done"


def test_lines_are_bounded():
    assert cl._logs_args("wiki", 50)[-2] == "50"
    assert cl._logs_args("wiki", 50)[-1] == "wiki"


def test_lines_are_clamped_when_reading(monkeypatch):
    seen = {}

    def run_local(args, *, merge_stderr):
        assert merge_stderr
        seen["tail"] = args[-2]
        return "ok"

    monkeypatch.setattr(cl.remote, "run_local", run_local)
    cl.get_container_logs("wiki", lines=999, host="local")
    assert seen["tail"] == "200"
    cl.get_container_logs("wiki", lines=1, host="local")
    assert seen["tail"] == "10"


def test_falls_back_to_other_hosts(monkeypatch):
    monkeypatch.setattr(cl.remote, "resolve_hosts", lambda: ["local", "remote-a"])

    def run_local(args, *, merge_stderr):
        assert merge_stderr
        raise RuntimeError("Error response from daemon: No such container: wiki")

    def run_remote(host, args, *, merge_stderr):
        assert merge_stderr
        return "Dec 01 10:00:00 wiki started\x1b[0m"

    monkeypatch.setattr(cl.remote, "run_local", run_local)
    monkeypatch.setattr(cl.remote, "run_remote", run_remote)
    report = cl.get_container_logs("wiki", lines=50, host="")
    assert report.startswith("remote-a — wiki (last 50 lines):")
    assert "\x1b[" not in report


def test_not_found_on_any_host(monkeypatch):
    monkeypatch.setattr(cl.remote, "resolve_hosts", lambda: ["local", "remote-a"])

    def fail(args, *, merge_stderr):
        assert merge_stderr
        raise RuntimeError("Error response from daemon: No such container: wiki")

    def fail_remote(host, args, *, merge_stderr):
        assert merge_stderr
        raise RuntimeError("Error response from daemon: No such container: wiki")

    monkeypatch.setattr(cl.remote, "run_local", fail)
    monkeypatch.setattr(cl.remote, "run_remote", fail_remote)
    report = cl.get_container_logs("wiki")
    assert "not found on any host" in report
    assert "remote-a: Error response" in report


def test_unreachable_local_host_reported_without_remote_hosts(monkeypatch):
    monkeypatch.setattr(cl.remote, "resolve_hosts", lambda: ["local"])

    def down(args, *, merge_stderr):
        assert merge_stderr
        raise RuntimeError("docker: connect timed out")

    monkeypatch.setattr(cl.remote, "run_local", down)
    report = cl.get_container_logs("wiki")
    assert report == "could not read logs for 'wiki' (local: docker: connect timed out)"


def test_empty_container_name_rejected():
    assert "required" in cl.get_container_logs("")


def test_output_is_capped(monkeypatch):
    def big(args, *, merge_stderr):
        assert merge_stderr
        return "x" * 50000

    monkeypatch.setattr(cl.remote, "run_local", big)
    report = cl.get_container_logs("chatty", lines=200, host="local")
    # header + at most _MAX_CHARS of body
    assert len(report) <= len("local — chatty (last 200 lines):\n") + cl._MAX_CHARS + 1


def test_log_reads_include_stderr_without_affecting_other_tools(monkeypatch):
    import sys

    command = [sys.executable, "-c", "import sys; print('stderr only', file=sys.stderr)"]
    monkeypatch.setattr(cl, "_logs_args", lambda *_: command)
    report = cl.get_container_logs("wiki", host="local")
    assert report.endswith("stderr only")
    assert cl.remote.run_local(command) == ""


def test_missing_container_and_unreachable_host_are_partial(monkeypatch):
    monkeypatch.setattr(cl.remote, "resolve_hosts", lambda: ["local", "remote-a"])

    def read(host, container, lines):
        if host == "local":
            raise RuntimeError("No such container: wiki")
        raise TimeoutError("SSH timed out")

    monkeypatch.setattr(cl, "_read_logs", read)
    report = cl.get_container_logs("wiki")
    assert "partial search" in report
    assert "not found on any host" not in report
    assert "local: No such container" in report
    assert "remote-a: SSH timed out" in report
