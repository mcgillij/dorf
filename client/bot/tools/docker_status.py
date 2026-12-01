"""Docker status tool: reports containers on the local host plus any remote
hosts configured via SSH_HOSTS (queried over SSH with BatchMode keys, assumed
to be set up ahead of time). Read-only: it only ever runs `docker ps`, never
any mutating docker command."""

import json
import logging
import socket
from typing import List

from bot.config import DOCKER_STATUS_CACHE_TTL
from bot.redis_client import redis_client
from bot.tools import remote

logger = logging.getLogger(__name__)

_CACHE_KEY = "docker_status:cache"

_DOCKER_PS_ARGS = ["docker", "ps", "-a", "--format", "{{json .}}"]


def _query_host(host: str) -> List[dict]:
    """Return container dicts for one host; raises on any failure."""
    if host == "local":
        stdout = remote.run_local(_DOCKER_PS_ARGS)
    else:
        stdout = remote.run_remote(host, _DOCKER_PS_ARGS)
    containers = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            containers.append(json.loads(line))
        except json.JSONDecodeError:
            logger.warning("docker_status: unparseable line from %s: %r", host, line[:120])
    return containers


def _render_host(host: str, containers: List[dict], max_stopped: int = 8) -> List[str]:
    running = [c for c in containers if c.get("State") == "running"]
    stopped = [c for c in containers if c.get("State") != "running"]
    # Newest first, so a service that just crashed is visible and the
    # years-old cruft gets collapsed into a count.
    stopped.sort(key=lambda c: c.get("CreatedAt") or "", reverse=True)
    rows = [
        f"{host}: {len(running)} running, {len(stopped)} stopped",
        f"{'NAME':<28}{'IMAGE':<44}{'STATE':<10}{'STATUS':<24}",
    ]
    shown_stopped = stopped[:max_stopped]
    for c in running + shown_stopped:
        name = (c.get("Names") or "?")[:27]
        image = (c.get("Image") or "?")[:43]
        state = (c.get("State") or "?")[:9]
        status = (c.get("Status") or "?")[:23]
        rows.append(f"{name:<28}{image:<44}{state:<10}{status:<24}")
    hidden = len(stopped) - len(shown_stopped)
    if hidden > 0:
        rows.append(f"(…and {hidden} older stopped containers not shown)")
    return rows


def _query_hosts(hosts: List[str]) -> str:
    sections = []
    for host in hosts:
        try:
            containers = _query_host(host)
        except Exception as exc:
            logger.warning("docker_status: host %s failed: %s", host, exc)
            sections.append(f"{host}: unreachable ({exc})")
            continue
        sections.append("\n".join(_render_host(host, containers)))
    return "\n\n".join(sections)


def _cache_key(hosts: List[str]) -> str:
    return f"{_CACHE_KEY}:{','.join(hosts)}"


def _cache_read(hosts: List[str]) -> str | None:
    try:
        return redis_client.get(_cache_key(hosts))
    except Exception:
        logger.warning("docker_status: cache read failed; querying hosts directly")
        return None


def _cache_write(hosts: List[str], report: str, ttl: int) -> None:
    try:
        redis_client.set(_cache_key(hosts), report, ex=ttl)
    except Exception:
        logger.warning("docker_status: cache write failed; continuing without cache")


def collect_docker_status(hosts: List[str] | None = None) -> str:
    """Gather and render docker status for the given hosts (default: all)."""
    if hosts is None:
        hosts = remote.resolve_hosts()
    report = _cache_read(hosts)
    if report is None:
        report = _query_hosts(hosts)
        _cache_write(hosts, report, DOCKER_STATUS_CACHE_TTL)
    return report


def get_docker_status(hosts: str = "") -> str:
    """Get the status of all docker containers on dorf's server and the remote servers (ryzen, ymir). Optionally pass one host name to only report on that host. Pass hosts='local' for only dorf's own server."""
    return collect_docker_status(remote.parse_host_param(hosts))


if __name__ == "__main__":
    # Manual smoke test: poetry run python -m bot.tools.docker_status
    print(f"reporting as host: {socket.gethostname()}")
    print(collect_docker_status())
