"""TLS certificate expiry tool.

Unprivileged by design: checking a certificate is just a TLS handshake on the
target port — exactly what a browser does on every visit — so no root or
special group membership is required. Certificate parsing is delegated to the
system `openssl` binary over stdin (no shell involved, so a hostname coming
from the LLM can never become a command)."""

import logging
import re
import socket
import ssl
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import List

from bot.config import SSL_CACHE_TTL, SSL_HOSTS
from bot.tools import remote

logger = logging.getLogger(__name__)

_CONNECT_TIMEOUT_S = 10
_OPENSSL_TIMEOUT_S = 10


def _fetch_certificate(host: str, port: int) -> bytes:
    context = ssl.create_default_context()
    # We only read the expiry date; we're not deciding trust here.
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    with socket.create_connection((host, port), timeout=_CONNECT_TIMEOUT_S) as sock:
        with context.wrap_socket(sock, server_hostname=host) as tls:
            return tls.getpeercert(binary_form=True)


def _openssl_expiry(pem: str) -> tuple[str, str]:
    """Return (notAfter, subject) via the openssl binary reading stdin."""
    proc = subprocess.run(
        ["openssl", "x509", "-inform", "PEM", "-noout", "-subject", "-enddate"],
        input=pem,
        capture_output=True,
        text=True,
        timeout=_OPENSSL_TIMEOUT_S,
    )
    if proc.returncode != 0:
        raise RuntimeError("openssl could not parse the certificate")
    not_after = ""
    subject = ""
    for line in proc.stdout.splitlines():
        if line.startswith("notAfter="):
            not_after = line.removeprefix("notAfter=").strip()
        elif line.startswith("subject="):
            subject = line.removeprefix("subject=").strip()
    if not not_after:
        raise RuntimeError("no expiry date in certificate")
    return not_after, subject


def _parse_not_after(notafter: str) -> datetime:
    # openssl format: "Jun  1 12:00:00 2026 GMT"
    cleaned = " ".join(notafter.replace(" GMT", "").split())
    return datetime.strptime(cleaned, "%b %d %H:%M:%S %Y").replace(tzinfo=timezone.utc)


def _query_target(target: str) -> str:
    host, _, port_part = target.partition(":")
    port = int(port_part) if port_part else 443
    pem = ssl.DER_cert_to_PEM_cert(_fetch_certificate(host, port))
    notafter, _subject = _openssl_expiry(pem)
    expires = _parse_not_after(notafter)
    days_left = (expires - datetime.now(timezone.utc)).days
    if days_left < 0:
        return f"{target}: EXPIRED {-days_left} days ago (was {expires:%b %d %Y})"
    return f"{target}: {days_left} days left (expires {expires:%b %d %Y})"


def _sort_key(entry: str) -> int:
    """Worst first: expired certs lead (EXPIRED text implies negative days),
    then soonest expiry, and unreachable entries trail the list."""
    match = re.search(r"(\d+) days", entry)
    if not match:
        return 1 << 30  # failures sort last
    days = int(match.group(1))
    return -days if "EXPIRED" in entry else days


def collect_ssl_expiry(targets: List[str]) -> str:
    with ThreadPoolExecutor(max_workers=min(8, max(1, len(targets)))) as pool:
        futures = {target: pool.submit(_query_target, target) for target in targets}
        lines = []
        for target, future in futures.items():
            try:
                lines.append(future.result())
            except Exception as exc:
                logger.warning("ssl_expiry.failed error=%s", type(exc).__name__)
                lines.append(f"{target}: unreachable ({exc})")
    return "\n".join(sorted(lines, key=_sort_key))


def get_ssl_expiry(hosts: str = "") -> str:
    """Get certificate expiry for configured SSL_HOSTS. Pass a configured host or host:port to narrow the check."""
    targets = remote.parse_host_param(hosts) or list(SSL_HOSTS)
    if not targets:
        return "No certificate targets configured. Set SSL_HOSTS in the bot's .env."
    if any(target not in SSL_HOSTS for target in targets):
        return "Choose a certificate target configured in SSL_HOSTS."
    key = f"ssl_expiry:cache:{','.join(targets)}"
    return remote.cached(key, SSL_CACHE_TTL, lambda: collect_ssl_expiry(targets))
