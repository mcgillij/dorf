"""Failed-services tool: systemd units in a failed state per host, plus the
last few error-level journal lines for context. Read-only.

Note: journalctl as a non-root user only sees journals the user is a member of
the systemd-journal group for; the failed-unit list itself needs nothing."""

import logging

from bot.config import FAILED_SERVICES_CACHE_TTL
from bot.tools import remote

logger = logging.getLogger(__name__)

# list-units first (never needs privileges), then a few error lines.
FAILED_QUERY = (
    "systemctl list-units --state=failed --no-legend --plain; echo ---; "
    "journalctl -p 3 -n 3 --no-pager -q 2>/dev/null"
)
FAILED_ARGS = ["sh", "-c", FAILED_QUERY]


def _parse(output: str, host: str) -> str:
    sections = output.split("---")
    failed = [line.strip() for line in sections[0].splitlines() if line.strip()]
    if not failed:
        return f"{host}: no failed services"
    lines = [f"{host}: {len(failed)} failed unit(s)"]
    lines.extend(f"  {unit}" for unit in failed)
    if len(sections) > 1:
        journal = [line.rstrip() for line in sections[1].splitlines() if line.strip()]
        if journal:
            lines.append("  recent errors:")
            lines.extend(f"    {line}" for line in journal)
    return "\n".join(lines)


def collect_failed_services(hosts: list[str]) -> str:
    results = remote.run_on_hosts(hosts, FAILED_ARGS)
    return "\n".join(_parse(output, host) for host, output in results.items())


def get_failed_services(hosts: str = "") -> str:
    """Get any failed systemd services on dorf's server and the remote servers, with recent error log lines. Optionally pass one host name to only report on that host. Pass hosts='local' for only dorf's own server."""
    targets = remote.resolve_hosts(remote.parse_host_param(hosts))
    key = f"failed_services:cache:{','.join(targets)}"
    return remote.cached(key, FAILED_SERVICES_CACHE_TTL, lambda: collect_failed_services(targets))
