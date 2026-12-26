"""Start and stop the background DORF stack for this Linux checkout."""

import argparse
import fcntl
import json
import os
import selectors
import signal
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path

CLIENT_DIR = Path(__file__).resolve().parents[1]
DEPENDENCIES = ("redis", "whisper")
WORKING_DIR_LABEL = "com.docker.compose.project.working_dir"
SERVICE_LABEL = "com.docker.compose.service"
SHUTDOWN_TIMEOUT_S = 35
LAUNCH_LOG_MAX_BYTES = 50 * 1024 * 1024


class StackError(Exception):
    pass


def checkout_app_pids(client_dir: Path) -> dict[str, set[int]]:
    apps = {"bot": set(), "worker": set(), "api": set()}
    api_dir = client_dir.parent / "api"
    for cmdline in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            executable, *args = os.fsdecode(cmdline.read_bytes()).split("\0")
            executable = Path(executable).name
            if not (executable.startswith("python") or executable == "uvicorn"):
                continue
            cwd = (cmdline.parent / "cwd").resolve(strict=True)
            pid = int(cmdline.parent.name)
            if (
                cwd == api_dir
                and "main:app" in args
                and (executable == "uvicorn" or any(Path(arg).name == "uvicorn" for arg in args))
            ):
                apps["api"].add(pid)
            for name, script in (("bot", "derfbot.py"), ("worker", "whisper_worker.py")):
                if any(
                    Path(arg).name == script and (cwd / arg).resolve() == client_dir / script
                    for arg in args
                ):
                    apps[name].add(pid)
        except OSError:
            continue
    return apps


def process_start_ticks(pid: int) -> int | None:
    try:
        # The command name can contain spaces or parentheses. The remaining
        # fields start with state (field 3) and include starttime (field 22).
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return None if fields[0] == "Z" else int(fields[19])
    except (FileNotFoundError, ProcessLookupError):
        return None


def open_owned_process(record: dict) -> int | None:
    pid = record["pid"]
    try:
        fd = os.pidfd_open(pid)
    except ProcessLookupError:
        return None
    if process_start_ticks(pid) == record["start_ticks"]:
        return fd
    os.close(fd)
    return None


