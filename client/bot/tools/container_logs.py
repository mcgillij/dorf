"""Container logs tool: tail the recent log output of a named docker container.
Read-only (`docker logs`), with a `--tail` bound so the model can't ask for
infinity. If the container isn't on the first host, it tries the others —
the model doesn't always know which box something runs on."""

import logging
import re

from bot.tools import remote

logger = logging.getLogger(__name__)

MIN_LINES = 10
MAX_LINES = 200
# Cap the returned text so a chatty container can't flood the model context.
_MAX_CHARS = 6000

_ANSI = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")


def _strip_ansi(text: str) -> str:
    return _ANSI.sub("", text)


def _logs_args(container: str, lines: int) -> list[str]:
    return ["docker", "logs", "--tail", str(lines), "--", container]


def _read_logs(host: str, container: str, lines: int) -> str:
    args = _logs_args(container, lines)
    if host == "local":
        return remote.run_local(args, merge_stderr=True)
    return remote.run_remote(host, args, merge_stderr=True)


def get_container_logs(container: str, lines: int = 50, host: str = "") -> str:
    """Get the recent log output of a docker container by name, to diagnose why something crashed or misbehaves. container is required; lines is how many lines to show (10-200); host is optional, leave empty to search dorf's server then the remote servers."""
    container = (container or "").strip()
    if not container:
        return "container name is required"
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", container):
        return "Use a Docker container name or ID."
    try:
        lines = min(max(int(lines), MIN_LINES), MAX_LINES)
    except (TypeError, ValueError):
        lines = 50

    try:
        order = remote.resolve_hosts([host.strip()] if host.strip() else None)
    except ValueError as exc:
        return str(exc)
    errors = []
    for target in order:
        try:
            output = _read_logs(target, container, lines)
        except Exception as exc:
            errors.append(f"{target}: {exc}")
            continue
        body = _strip_ansi(output).strip()[-_MAX_CHARS:]
        return f"{target} — {container} (last {lines} lines):\n{body}"
    detail = "; ".join(errors) if errors else "no hosts to try"
    missing = sum("No such container" in e for e in errors)
    if missing and missing == len(errors):
        return f"container '{container}' not found on any host ({detail})"
    if missing:
        return f"partial search for '{container}': some hosts could not be checked ({detail})"
    return f"could not read logs for '{container}' ({detail})"
