"""Shared machinery for tools that gather data from this host and (optionally)
SSH-reachable remote hosts.

Tools here stay read-only by convention: they run fixed command lists, never
anything assembled from user input, and never a mutating command."""

import logging
import shlex
import socket
import subprocess

from bot.config import SSH_HOSTS
from bot.redis_client import redis_client

logger = logging.getLogger(__name__)

SSH_BASE_ARGS = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5"]
_DEFAULT_TIMEOUT_S = 10


def resolve_hosts(requested: list[str] | None = None) -> list[str]:
    """Hosts a report covers: local first, then configured SSH hosts.

    A configured host whose name matches this machine's hostname is skipped,
    so the same box never appears twice under two names. Explicitly requested
    hosts are used verbatim."""
    if requested:
        return requested
    local_hostname = socket.gethostname().lower()
    hosts = ["local"]
    for host in SSH_HOSTS:
        if host.lower() != local_hostname:
            hosts.append(host)
    return hosts


# Values an LLM may pass to mean "check everywhere" instead of a real hostname.
_ALL_HOSTS_WORDS = {"all", "everything", "any", "*", "everyone", "everywhere"}


def parse_host_param(value: str | None) -> list[str] | None:
    """Normalize a tool's optional host parameter. Returns None for 'use the
    default set', tolerating LLM filler words like 'all' mixed in."""
    parts = [
        host.strip()
        for host in (value or "").split(",")
        if host.strip() and host.strip().lower() not in _ALL_HOSTS_WORDS
    ]
    return parts or None


def remote_argv(host: str, args: list[str]) -> list[str]:
    """ssh argv that runs `args` on `host`. Each arg is quoted for the remote
    login shell, so things like docker's '{{json .}}' template survive it."""
    command = " ".join(shlex.quote(arg) for arg in args)
    return SSH_BASE_ARGS + [host, command]


def _run(argv: list[str], timeout: int) -> str:
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        stderr = (proc.stderr or "").strip().splitlines()
        detail = stderr[-1] if stderr else f"exit code {proc.returncode}"
        raise RuntimeError(detail)
    return proc.stdout


def run_local(args: list[str], timeout: int = _DEFAULT_TIMEOUT_S) -> str:
    """Run a fixed command on this host; raises RuntimeError on failure."""
    return _run(args, timeout)


def run_remote(host: str, args: list[str], timeout: int = _DEFAULT_TIMEOUT_S) -> str:
    """Run a fixed command on `host` over SSH; raises RuntimeError on failure."""
    return _run(remote_argv(host, args), timeout)


def run_on_hosts(
    hosts: list[str], args: list[str], timeout: int = _DEFAULT_TIMEOUT_S
) -> dict[str, str]:
    """Run `args` on every host. A down host never fails the report: its entry
    becomes '<host>: unreachable (<why>)' instead of raising."""
    results = {}
    for host in hosts:
        try:
            if host == "local":
                results[host] = run_local(args, timeout)
            else:
                results[host] = run_remote(host, args, timeout)
        except Exception as exc:
            logger.warning("remote.run_on_hosts: host %s failed: %s", host, exc)
            results[host] = f"unreachable ({exc})"
    return results


def cached(key: str, ttl: int, produce) -> str:
    """Redis-backed memoization that degrades to 'no cache' when redis is
    unavailable, so tool calls still work without it."""
    try:
        hit = redis_client.get(key)
        if hit is not None:
            return hit
    except Exception:
        logger.warning("remote.cached: cache read failed for %s", key)
    value = produce()
    try:
        redis_client.set(key, value, ex=ttl)
    except Exception:
        logger.warning("remote.cached: cache write failed for %s", key)
    return value
