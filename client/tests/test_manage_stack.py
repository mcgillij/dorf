import logging
import subprocess
import sys
from unittest.mock import Mock

import pytest

from scripts import manage_stack


def test_stop_uses_recorded_process_and_ignores_other_checkout(monkeypatch, tmp_path):
    started = []
    popen = subprocess.Popen

    def capture_child(*args, **kwargs):
        process = popen(*args, **kwargs)
        started.append(process)
        return process

    monkeypatch.setattr(manage_stack.subprocess, "Popen", capture_child)
    stack = manage_stack.Stack(tmp_path / "ours/client")
    other = tmp_path / "other/client"
    for directory in (stack.client_dir, other):
        directory.mkdir(parents=True)
        (directory / "derfbot.py").write_text("import signal\nsignal.pause()\n")
    stack.runtime.mkdir()
    command = (sys.executable, "derfbot.py")

    try:
        foreign = capture_child(command, cwd=other, start_new_session=True)
        stack.launch("bot", command, stack.client_dir, "test.log")
        monkeypatch.setattr(manage_stack, "LAUNCH_LOG_MAX_BYTES", 0)
        stack.launch("bot", command, stack.client_dir, "test.log")
        assert len(started) == 3
        assert not (stack.runtime / "bot.previous.log").exists()
        assert manage_stack.checkout_app_pids(stack.client_dir)["bot"] == {
            stack.processes["bot"]["pid"]
        }

        stack.stop(apps_only=True)

        assert started[2].wait(timeout=2) != 0
        assert started[1].wait(timeout=2) == 0
        assert foreign.poll() is None
        assert not stack.processes
    finally:
        for child in started:
            if child.poll() is None:
                child.terminate()
            child.wait(timeout=2)


