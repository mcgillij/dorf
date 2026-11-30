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
        assert manage_stack.checkout_app_pids(stack.client_dir)["bot"] == {
            stack.processes["bot"]["pid"]
        }

        stack.stop(apps_only=True)

        assert started[1].wait(timeout=2) != 0
        assert foreign.poll() is None
        assert not stack.processes
    finally:
        for child in started:
            if child.poll() is None:
                child.terminate()
            child.wait(timeout=2)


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
