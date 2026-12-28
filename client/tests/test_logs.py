import json
import subprocess
import sys

import pytest

from scripts import logs, manage_stack


def test_detect_workflow_modes_and_metadata(tmp_path):
    stopped = logs.detect_workflow(
        tmp_path,
        unit_states={"bot": "inactive", "worker": "inactive", "api": "inactive"},
        launcher={},
        app_pids={"bot": set(), "worker": set(), "api": set()},
        units_installed=False,
    )
    assert stopped.mode == "stopped"
    assert not stopped.units_installed

    systemd = logs.detect_workflow(
        tmp_path,
        unit_states={"bot": "active", "worker": "inactive", "api": "inactive"},
        launcher={},
        app_pids={"bot": {10}, "worker": set(), "api": set()},
        units_installed=True,
    )
    assert systemd.mode == "systemd"
    assert systemd.systemd_units == {"bot": "active"}
    assert not systemd.unmanaged_processes

    launcher = logs.detect_workflow(
        tmp_path,
        unit_states={"bot": "inactive", "worker": "inactive", "api": "inactive"},
        launcher={"bot": 10, "redis-logs": 11},
        app_pids={"bot": {10}, "worker": set(), "api": set()},
        units_installed=False,
    )
    assert launcher.mode == "launcher"
    assert launcher.launcher_processes == {"bot": 10, "redis-logs": 11}

    mixed = logs.detect_workflow(
        tmp_path,
        unit_states={"bot": "active", "worker": "inactive", "api": "inactive"},
        launcher={"worker": 10},
        app_pids={"bot": {1}, "worker": {10}, "api": set()},
        units_installed=True,
    )
    assert mixed.mode == "mixed"
    with pytest.raises(logs.LogError, match="Both systemd user units and the manage_stack launcher"):
        logs.resolve_log_mode(mixed)

    unmanaged = logs.detect_workflow(
        tmp_path,
        unit_states={"bot": "inactive", "worker": "inactive", "api": "inactive"},
        launcher={},
        app_pids={"bot": {123}, "worker": set(), "api": set()},
        units_installed=False,
    )
    assert unmanaged.mode == "unmanaged"
    assert unmanaged.unmanaged_processes == {"bot": [123]}
    mode, note = logs.resolve_log_mode(unmanaged)
    assert mode == "launcher" and "foreground/unmanaged" in note


@pytest.mark.parametrize(
    "component, expected",
    [
        ("all", ("bot", "worker", "api", "redis", "whisper")),
        ("apps", ("bot", "worker", "api")),
        ("derf", ("bot",)),
        ("stt", ("worker",)),
        ("dorf-api", ("api",)),
        ("containers", ("redis", "whisper")),
        ("docker", ("redis", "whisper")),
    ],
)
def test_expand_components_aliases(component, expected):
    assert logs.expand_components(component) == expected


def test_build_systemd_log_plan_supports_since_lines_and_components(tmp_path):
    plan = logs.build_log_plan(
        "systemd",
        "all",
        client_dir=tmp_path,
        lines=42,
        since="30 min ago",
        follow=True,
    )
    assert len(plan.commands) == 2
    journal = plan.commands[0]
    assert journal[:2] == ["journalctl", "--user"]
    for unit in ("derfbot.service", "derf-whisper-worker.service", "dorf-api.service"):
        assert unit in journal
    assert ["-n", "42"] == journal[journal.index("-n"):journal.index("-n") + 2]
    assert journal[journal.index("--since") + 1] == "30 min ago"
    assert journal[-1] == "-f"
    compose = plan.commands[1]
    assert compose[:3] == ["docker", "compose", "logs"]
    assert "--follow" in compose and "--tail" in compose
    assert compose[compose.index("--since") + 1] == "30 min ago"
    assert compose[-2:] == ["redis", "whisper"]
    assert any("Compose container logs" in note for note in plan.notes)

    bot_plan = logs.build_log_plan(
        "systemd", "bot", client_dir=tmp_path, lines=5, since="", follow=False
    )
    assert len(bot_plan.commands) == 1
    assert bot_plan.commands[0] == [
        "journalctl", "--user", "-u", "derfbot.service", "-n", "5", "--no-pager"
    ]
    container_plan = logs.build_log_plan(
        "systemd", "redis", client_dir=tmp_path, lines=5, since="", follow=False
    )
    assert container_plan.commands == [
        ["docker", "compose", "logs", "--tail", "5", "redis"]
    ]


def test_build_launcher_log_plan_selects_files_and_notes_since(tmp_path):
    plan = logs.build_log_plan(
        "launcher",
        "bot",
        client_dir=tmp_path,
        lines=15,
        since="1 hour ago",
        follow=True,
    )
    assert plan.commands == [[
        "tail",
        "-F",
        "-n",
        "15",
        str(tmp_path / "bot.log"),
        str(tmp_path / "bot.nohup.log"),
    ]]
    assert plan.files == [tmp_path / "bot.log", tmp_path / "bot.nohup.log"]
    assert any("--since applies" in note for note in plan.notes)

    all_plan = logs.build_log_plan(
        "launcher", "all", client_dir=tmp_path, lines=7, follow=False
    )
    assert all_plan.commands[0][:3] == ["tail", "-n", "7"]
    assert str(tmp_path / "logs/redis.log") in all_plan.commands[0]
    assert str(tmp_path / "api.nohup.log") in all_plan.commands[0]

    container_plan = logs.build_log_plan(
        "launcher", "containers", client_dir=tmp_path, lines=9, follow=True
    )
    assert container_plan.commands == [[
        "tail",
        "-F",
        "-n",
        "9",
        str(tmp_path / "logs/redis.log"),
        str(tmp_path / "logs/whisper_server.log"),
    ]]


