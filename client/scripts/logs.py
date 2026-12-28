"""Detect the running stack workflow and follow logs for one component.

The launcher writes rotated mirror files under ``client/`` and ``client/logs/``;
systemd user units write to the systemd user journal (and Redis/Whisper still
run as Compose containers, logged through ``docker compose logs``).  This
module selects the right follow command for the active workflow without
starting, stopping, or signalling any service.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

CLIENT_DIR = Path(__file__).resolve().parents[1]
APP_COMPONENTS = ("bot", "worker", "api")
CONTAINER_COMPONENTS = ("redis", "whisper")
ALL_COMPONENTS = ("bot", "worker", "api", "redis", "whisper")
UNIT_BY_COMPONENT = {
    "bot": "derfbot.service",
    "worker": "derf-whisper-worker.service",
    "api": "dorf-api.service",
}
ACTIVE_SYSTEMD_STATES = {"active", "activating", "reloading"}
COMPONENT_ALIASES = {
    "all": "all",
    "apps": "apps",
    "app": "apps",
    "bot": "bot",
    "derf": "bot",
    "derfbot": "bot",
    "worker": "worker",
    "stt": "worker",
    "whisper-worker": "worker",
    "whisper_worker": "worker",
    "api": "api",
    "dorf-api": "api",
    "redis": "redis",
    "whisper": "whisper",
    "whisper-server": "whisper",
    "whisper_server": "whisper",
    "docker": "containers",
    "containers": "containers",
}
LAUNCHER_LOG_FILES = {
    "bot": ("bot.log", "bot.nohup.log"),
    "worker": ("whisper_worker.nohup.log",),
    "api": ("api.nohup.log",),
    "redis": ("logs/redis.log",),
    "whisper": ("logs/whisper_server.log",),
}


class LogError(RuntimeError):
    """A user-facing log selection error."""


@dataclass
class WorkflowStatus:
    mode: str
    systemd_units: dict[str, str] = field(default_factory=dict)
    launcher_processes: dict[str, int] = field(default_factory=dict)
    unmanaged_processes: dict[str, list[int]] = field(default_factory=dict)
    units_installed: bool = False

    def as_dict(self) -> dict:
        return {
            "mode": self.mode,
            "systemd_units": dict(self.systemd_units),
            "launcher_processes": dict(self.launcher_processes),
            "unmanaged_processes": dict(self.unmanaged_processes),
            "units_installed": self.units_installed,
        }


@dataclass
class LogPlan:
    mode: str
    component: str
    commands: list[list[str]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    files: list[Path] = field(default_factory=list)


def normalize_component(value: str | None) -> str:
    """Validate and canonicalize a component selector."""
    key = (value or "all").strip().lower()
    canonical = COMPONENT_ALIASES.get(key)
    if canonical is None:
        choices = ", ".join(("all", "apps", *ALL_COMPONENTS, "containers"))
        raise ValueError(f"unknown component '{value}'; choose one of: {choices}")
    return canonical


def expand_components(value: str | None) -> tuple[str, ...]:
    component = normalize_component(value)
    if component == "all":
        return ALL_COMPONENTS
    if component == "apps":
        return APP_COMPONENTS
    if component == "containers":
        return CONTAINER_COMPONENTS
    return (component,)


def systemd_unit_state(unit: str) -> str:
    """Return a read-only systemd user unit ActiveState, or unavailable."""
    try:
        completed = subprocess.run(
            ["systemctl", "--user", "is-active", unit],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unavailable"
    output = (completed.stdout or "").strip().splitlines()
    state = output[0].strip() if output else ""
    if state in ACTIVE_SYSTEMD_STATES:
        return state
    if completed.returncode == 0 and not state:
        return "active"
    return state or "inactive"


def _record_is_alive(record: dict) -> bool:
    pid = record.get("pid")
    expected = record.get("start_ticks")
    if not isinstance(pid, int) or not isinstance(expected, int):
        return False
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    except (OSError, IndexError):
        return False
    if not fields or fields[0] == "Z":
        return False
    try:
        return int(fields[19]) == expected
    except (IndexError, ValueError):
        return False


def launcher_processes(client_dir: Path = CLIENT_DIR) -> dict[str, int]:
    """Return live processes recorded by manage_stack without mutating state."""
    state_path = client_dir / ".stack" / "processes.json"
    try:
        state = json.loads(state_path.read_text())
    except (OSError, ValueError):
        return {}
    try:
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        pid_namespace = os.readlink("/proc/self/ns/pid")
    except OSError:
        return {}
    if state.get("boot_id") != boot_id:
        return {}
    if state.get("processes") and state.get("pid_namespace") != pid_namespace:
        return {}
    live: dict[str, int] = {}
    for name, record in (state.get("processes") or {}).items():
        if isinstance(record, dict) and _record_is_alive(record):
            live[name] = record["pid"]
    return live


def _checkout_app_pids(client_dir: Path) -> dict[str, set[int]]:
    try:
        from . import manage_stack
    except ImportError:
        sibling = str(Path(__file__).resolve().parent)
        if sibling not in sys.path:
            sys.path.insert(0, sibling)
        import manage_stack

    return manage_stack.checkout_app_pids(client_dir)


def _units_installed(unit_dir: Path | None = None) -> bool:
    if unit_dir is None:
        config_home = os.getenv("XDG_CONFIG_HOME") or str(Path.home() / ".config")
        unit_dir = Path(config_home) / "systemd" / "user"
    return any((unit_dir / unit).is_file() for unit in UNIT_BY_COMPONENT.values())


def detect_workflow(
    client_dir: Path = CLIENT_DIR,
    *,
    unit_states: dict[str, str] | None = None,
    launcher: dict[str, int] | None = None,
    app_pids: dict[str, set[int]] | None = None,
    units_installed: bool | None = None,
) -> WorkflowStatus:
    """Detect whether app services run under systemd, the launcher, or neither."""
    if unit_states is None:
        unit_states = {
            component: systemd_unit_state(unit)
            for component, unit in UNIT_BY_COMPONENT.items()
        }
    active_units = {
        component: state
        for component, state in unit_states.items()
        if state in ACTIVE_SYSTEMD_STATES
    }
    if launcher is None:
        launcher = launcher_processes(client_dir)
    launcher_apps = {
        name: pid for name, pid in launcher.items() if name in APP_COMPONENTS
    }
    if app_pids is None:
        try:
            app_pids = _checkout_app_pids(client_dir)
        except OSError:
            app_pids = {name: set() for name in APP_COMPONENTS}
    unmanaged: dict[str, list[int]] = {}
    for component, pids in app_pids.items():
        recorded = {launcher_apps[component]} if component in launcher_apps else set()
        remaining = set(pids) - recorded
        if component in active_units:
            remaining = set()
        if remaining:
            unmanaged[component] = sorted(remaining)
    if active_units and launcher_apps:
        mode = "mixed"
    elif active_units:
        mode = "systemd"
    elif launcher_apps:
        mode = "launcher"
    elif unmanaged:
        mode = "unmanaged"
    else:
        mode = "stopped"
    if units_installed is None:
        units_installed = _units_installed()
    return WorkflowStatus(
        mode=mode,
        systemd_units=active_units,
        launcher_processes=launcher,
        unmanaged_processes=unmanaged,
        units_installed=units_installed,
    )


def _positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return parsed


def resolve_log_mode(workflow: WorkflowStatus) -> tuple[str, str]:
    """Return (plan_mode, note) for log following."""
    if workflow.mode == "mixed":
        units = ", ".join(sorted(workflow.systemd_units.values())) or "systemd"
        launcher = ", ".join(sorted(workflow.launcher_processes)) or "launcher"
        raise LogError(
            "Both systemd user units and the manage_stack launcher are active "
            f"(systemd: {units}; launcher: {launcher}). Stop one workflow first: "
            "use `just down --apps-only` for the launcher or "
            "`systemctl --user stop derfbot.service derf-whisper-worker.service dorf-api.service`."
        )
    if workflow.mode == "systemd":
        return "systemd", "systemd user units are active; following journal/Compose logs"
    if workflow.mode == "launcher":
        return "launcher", "manage_stack launcher processes are active; following launcher files"
    if workflow.mode == "unmanaged":
        pids = ", ".join(
            f"{name} PID {', '.join(map(str, values))}"
            for name, values in sorted(workflow.unmanaged_processes.items())
        )
        return (
            "launcher",
            f"foreground/unmanaged processes are running ({pids}); following launcher files",
        )
    if workflow.units_installed:
        return "systemd", "no stack is running; units are installed, showing journal history"
    return "launcher", "no stack is running; showing launcher log files"


def build_log_plan(
    mode: str,
    component: str | None = "all",
    *,
    client_dir: Path = CLIENT_DIR,
    lines: int = 100,
    since: str = "",
    follow: bool = True,
) -> LogPlan:
    """Build one or more follow commands for the selected mode and component."""
    if lines < 1:
        raise ValueError("--lines must be at least 1")
    if mode not in ("systemd", "launcher"):
        raise ValueError(f"unsupported log mode: {mode}")
    selected = expand_components(component)
    plan = LogPlan(mode=mode, component=normalize_component(component))
    since = (since or "").strip()
    if mode == "systemd":
        app_components = [name for name in selected if name in APP_COMPONENTS]
        if app_components:
            command = ["journalctl", "--user"]
            for name in app_components:
                command.extend(["-u", UNIT_BY_COMPONENT[name]])
            command.extend(["-n", str(lines), "--no-pager"])
            if since:
                command.extend(["--since", since])
            if follow:
                command.append("-f")
            plan.commands.append(command)
        container_components = [
            name for name in selected if name in CONTAINER_COMPONENTS
        ]
        if container_components:
            command = ["docker", "compose", "logs"]
            if follow:
                command.append("--follow")
            command.extend(["--tail", str(lines)])
            if since:
                command.extend(["--since", since])
            command.extend(container_components)
            plan.commands.append(command)
            plan.notes.append(
                "Compose container logs run under client/; --since accepts durations like 30m or timestamps"
            )
    else:
        files: list[Path] = []
        for name in selected:
            for relative in LAUNCHER_LOG_FILES[name]:
                files.append(client_dir / relative)
        if since:
            plan.notes.append(
                "--since applies to systemd journal/Compose logs; tail reads files from the end"
            )
        command = ["tail"]
        if follow:
            command.append("-F")
        command.extend(["-n", str(lines), *(str(path) for path in files)])
        plan.commands.append(command)
        plan.files = files
    return plan


def _prepare_launcher_files(plan: LogPlan) -> None:
    for path in plan.files:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch(exist_ok=True)
        except OSError:
            continue


def _run_commands(commands: list[list[str]], cwd: Path) -> int:
    if len(commands) == 1:
        try:
            return subprocess.call(commands[0], cwd=cwd)
        except KeyboardInterrupt:
            return 0
    processes = []
    try:
        for command in commands:
            processes.append(subprocess.Popen(command, cwd=cwd))
        while any(process.poll() is None for process in processes):
            time.sleep(0.1)
    except KeyboardInterrupt:
        for process in processes:
            if process.poll() is None:
                process.terminate()
        for process in processes:
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
        return 0
    results = [process.wait() for process in processes]
    return max(results, default=0)


def format_plan(plan: LogPlan) -> str:
    return "\n".join(shlex.join(command) for command in plan.commands)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "component",
        nargs="?",
        default="all",
        help="all, apps, bot, worker, api, redis, whisper, or containers",
    )
    parser.add_argument("-n", "--lines", type=_positive_int, default=100)
    parser.add_argument("--since", default="", help="journalctl/docker compose --since value")
    parser.add_argument(
        "--follow",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="follow new log output (default: yes)",
    )
    parser.add_argument(
        "--print-command",
        "--dry-run",
        dest="print_command",
        action="store_true",
        help="print the selected command without running it",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="print detected workflow and selected commands as JSON",
    )
    args = parser.parse_args(argv)
    try:
        normalize_component(args.component)
        workflow = detect_workflow(CLIENT_DIR)
        mode, mode_note = resolve_log_mode(workflow)
        plan = build_log_plan(
            mode,
            args.component,
            client_dir=CLIENT_DIR,
            lines=args.lines,
            since=args.since,
            follow=args.follow,
        )
    except (LogError, ValueError) as error:
        print(f"logs: {error}", file=sys.stderr)
        return 1
    if args.json:
        print(
            json.dumps(
                {
                    "workflow": workflow.as_dict(),
                    "mode": mode,
                    "note": mode_note,
                    "commands": plan.commands,
                    "notes": plan.notes,
                    "files": [str(path) for path in plan.files],
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    if plan.notes and not args.print_command:
        for note in plan.notes:
            print(f"logs: {note}", file=sys.stderr)
    if args.print_command:
        print(format_plan(plan))
        for note in plan.notes:
            print(f"logs: {note}", file=sys.stderr)
        return 0
    print(f"logs: {mode_note}", file=sys.stderr)
    if mode == "launcher":
        _prepare_launcher_files(plan)
    return _run_commands(plan.commands, CLIENT_DIR)


if __name__ == "__main__":
    raise SystemExit(main())
