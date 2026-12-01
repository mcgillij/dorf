"""Memory and load tool: RAM, swap, and load average per host. Read-only."""

import logging

from bot.config import MEMORY_CACHE_TTL
from bot.tools import remote

logger = logging.getLogger(__name__)

_MEM_QUERY = "free -b && echo --- && cat /proc/loadavg && echo --- && nproc"
_MEM_ARGS = ["sh", "-c", _MEM_QUERY]


def _gb(num_bytes: float) -> str:
    return f"{num_bytes / 1024**3:.1f} GB"


def _parse(output: str, host: str) -> str:
    sections = output.split("---")
    mem_total = mem_avail = swap_total = swap_free = 0
    load = None
    cores = "?"
    for line in sections[0].splitlines():
        parts = line.split()
        if line.startswith("Mem:") and len(parts) >= 7:
            mem_total, mem_avail = int(parts[1]), int(parts[6])
        elif line.startswith("Swap:") and len(parts) >= 4:
            swap_total, swap_free = int(parts[1]), int(parts[3])
    for line in sections[1].splitlines() if len(sections) > 1 else ():
        try:
            load = float(line.split()[0])
            break
        except (ValueError, IndexError):
            continue
    for line in sections[2].splitlines() if len(sections) > 2 else ():
        if line.strip().isdigit():
            cores = line.strip()
            break
    if not mem_total:
        return f"{host}: no memory data"
    mem_used = mem_total - mem_avail
    pct = 100 * mem_used / mem_total
    summary = f"{host}: mem {_gb(mem_used)}/{_gb(mem_total)} used ({pct:.0f}%)"
    if swap_total:
        summary += f", swap {_gb(swap_total - swap_free)}/{_gb(swap_total)} used"
    if load is not None:
        summary += f", load {load:.2f} on {cores} cores"
    return summary


def collect_memory_load(hosts: list[str]) -> str:
    results = remote.run_on_hosts(hosts, _MEM_ARGS)
    return "\n".join(_parse(output, host) for host, output in results.items())


def get_memory_and_load(hosts: str = "") -> str:
    """Get memory, swap, and CPU load for dorf's server and the remote servers. Optionally pass one host name to only report on that host. Pass hosts='local' for only dorf's own server."""
    targets = remote.resolve_hosts(remote.parse_host_param(hosts))
    key = f"memory_load:cache:{','.join(targets)}"
    return remote.cached(key, MEMORY_CACHE_TTL, lambda: collect_memory_load(targets))