class Stack:
    def __init__(self, client_dir: Path):
        self.client_dir = client_dir
        self.runtime = client_dir / ".stack"
        self.state_path = self.runtime / "processes.json"
        self.boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        self.pid_namespace = os.readlink("/proc/self/ns/pid")
        self.processes = {}

    def load(self) -> None:
        if self.state_path.is_file():
            state = json.loads(self.state_path.read_text())
            if state["boot_id"] == self.boot_id:
                if state["processes"] and state["pid_namespace"] != self.pid_namespace:
                    raise StackError("Use the host process namespace to manage this running stack")
                self.processes = state["processes"]
        for name, record in tuple(self.processes.items()):
            fd = open_owned_process(record)
            if fd is None:
                del self.processes[name]
            else:
                os.close(fd)
        self.save()

    def save(self) -> None:
        temporary = self.state_path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(
                {
                    "boot_id": self.boot_id,
                    "pid_namespace": self.pid_namespace,
                    "processes": self.processes,
                }
            )
        )
        temporary.replace(self.state_path)

    def command(self, *args, capture=False):
        result = subprocess.run(
            args,
            cwd=self.client_dir,
            check=True,
            text=True,
            stdout=subprocess.PIPE if capture else None,
        )
        return result.stdout if capture else ""

    def inspect(self, container_ids) -> list[dict]:
        if not container_ids:
            return []
        # Request only identity and labels. Full docker inspect includes environment secrets.
        fmt = '{"id":"{{.Id}}","running":{{.State.Running}},"labels":{{json .Config.Labels}}}'
        return [
            json.loads(line)
            for line in self.command(
                "docker", "inspect", "--format", fmt, *container_ids, capture=True
            ).splitlines()
        ]

    def start_dependencies(self, services=DEPENDENCIES) -> None:
        ids = self.command("docker", "compose", "ps", "--all", "--quiet", capture=True).split()
        if any(
            (container["labels"] or {}).get(WORKING_DIR_LABEL) != str(self.client_dir)
            for container in self.inspect(ids)
        ):
            raise StackError("The Compose project contains containers from another checkout")
        self.command("docker", "compose", "up", "-d", "--wait", *services)

    def owned_dependencies(self) -> dict[str, str]:
        ids = self.command(
            "docker",
            "ps",
            "--quiet",
            "--filter",
            f"label={WORKING_DIR_LABEL}={self.client_dir}",
            capture=True,
        ).split()
        owners = {}
        for container in self.inspect(ids):
            labels = container["labels"] or {}
            service = labels.get(SERVICE_LABEL)
            if (
                container["running"]
                and labels.get(WORKING_DIR_LABEL) == str(self.client_dir)
                and service in DEPENDENCIES
            ):
                if service in owners:
                    raise StackError(
                        f"Multiple running {service} containers belong to this checkout"
                    )
                owners[service] = container["id"]
        return owners

    def ensure_apps_are_managed(self) -> None:
        for name, pids in checkout_app_pids(self.client_dir).items():
            record = self.processes.get(name)
            if record is not None:
                pids.discard(record["pid"])
            if pids:
                ids = ", ".join(str(pid) for pid in sorted(pids))
                raise StackError(
                    f"{name} is running outside this launcher (PID {ids}). Stop it from its original session first."
                )

    def launch(self, name: str, args, cwd: Path, log: str) -> None:
        if (record := self.processes.get(name)) is not None:
            fd = open_owned_process(record)
            if fd is not None:
                os.close(fd)
                print(f"{name} is already running")
                return
            del self.processes[name]
        log_path = self.client_dir / log
        log_path.parent.mkdir(parents=True, exist_ok=True)
        # Give stdout and stderr one reader that can rotate the file without
        # copying or truncating a live descriptor. It drains to EOF on stop.
        # Its inherited lock prevents a rapid restart racing the final writes.
        previous = self.runtime / f"{name}.previous.log"
        env = {**os.environ, "DORF_BACKGROUND_BOT": "1"} if name == "bot" else None
        with (self.runtime / f"{name}.capture.lock").open("ab") as lock:
            deadline = time.monotonic() + 3
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise StackError(f"Previous {name} log is still draining.") from None
                    time.sleep(0.02)
            if log_path.is_file() and not log_path.is_symlink() and log_path.stat().st_size >= LAUNCH_LOG_MAX_BYTES:
                log_path.replace(previous)
            flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW
            with os.fdopen(os.open(log_path, flags, 0o600), "ab") as output:
                reader = subprocess.Popen(
                    (sys.executable, "-IS", CLIENT_DIR / "scripts/capture_log.py",
                     log_path, previous, str(LAUNCH_LOG_MAX_BYTES)),
                    stdin=subprocess.PIPE, stdout=output, start_new_session=True,
                    pass_fds=(lock.fileno(),),
                )
            with reader.stdin:
                process = subprocess.Popen(
                    args,
                    cwd=cwd,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=reader.stdin,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
        start_ticks = process_start_ticks(process.pid)
        if start_ticks is None:
            raise StackError(f"{name} exited during launch. Check {log}.")
        self.processes[name] = {"pid": process.pid, "start_ticks": start_ticks}
        self.save()
        print(f"Started {name} (PID {process.pid})")

    def start(self, *, apps_only: bool) -> None:
        self.ensure_apps_are_managed()
        if not apps_only:
            self.start_dependencies()
            for service, container_id in self.owned_dependencies().items():
                filename = "redis.log" if service == "redis" else "whisper_server.log"
                self.launch(
                    f"{service}-logs",
                    ("docker", "logs", "-f", "--tail", "20", container_id),
                    self.client_dir,
                    f"logs/{filename}",
                )

        self.launch(
            "api",
            ("poetry", "run", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", "8100"),
            self.client_dir.parent / "api",
            "api.nohup.log",
        )
        self.launch(
            "worker",
            ("poetry", "run", "python", "whisper_worker.py"),
            self.client_dir,
            "whisper_worker.nohup.log",
        )
        self.launch(
            "bot", ("poetry", "run", "python", "derfbot.py"), self.client_dir, "bot.nohup.log"
        )

    def stop_processes(self, *, apps_only: bool) -> None:
        with ExitStack() as cleanup, selectors.DefaultSelector() as waiting:
            for name, record in tuple(self.processes.items()):
                if apps_only and name.endswith("-logs"):
                    continue
                fd = open_owned_process(record)
                if fd is None:
                    del self.processes[name]
                    continue
                cleanup.callback(os.close, fd)
                waiting.register(fd, selectors.EVENT_READ, name)
                try:
                    signal.pidfd_send_signal(fd, signal.SIGTERM)
                except ProcessLookupError:
                    pass

            deadline = time.monotonic() + SHUTDOWN_TIMEOUT_S
            while waiting.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self.save()
                    names = ", ".join(key.data for key in waiting.get_map().values())
                    raise StackError(f"Timed out waiting for {names} to shut down")
                for key, _ in waiting.select(remaining):
                    waiting.unregister(key.fileobj)
                    del self.processes[key.data]
                    print(f"Stopped {key.data}")
            self.save()

    def stop(self, *, apps_only: bool) -> None:
        self.ensure_apps_are_managed()
        self.stop_processes(apps_only=apps_only)
        if not apps_only:
            self.stop_dependencies()

    def stop_dependencies(self, services=DEPENDENCIES) -> None:
        containers = self.owned_dependencies()
        ids = [containers[service] for service in services if service in containers]
        if ids:
            self.command("docker", "stop", *ids)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action", choices=("start", "stop", "restart", "dependency-up", "dependency-down")
    )
    parser.add_argument("service", nargs="?", choices=DEPENDENCIES)
    parser.add_argument(
        "--apps-only", action="store_true", help="Leave Redis, Whisper, and log followers running"
    )
    args = parser.parse_args()
    if args.action.startswith("dependency-") != (args.service is not None):
        parser.error("Specify a service only with dependency-up or dependency-down")
    try:
        stack = Stack(CLIENT_DIR)
        stack.runtime.mkdir(mode=0o700, exist_ok=True)
        with (stack.runtime / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            stack.load()
            if args.action == "dependency-up":
                stack.start_dependencies((args.service,))
            elif args.action == "dependency-down":
                stack.stop_dependencies((args.service,))
            elif args.action == "restart":
                stack.stop(apps_only=True)
                stack.start(apps_only=args.apps_only)
            elif args.action == "stop":
                stack.stop(apps_only=args.apps_only)
            else:
                stack.start(apps_only=args.apps_only)
    except (StackError, OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        print(f"Stack operation failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
