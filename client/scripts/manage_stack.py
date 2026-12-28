"""Start and stop the background DORF stack for this Linux checkout."""

import argparse
import fcntl
import json
import os
import re
import selectors
import shutil
import signal
import subprocess
import sys
import time
from contextlib import ExitStack
from http.client import HTTPException
from pathlib import Path
from urllib.request import urlopen

from dotenv import load_dotenv

CLIENT_DIR = Path(__file__).resolve().parents[1]
DEPENDENCIES = ("redis", "whisper")
WORKING_DIR_LABEL = "com.docker.compose.project.working_dir"
SERVICE_LABEL = "com.docker.compose.service"
SHUTDOWN_TIMEOUT_S = 35
LAUNCH_LOG_MAX_BYTES = 50 * 1024 * 1024
APP_COMPONENTS = ("api", "worker", "bot")
LMSTUDIO_DEFAULT_MODEL = "qwen/qwen3-4b-2507"
LMSTUDIO_DEFAULT_PORT = 1234
LMSTUDIO_DEFAULT_CONTEXT_LENGTH = 8192
LMSTUDIO_DEFAULT_TTL_S = 86400
LMSTUDIO_BIND = "127.0.0.1"
LMSTUDIO_HTTP_TIMEOUT_S = 2
LMSTUDIO_START_TIMEOUT_S = 30
LMSTUDIO_LOAD_TIMEOUT_S = 300
LMSTUDIO_WAIT_TIMEOUT_S = 30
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
    "model": "model",
    "lmstudio": "model",
    "lm-studio": "model",
    "llmster": "model",
}
MODEL_COMPONENTS = ("model",)
APP_LAUNCHES = (
    (
        "api",
        ("poetry", "run", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", "8100"),
    ),
    ("worker", ("poetry", "run", "python", "whisper_worker.py")),
    ("bot", ("poetry", "run", "python", "derfbot.py")),
)


class StackError(Exception):
    pass


def normalize_component(value: str | None) -> str:
    key = (value or "all").strip().lower()
    canonical = COMPONENT_ALIASES.get(key)
    if canonical is None:
        choices = ", ".join(
            ("all", "apps", *APP_COMPONENTS, *MODEL_COMPONENTS, "redis", "whisper", "containers")
        )
        raise ValueError(f"unknown component '{value}'; choose one of: {choices}")
    return canonical


def select_components(component: str | None, apps_only: bool) -> tuple[set[str], set[str]]:
    canonical = normalize_component(component)
    if canonical == "all":
        if apps_only:
            return set(APP_COMPONENTS), set()
        return set(APP_COMPONENTS), set(DEPENDENCIES)
    if canonical == "apps":
        return set(APP_COMPONENTS), set()
    if canonical == "containers":
        if apps_only:
            raise StackError("--apps-only cannot be combined with a container selector")
        return set(), set(DEPENDENCIES)
    if canonical in MODEL_COMPONENTS:
        if apps_only:
            raise StackError("--apps-only cannot be combined with the model selector")
        return set(), set()
    if canonical in APP_COMPONENTS:
        return {canonical}, set()
    if apps_only:
        raise StackError(
            f"--apps-only cannot be combined with the {canonical} dependency selector"
        )
    return set(), {canonical}


def _clean_command_output(text: str) -> str:
    cleaned = re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", text or "")
    parts = [part.strip() for part in re.split(r"[\r\n]+", cleaned) if part.strip()]
    return " | ".join(parts[-3:])[:500]


def _parse_env_int(
    name: str,
    raw: str,
    default: int,
    minimum: int,
    maximum: int | None = None,
) -> int:
    text = raw.strip()
    if not text:
        return default
    try:
        value = int(text)
    except ValueError:
        raise StackError(f"{name} must be an integer, got {text!r}") from None
    if value < minimum or (maximum is not None and value > maximum):
        bounds = f">= {minimum}" if maximum is None else f"between {minimum} and {maximum}"
        raise StackError(f"{name} must be {bounds}, got {value}")
    return value


def lmstudio_settings() -> dict[str, object]:
    return {
        "model": os.getenv("LMSTUDIO_MODEL", "").strip() or LMSTUDIO_DEFAULT_MODEL,
        "port": _parse_env_int(
            "LMSTUDIO_PORT",
            os.getenv("LMSTUDIO_PORT", ""),
            LMSTUDIO_DEFAULT_PORT,
            1,
            65535,
        ),
        "context_length": _parse_env_int(
            "LMSTUDIO_CONTEXT_LENGTH",
            os.getenv("LMSTUDIO_CONTEXT_LENGTH", ""),
            LMSTUDIO_DEFAULT_CONTEXT_LENGTH,
            1,
        ),
        "ttl_s": _parse_env_int(
            "LMSTUDIO_TTL_S",
            os.getenv("LMSTUDIO_TTL_S", ""),
            LMSTUDIO_DEFAULT_TTL_S,
            0,
        ),
    }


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

    def lmstudio_cli(self) -> str:
        configured = os.getenv("LMSTUDIO_CLI", "").strip()
        candidates: list[str] = []
        if configured:
            if os.sep in configured or configured.startswith("~"):
                candidates.append(str(Path(configured).expanduser()))
            else:
                found = shutil.which(configured)
                if found:
                    return found
                candidates.append(configured)
        found = shutil.which("lms")
        if found:
            candidates.append(found)
        candidates.append(str(Path.home() / ".lmstudio" / "bin" / "lms"))
        for candidate in candidates:
            path = Path(candidate)
            if path.is_file() and os.access(path, os.X_OK):
                return str(path)
        hint = configured or "lms"
        raise StackError(
            f"LM Studio CLI not found ({hint}). Install LM Studio or set "
            "LMSTUDIO_CLI to its lms binary."
        )

    @staticmethod
    def _lmstudio_models(port: int) -> list[object] | None:
        try:
            with urlopen(
                f"http://{LMSTUDIO_BIND}:{port}/api/v0/models",
                timeout=LMSTUDIO_HTTP_TIMEOUT_S,
            ) as response:
                payload = json.load(response)
        except (OSError, ValueError, HTTPException):
            return None
        models = payload.get("data") if isinstance(payload, dict) else None
        return models if isinstance(models, list) else None

    def lmstudio_server_ready(self, port: int) -> bool:
        return self._lmstudio_models(port) is not None

    def lmstudio_model_loaded(self, port: int, model: str) -> bool:
        models = self._lmstudio_models(port)
        if models is None:
            return False
        return any(
            isinstance(entry, dict)
            and entry.get("id") == model
            and entry.get("state") == "loaded"
            for entry in models
        )

    def run_lmstudio(self, cli: str, args, timeout: float) -> str:
        command = (cli, *args)
        try:
            completed = subprocess.run(
                command,
                cwd=self.client_dir,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise StackError(
                f"LM Studio command timed out after {timeout:g}s: lms {' '.join(args)}"
            ) from None
        except OSError as error:
            raise StackError(f"Failed to run LM Studio CLI {cli}: {error}") from None
        output = completed.stdout or ""
        if completed.returncode != 0:
            detail = _clean_command_output(output)
            message = (
                f"LM Studio command failed ({completed.returncode}): "
                f"lms {' '.join(args)}"
            )
            if detail:
                message += f" - {detail}"
            raise StackError(message)
        return output

    def _wait_lmstudio(self, check, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if check():
                return True
            time.sleep(0.5)
        return bool(check())

    def ensure_lmstudio(self) -> None:
        load_dotenv(self.client_dir / ".env", override=False)
        settings = lmstudio_settings()
        port = int(settings["port"])
        model = str(settings["model"])
        cli = self.lmstudio_cli()
        if not self.lmstudio_server_ready(port):
            print(f"Starting LM Studio headless server on {LMSTUDIO_BIND}:{port}")
            self.run_lmstudio(
                cli,
                ("server", "start", "--port", str(port), "--bind", LMSTUDIO_BIND),
                timeout=LMSTUDIO_START_TIMEOUT_S,
            )
            if not self._wait_lmstudio(
                lambda: self.lmstudio_server_ready(port), LMSTUDIO_WAIT_TIMEOUT_S
            ):
                raise StackError(
                    f"LM Studio server did not become ready on {LMSTUDIO_BIND}:{port}"
                )
        if self.lmstudio_model_loaded(port, model):
            print(f"LM Studio model {model} is already loaded")
            return
        context_length = int(settings["context_length"])
        ttl_s = int(settings["ttl_s"])
        print(f"Loading LM Studio model {model} (context {context_length})")
        args = ["load", model, "-y", "-c", str(context_length)]
        if ttl_s > 0:
            args.extend(["--ttl", str(ttl_s)])
        self.run_lmstudio(cli, args, timeout=LMSTUDIO_LOAD_TIMEOUT_S)
        if not self._wait_lmstudio(
            lambda: self.lmstudio_model_loaded(port, model), LMSTUDIO_WAIT_TIMEOUT_S
        ):
            raise StackError(
                f"LM Studio model {model} did not report loaded on port {port}"
            )
        print(f"Loaded LM Studio model {model}")

    def lmstudio_status(self) -> tuple[bool, str]:
        load_dotenv(self.client_dir / ".env", override=False)
        settings = lmstudio_settings()
        port = int(settings["port"])
        model = str(settings["model"])
        if not self.lmstudio_server_ready(port):
            return False, f"server not ready on {LMSTUDIO_BIND}:{port}"
        if not self.lmstudio_model_loaded(port, model):
            return False, f"model {model} not loaded"
        return True, f"{model} loaded on {LMSTUDIO_BIND}:{port}"

    def start(self, *, apps_only: bool, component: str = "all") -> None:
        canonical = normalize_component(component)
        app_names, dep_names = select_components(component, apps_only)
        if app_names:
            self.ensure_apps_are_managed()
        if canonical in MODEL_COMPONENTS or (canonical == "all" and not apps_only):
            self.ensure_lmstudio()
        if dep_names:
            self.start_dependencies(tuple(dep_names))
            for service, container_id in self.owned_dependencies().items():
                if service not in dep_names:
                    continue
                filename = "redis.log" if service == "redis" else "whisper_server.log"
                self.launch(
                    f"{service}-logs",
                    ("docker", "logs", "-f", "--tail", "20", container_id),
                    self.client_dir,
                    f"logs/{filename}",
                )

        for name, args in APP_LAUNCHES:
            if name not in app_names:
                continue
            cwd = self.client_dir.parent / "api" if name == "api" else self.client_dir
            log = {
                "api": "api.nohup.log",
                "worker": "whisper_worker.nohup.log",
                "bot": "bot.nohup.log",
            }[name]
            self.launch(name, args, cwd, log)

    def stop_processes(self, *, apps_only: bool, names: set[str] | None = None) -> None:
        with ExitStack() as cleanup, selectors.DefaultSelector() as waiting:
            for name, record in tuple(self.processes.items()):
                if apps_only and name.endswith("-logs"):
                    continue
                if names is not None and name not in names:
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

    def stop(self, *, apps_only: bool, component: str = "all") -> None:
        canonical = normalize_component(component)
        app_names, dep_names = select_components(canonical, apps_only)
        if canonical == "all":
            self.ensure_apps_are_managed()
            self.stop_processes(apps_only=apps_only)
            if not apps_only:
                self.stop_dependencies()
            return
        if canonical in MODEL_COMPONENTS:
            return
        if app_names:
            self.ensure_apps_are_managed()
            if canonical == "apps":
                self.stop_processes(apps_only=True)
            else:
                self.stop_processes(apps_only=False, names=app_names)
            return
        if dep_names:
            followers = {f"{name}-logs" for name in dep_names}
            if any(name in self.processes for name in followers):
                self.stop_processes(apps_only=False, names=followers)
            self.stop_dependencies(tuple(dep_names))

    def restart(self, *, apps_only: bool = False, component: str = "all") -> None:
        self.stop(apps_only=apps_only, component=component)
        self.start(apps_only=apps_only, component=component)

    def stop_dependencies(self, services=DEPENDENCIES) -> None:
        containers = self.owned_dependencies()
        ids = [containers[service] for service in services if service in containers]
        if ids:
            self.command("docker", "stop", *ids)


def _logs_module():
    try:
        from . import logs
    except ImportError:
        sibling = str(Path(__file__).resolve().parent)
        if sibling not in sys.path:
            sys.path.insert(0, sibling)
        import logs
    return logs


def _run_logs(args, parser) -> int:
    logs = _logs_module()
    component = args.service or "all"
    if args.apps_only:
        if component == "all":
            component = "apps"
        else:
            try:
                canonical = normalize_component(component)
            except ValueError as error:
                parser.error(str(error))
            if canonical not in ("apps", *APP_COMPONENTS):
                parser.error("--apps-only only applies to app components or all/apps")
    log_argv = [component]
    if args.lines is not None:
        log_argv.extend(["--lines", str(args.lines)])
    if args.since is not None:
        log_argv.extend(["--since", args.since])
    if args.no_follow:
        log_argv.append("--no-follow")
    if args.print_command:
        log_argv.append("--print-command")
    return logs.main(log_argv)


def _run_status(component: str) -> int:
    logs = _logs_module()
    workflow = logs.detect_workflow(CLIENT_DIR)
    print(f"Stack workflow: {workflow.mode}")
    if component == "all":
        try:
            from . import check_stack
        except ImportError:
            import check_stack
        return check_stack.main()
    if component in MODEL_COMPONENTS:
        try:
            ok, detail = Stack(CLIENT_DIR).lmstudio_status()
        except (StackError, OSError, ValueError) as error:
            ok, detail = False, str(error)
        print(f"{'model':<12} {'OK' if ok else 'FAIL'} ({detail})")
        return 0 if ok else 1
    selected = logs.expand_components(component)
    healthy = True
    for name in selected:
        if name in APP_COMPONENTS:
            if name in workflow.systemd_units:
                ok, detail = True, (
                    f"systemd {logs.UNIT_BY_COMPONENT[name]} ({workflow.systemd_units[name]})"
                )
            elif name in workflow.launcher_processes:
                ok, detail = True, f"launcher PID {workflow.launcher_processes[name]}"
            elif name in workflow.unmanaged_processes:
                pids = ", ".join(str(pid) for pid in workflow.unmanaged_processes[name])
                ok, detail = True, f"unmanaged PID {pids}"
            else:
                ok, detail = False, "not running"
        else:
            ok, detail = False, "not running"
            try:
                containers = Stack(CLIENT_DIR).owned_dependencies()
                if name in containers:
                    ok, detail = True, f"container {containers[name][:12]}"
            except (StackError, OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
                detail = f"container check unavailable ({type(error).__name__})"
        print(f"{name:<12} {'OK' if ok else 'FAIL'} ({detail})")
        healthy = healthy and ok
    return 0 if healthy else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=(
            "start", "stop", "restart", "status", "logs", "dependency-up", "dependency-down"
        ),
    )
    parser.add_argument(
        "service",
        nargs="?",
        help=(
            "component selector "
            "(all, apps, bot, worker, api, model, redis, whisper, containers)"
        ),
    )
    parser.add_argument(
        "--apps-only", action="store_true", help="Leave Redis, Whisper, and log followers running"
    )
    parser.add_argument("--lines", type=int, default=None, help="log lines (logs action)")
    parser.add_argument("--since", default=None, help="journalctl/Compose --since (logs action)")
    parser.add_argument(
        "--no-follow", action="store_true", help="print recent logs and exit (logs action)"
    )
    parser.add_argument(
        "--print-command",
        "--dry-run",
        dest="print_command",
        action="store_true",
        help="print the selected log command without running it",
    )
    args = parser.parse_args(argv)
    if args.action == "logs":
        return _run_logs(args, parser)
    if args.action in ("dependency-up", "dependency-down"):
        if args.service is None:
            parser.error("Specify a service (redis or whisper) with dependency-up or dependency-down")
        if args.service not in DEPENDENCIES:
            parser.error("dependency actions require redis or whisper")
        component = args.service
    else:
        try:
            component = normalize_component(args.service)
        except ValueError as error:
            parser.error(str(error))
        if args.action == "status":
            return _run_status(component)
    try:
        stack = Stack(CLIENT_DIR)
        stack.runtime.mkdir(mode=0o700, exist_ok=True)
        with (stack.runtime / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            stack.load()
            if args.action == "dependency-up":
                stack.start_dependencies((component,))
            elif args.action == "dependency-down":
                stack.stop_dependencies((component,))
            elif args.action == "restart":
                stack.restart(apps_only=args.apps_only, component=component)
            elif args.action == "stop":
                stack.stop(apps_only=args.apps_only, component=component)
            else:
                stack.start(apps_only=args.apps_only, component=component)
    except (StackError, OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        print(f"Stack operation failed: {error}", file=sys.stderr)
        return 1
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