def test_resolve_log_mode_uses_installed_units_when_stopped(tmp_path):
    stopped = logs.WorkflowStatus(mode="stopped", units_installed=True)
    assert logs.resolve_log_mode(stopped)[0] == "systemd"
    stopped_no_units = logs.WorkflowStatus(mode="stopped", units_installed=False)
    assert logs.resolve_log_mode(stopped_no_units)[0] == "launcher"


def test_launcher_processes_reads_state_without_mutating_it(monkeypatch, tmp_path):
    ticks = manage_stack.process_start_ticks
    import os
    pid = os.getpid()
    record = {"pid": pid, "start_ticks": ticks(pid)}
    stack = tmp_path / ".stack"
    stack.mkdir()
    state_path = stack / "processes.json"
    boot_id = "/proc/sys/kernel/random/boot_id"
    from pathlib import Path
    payload = {
        "boot_id": Path(boot_id).read_text().strip(),
        "pid_namespace": os.readlink("/proc/self/ns/pid"),
        "processes": {"bot": record},
    }
    original = json.dumps(payload)
    state_path.write_text(original)
    assert logs.launcher_processes(tmp_path) == {"bot": pid}
    assert state_path.read_text() == original


def test_logs_cli_print_command_and_json(monkeypatch, capsys, tmp_path):
    workflow = logs.WorkflowStatus(
        mode="systemd",
        systemd_units={"bot": "active"},
        launcher_processes={},
        unmanaged_processes={},
        units_installed=True,
    )
    monkeypatch.setattr(logs, "CLIENT_DIR", tmp_path)
    monkeypatch.setattr(logs, "detect_workflow", lambda _: workflow)
    assert logs.main(["bot", "--lines", "12", "--since", "10m", "--print-command"]) == 0
    out = capsys.readouterr()
    assert out.out.strip() == (
        "journalctl --user -u derfbot.service -n 12 --no-pager --since 10m -f"
    )

    assert logs.main(["all", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["mode"] == "systemd"
    assert payload["workflow"]["mode"] == "systemd"
    assert payload["commands"][0][0] == "journalctl"


def test_logs_cli_launcher_executes_and_prepares_files(monkeypatch, capsys, tmp_path):
    workflow = logs.WorkflowStatus(mode="launcher", launcher_processes={"bot": 10})
    monkeypatch.setattr(logs, "CLIENT_DIR", tmp_path)
    monkeypatch.setattr(logs, "detect_workflow", lambda _: workflow)
    calls = []

    def run(commands, cwd):
        calls.append((commands, cwd))
        return 0

    monkeypatch.setattr(logs, "_run_commands", run)
    assert logs.main(["bot", "--lines", "3"]) == 0
    assert calls
    assert calls[0][1] == tmp_path
    assert calls[0][0][0][0:4] == ["tail", "-F", "-n", "3"]
    assert (tmp_path / "bot.log").is_file()
    assert (tmp_path / "bot.nohup.log").is_file()


def test_logs_cli_reports_mixed_workflows(monkeypatch, capsys, tmp_path):
    workflow = logs.WorkflowStatus(
        mode="mixed",
        systemd_units={"bot": "active"},
        launcher_processes={"worker": 10},
    )
    monkeypatch.setattr(logs, "CLIENT_DIR", tmp_path)
    monkeypatch.setattr(logs, "detect_workflow", lambda _: workflow)
    assert logs.main(["all"]) == 1
    captured = capsys.readouterr()
    assert "Both systemd user units" in captured.err


def test_manage_stack_logs_action_delegates_to_logs_module(monkeypatch):
    captured = []

    class FakeLogs:
        @staticmethod
        def main(argv):
            captured.append(argv)
            return 0

    monkeypatch.setattr(manage_stack, "_logs_module", lambda: FakeLogs)
    assert manage_stack.main(
        ["logs", "worker", "--lines", "25", "--since", "5m", "--print-command"]
    ) == 0
    assert captured == [["worker", "--lines", "25", "--since", "5m", "--print-command"]]

    assert manage_stack.main(["logs", "all", "--apps-only"]) == 0
    assert captured[-1] == ["apps"]


def test_legacy_shims_warn_and_delegate(monkeypatch, capsys):
    for script, action in (
        ("startup", "start"),
        ("kill", "stop"),
        ("restart", "restart"),
    ):
        text = (manage_stack.CLIENT_DIR / script).read_text()
        assert "deprecated" in text
        assert f"scripts.manage_stack {action}" in text
    # Running with --help must not touch the stack; it only parses arguments.
    completed = subprocess.run(
        [sys.executable, "-m", "scripts.manage_stack", "start", "--help"],
        cwd=manage_stack.CLIENT_DIR,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert completed.returncode == 0
    assert "start" in completed.stdout
