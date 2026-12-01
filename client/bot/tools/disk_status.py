"""Disk usage tool: `df -h` on the local host plus SSH-configured remote hosts,
with the pseudo-filesystems filtered out. Read-only."""

import logging

from bot.config import DISK_CACHE_TTL
from bot.tools import remote

logger = logging.getLogger(__name__)

# Skip the virtual filesystems so the report only has real storage.
DF_ARGS = [
    "df",
    "-h",
    "-x",
    "tmpfs",
    "-x",
    "devtmpfs",
    "-x",
    "overlay",
    "-x",
    "squashfs",
    "-x",
    "efivarfs",
    "-x",
    "iso9660",
]


def get_disk_usage(hosts: str = "") -> str:
    """Get disk usage (df) for dorf's server and the remote servers. Optionally pass one host name to only report on that host. Pass hosts='local' for only dorf's own server."""
    targets = remote.resolve_hosts(remote.parse_host_param(hosts))
    key = f"disk_status:cache:{','.join(targets)}"

    def produce() -> str:
        results = remote.run_on_hosts(targets, DF_ARGS)
        return "\n\n".join(f"{host}:\n{output.strip()}" for host, output in results.items())

    return remote.cached(key, DISK_CACHE_TTL, produce)