@pytest.mark.parametrize(
    "name,log",
    [("bot", "bot.nohup.log"), ("worker", "whisper_worker.nohup.log"), ("redis-logs", "logs/redis.log")],
)
def test_launch_rotates_only_oversized_output_and_keeps_one_backup(monkeypatch, tmp_path, name, log):
    stack = manage_stack.Stack(tmp_path)
    stack.runtime.mkdir()
    current = tmp_path / log
    previous = stack.runtime / f"{name}.previous.log"
    monkeypatch.setattr(manage_stack, "LAUNCH_LOG_MAX_BYTES", 6)
    monkeypatch.setattr(manage_stack, "process_start_ticks", lambda pid: 12)
    monkeypatch.setattr(manage_stack, "open_owned_process", lambda record: None)
    children = []
    spawn = subprocess.Popen

    def launch(args, **kwargs):
        if "env" in kwargs:
            assert kwargs["stderr"] == subprocess.STDOUT
            if name == "bot":
                assert kwargs["env"]["DORF_BACKGROUND_BOT"] == "1"
            else:
                assert kwargs["env"] is None
        child = spawn(args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(manage_stack.subprocess, "Popen", launch)

    def write(data):
        stack.launch(name, (sys.executable, "-c", f"import os; os.write(2, {data!r})"), tmp_path, log)
        assert children.pop().wait(timeout=5) == 0
        assert children.pop().wait(timeout=5) == 0

    write(b"abc")
    write(b"def")
    assert current.read_bytes() == b"abcdef"
    assert not previous.exists()
    write(b"second")
    assert previous.read_bytes() == b"abcdef"
    assert current.read_bytes() == b"second"
    # One large write, without restarting or relying on line boundaries.
    write(b"third!fourthlast")
    assert previous.read_bytes() == b"fourth"
    assert current.read_bytes() == b"last"
    assert current.stat().st_mode & 0o077 == 0
    assert list(stack.runtime.glob("*.log")) == [previous]


@pytest.mark.parametrize("background", [False, True])
def test_only_foreground_bot_duplicates_file_logs_to_console(monkeypatch, tmp_path, background):
    from bot import log_config

    if background:
        monkeypatch.setenv("DORF_BACKGROUND_BOT", "1")
    else:
        monkeypatch.delenv("DORF_BACKGROUND_BOT", raising=False)
    monkeypatch.setattr(log_config, "_BASE_DIR", tmp_path)
    configure = Mock()
    monkeypatch.setattr(logging, "basicConfig", configure)
    log_config.setup_logging()
    handlers = configure.call_args.kwargs["handlers"]
    try:
        assert isinstance(handlers[0], log_config.RotatingFileHandler)
        assert handlers[0].baseFilename == str(tmp_path / "bot.log")
        assert len(handlers) == (1 if background else 2)
        if not background:
            assert isinstance(handlers[1], logging.StreamHandler)
    finally:
        for handler in handlers:
            handler.close()


def test_stale_process_record_does_not_signal_a_reused_pid(tmp_path):
    stack = manage_stack.Stack(tmp_path)
    stack.runtime.mkdir()
    with subprocess.Popen((sys.executable, "-c", "import signal; signal.pause()")) as child:
        try:
            ticks = manage_stack.process_start_ticks(child.pid)
            stack.processes = {"bot": {"pid": child.pid, "start_ticks": ticks + 1}}
            stack.save()

            stack.load()
            stack.stop_processes(apps_only=True)

            assert not stack.processes
            assert child.poll() is None
        finally:
            child.terminate()
            child.wait(timeout=2)


def test_other_pid_namespace_cannot_prune_hosts_running_records(tmp_path):
    stack = manage_stack.Stack(tmp_path)
    stack.runtime.mkdir()
    stack.processes = {"bot": {"pid": 17, "start_ticks": 100}}
    stack.save()
    original = stack.state_path.read_text()
    stack.pid_namespace = "pid:[other]"

    with pytest.raises(manage_stack.StackError, match="host process namespace"):
        stack.load()

    assert stack.state_path.read_text() == original


def test_launcher_refuses_unmanaged_apps_in_this_checkout(monkeypatch, tmp_path):
    stack = manage_stack.Stack(tmp_path)
    start_dependencies = Mock()
    monkeypatch.setattr(stack, "start_dependencies", start_dependencies)
    monkeypatch.setattr(manage_stack, "checkout_app_pids", lambda _: {"bot": {123}})

    with pytest.raises(manage_stack.StackError, match="outside this launcher"):
        stack.start(apps_only=False)

    start_dependencies.assert_not_called()


def test_start_rejects_compose_project_owned_by_another_checkout(monkeypatch, tmp_path):
    stack = manage_stack.Stack(tmp_path)
    docker = Mock(return_value="foreign-id\n")
    monkeypatch.setattr(stack, "command", docker)
    monkeypatch.setattr(
        stack,
        "inspect",
        lambda _: [{"labels": {manage_stack.WORKING_DIR_LABEL: "/another/checkout"}}],
    )

    with pytest.raises(manage_stack.StackError, match="another checkout"):
        stack.start_dependencies()

    docker.assert_called_once_with("docker", "compose", "ps", "--all", "--quiet", capture=True)


def test_full_stop_targets_only_local_dependency_ids(monkeypatch, tmp_path):
    stack = manage_stack.Stack(tmp_path)
    docker = Mock(return_value="our-redis\nforeign-whisper\n")
    stop_processes = Mock()
    monkeypatch.setattr(stack, "command", docker)
    monkeypatch.setattr(stack, "stop_processes", stop_processes)
    monkeypatch.setattr(manage_stack, "checkout_app_pids", lambda _: {})
    monkeypatch.setattr(
        stack,
        "inspect",
        lambda _: [
            {
                "id": "our-redis",
                "running": True,
                "labels": {
                    manage_stack.WORKING_DIR_LABEL: str(tmp_path),
                    manage_stack.SERVICE_LABEL: "redis",
                },
            },
            {
                "id": "foreign-whisper",
                "running": True,
                "labels": {
                    manage_stack.WORKING_DIR_LABEL: "/other/checkout",
                    manage_stack.SERVICE_LABEL: "whisper",
                },
            },
        ],
    )

    stack.stop(apps_only=False)

    stop_processes.assert_called_once_with(apps_only=False)
    assert docker.call_args.args == ("docker", "stop", "our-redis")


def test_component_selection_and_apps_only_rules():
    assert manage_stack.select_components("all", False) == (
        {"api", "worker", "bot"},
        {"redis", "whisper"},
    )
    assert manage_stack.select_components("all", True) == (
        {"api", "worker", "bot"},
        set(),
    )
    assert manage_stack.select_components("apps", False) == (
        {"api", "worker", "bot"},
        set(),
    )
    assert manage_stack.select_components("derf", False) == ({"bot"}, set())
    assert manage_stack.select_components("redis", False) == (set(), {"redis"})
    assert manage_stack.select_components("containers", False) == (
        set(),
        {"redis", "whisper"},
    )
    assert manage_stack.select_components("model", False) == (set(), set())
    with pytest.raises(manage_stack.StackError, match="--apps-only"):
        manage_stack.select_components("redis", True)
    with pytest.raises(manage_stack.StackError, match="--apps-only"):
        manage_stack.select_components("containers", True)
    with pytest.raises(manage_stack.StackError, match="--apps-only"):
        manage_stack.select_components("model", True)
    with pytest.raises(ValueError, match="unknown component"):
        manage_stack.select_components("bogus", False)


def test_full_start_ensures_lmstudio_and_apps_only_skips_it(monkeypatch, tmp_path):
    stack = manage_stack.Stack(tmp_path)
    calls = []
    monkeypatch.setattr(stack, "ensure_apps_are_managed", lambda: calls.append("apps-check"))
    monkeypatch.setattr(stack, "ensure_lmstudio", lambda: calls.append("model"))
    monkeypatch.setattr(
        stack,
        "start_dependencies",
        lambda services: calls.append(("deps", tuple(services))),
    )
    monkeypatch.setattr(stack, "owned_dependencies", lambda: {})
    monkeypatch.setattr(
        stack,
        "launch",
        lambda name, args, cwd, log: calls.append(name),
    )

    stack.start(apps_only=False)
    assert calls[:2] == ["apps-check", "model"]
    assert calls[2][0] == "deps"
    assert set(calls[2][1]) == {"redis", "whisper"}
    assert calls[3:] == ["api", "worker", "bot"]

    calls.clear()
    stack.start(apps_only=True)
    assert "model" not in calls
    assert calls[0] == "apps-check"


def test_ensure_lmstudio_starts_headless_server_and_loads_model(monkeypatch, tmp_path):
    stack = manage_stack.Stack(tmp_path)
    monkeypatch.setenv("LMSTUDIO_MODEL", "test/model")
    monkeypatch.setenv("LMSTUDIO_PORT", "1234")
    monkeypatch.setenv("LMSTUDIO_CONTEXT_LENGTH", "4096")
    monkeypatch.setenv("LMSTUDIO_TTL_S", "120")
    state = {"server": False, "loaded": False}
    commands = []
    monkeypatch.setattr(stack, "lmstudio_cli", lambda: "/opt/lms")
    monkeypatch.setattr(stack, "lmstudio_server_ready", lambda port: state["server"])
    monkeypatch.setattr(
        stack,
        "lmstudio_model_loaded",
        lambda port, model: state["loaded"],
    )

    def run(cli, args, timeout):
        commands.append((cli, tuple(args), timeout))
        if args[:2] == ("server", "start"):
            state["server"] = True
        elif args[0] == "load":
            state["loaded"] = True
        return ""

    monkeypatch.setattr(stack, "run_lmstudio", run)
    stack.ensure_lmstudio()

    assert [entry[1][0] for entry in commands] == ["server", "load"]
    assert commands[0][1] == (
        "server",
        "start",
        "--port",
        "1234",
        "--bind",
        "127.0.0.1",
    )
    assert commands[1][1] == (
        "load",
        "test/model",
        "-y",
        "-c",
        "4096",
        "--ttl",
        "120",
    )


def test_ensure_lmstudio_skips_running_server_loaded_model_and_zero_ttl(
    monkeypatch, tmp_path
):
    stack = manage_stack.Stack(tmp_path)
    monkeypatch.setenv("LMSTUDIO_MODEL", "test/model")
    monkeypatch.setenv("LMSTUDIO_TTL_S", "0")
    state = {"server": True, "loaded": False}
    commands = []
    monkeypatch.setattr(stack, "lmstudio_cli", lambda: "/opt/lms")
    monkeypatch.setattr(stack, "lmstudio_server_ready", lambda port: state["server"])
    monkeypatch.setattr(
        stack,
        "lmstudio_model_loaded",
        lambda port, model: state["loaded"],
    )

    def run(cli, args, timeout):
        commands.append(tuple(args))
        state["loaded"] = True
        return ""

    monkeypatch.setattr(stack, "run_lmstudio", run)
    stack.ensure_lmstudio()
    assert commands == [("load", "test/model", "-y", "-c", "8192")]
    assert "--ttl" not in commands[0]

    commands.clear()
    stack.ensure_lmstudio()
    assert state["loaded"] is True
    assert commands == []


def test_lmstudio_command_failure_reports_clean_output(monkeypatch, tmp_path):
    stack = manage_stack.Stack(tmp_path)

    def fail(*args, **kwargs):
        return subprocess.CompletedProcess(
            args,
            2,
            stdout="\x1b[31mboom\x1b[0m\r\nmodel failed to load\n",
        )

    monkeypatch.setattr(manage_stack.subprocess, "run", fail)
    with pytest.raises(manage_stack.StackError, match="model failed to load"):
        stack.run_lmstudio("/opt/lms", ("load", "test/model"), 5)


def test_model_status_reports_server_and_loaded_model(monkeypatch, tmp_path):
    stack = manage_stack.Stack(tmp_path)
    monkeypatch.setenv("LMSTUDIO_MODEL", "test/model")
    monkeypatch.setattr(manage_stack, "CLIENT_DIR", tmp_path)
    monkeypatch.setattr(stack, "lmstudio_server_ready", lambda port: False)
    monkeypatch.setattr(stack, "lmstudio_model_loaded", lambda port, model: False)
    monkeypatch.setattr(
        manage_stack,
        "Stack",
        lambda client_dir: stack,
    )
    assert manage_stack._run_status("model") == 1

    monkeypatch.setattr(stack, "lmstudio_server_ready", lambda port: True)
    assert manage_stack._run_status("model") == 1
    monkeypatch.setattr(stack, "lmstudio_model_loaded", lambda port, model: True)
    assert manage_stack._run_status("model") == 0


def test_start_component_only_launches_selected_app(monkeypatch, tmp_path):
    stack = manage_stack.Stack(tmp_path)
    launched = []
    monkeypatch.setattr(stack, "ensure_apps_are_managed", lambda: None)
    monkeypatch.setattr(stack, "start_dependencies", Mock())
    monkeypatch.setattr(
        stack,
        "launch",
        lambda name, args, cwd, log: launched.append((name, args, cwd, log)),
    )
    stack.start(apps_only=False, component="bot")
    assert [entry[0] for entry in launched] == ["bot"]
    assert launched[0][1] == ("poetry", "run", "python", "derfbot.py")
    stack.start_dependencies.assert_not_called()

    launched.clear()
    stack.start(apps_only=False, component="redis")
    assert not launched
    stack.start_dependencies.assert_called_once_with(("redis",))


def test_stop_component_filters_processes_and_dependencies(monkeypatch, tmp_path):
    stack = manage_stack.Stack(tmp_path)
    monkeypatch.setattr(manage_stack, "checkout_app_pids", lambda _: {})
    stack.stop_processes = Mock()
    stack.stop_dependencies = Mock()
    stack.stop(apps_only=False, component="api")
    stack.stop_processes.assert_called_once_with(apps_only=False, names={"api"})
    stack.stop_dependencies.assert_not_called()

    stack.stop_processes.reset_mock()
    stack.stop(apps_only=False, component="whisper")
    stack.stop_processes.assert_not_called()
    stack.stop_dependencies.assert_called_once_with(("whisper",))


def test_restart_uses_full_semantics_by_default_and_apps_only_opt_in(monkeypatch, tmp_path):
    stack = manage_stack.Stack(tmp_path)
    stack.stop = Mock()
    stack.start = Mock()
    stack.restart()
    stack.stop.assert_called_once_with(apps_only=False, component="all")
    stack.start.assert_called_once_with(apps_only=False, component="all")

    stack.stop.reset_mock()
    stack.start.reset_mock()
    stack.restart(apps_only=True)
    stack.stop.assert_called_once_with(apps_only=True, component="all")
    stack.start.assert_called_once_with(apps_only=True, component="all")


def test_status_component_reports_workflow_and_process(monkeypatch, capsys, tmp_path):
    class FakeLogs:
        UNIT_BY_COMPONENT = {"bot": "derfbot.service"}

        @staticmethod
        def detect_workflow(_):
            return type(
                "Status",
                (),
                {
                    "mode": "launcher",
                    "systemd_units": {},
                    "launcher_processes": {"bot": 4321},
                    "unmanaged_processes": {},
                    "units_installed": False,
                },
            )()

        @staticmethod
        def expand_components(value):
            return (value,)

    monkeypatch.setattr(manage_stack, "CLIENT_DIR", tmp_path)
    monkeypatch.setattr(manage_stack, "_logs_module", lambda: FakeLogs)
    assert manage_stack.main(["status", "bot"]) == 0
    output = capsys.readouterr().out
    assert "Stack workflow: launcher" in output
    assert "bot          OK (launcher PID 4321)" in output
