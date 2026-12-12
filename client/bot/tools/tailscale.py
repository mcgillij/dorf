"""Tailscale status tool: lists the devices on the tailnet and which are
offline. `tailscale status` is read-only and inherently tailnet-wide, so it
only ever runs on the local host."""

import logging

from bot.config import TAILSCALE_CACHE_TTL
from bot.tools import remote

logger = logging.getLogger(__name__)

TS_STATUS_ARGS = ["tailscale", "status"]


def get_tailscale_status() -> str:
    """Get the status of the devices on the tailscale network: which peers are online and which are offline."""
    def produce() -> str:
        try:
            output = remote.run_local(TS_STATUS_ARGS)
        except Exception as exc:
            logger.warning("tailscale_status.failed error=%s", type(exc).__name__)
            return f"tailscale status failed: {exc}"
        peers = [line for line in output.splitlines() if line.strip()]
        offline = sum(1 for line in peers if "offline" in line)
        online = len(peers) - offline
        return f"Tailscale: {online} of {len(peers)} devices online\n{output.strip()}"

    return remote.cached("tailscale_status:cache", TAILSCALE_CACHE_TTL, produce)
