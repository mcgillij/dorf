#!/usr/bin/env python3
"""Check the pet API from a machine connected to the tailnet."""

import argparse
import getpass
import http.client
import json
import os
import socket
import ssl
import sys
from urllib.parse import SplitResult, urlsplit


def endpoint(url: str) -> SplitResult:
    url = url.strip()
    error = "Enter the full HTTPS server URL without credentials, a query, or a fragment."
    try:
        target = urlsplit(url)
        port = target.port
    except ValueError as exc:
        raise argparse.ArgumentTypeError(error) from exc
    if (
        target.scheme != "https"
        or not target.hostname
        or target.username is not None
        or port == 0
        or "?" in url
        or "#" in url
        or any(char.isspace() or ord(char) < 32 for char in url)
    ):
        raise argparse.ArgumentTypeError(error)
    return target


def check(target: SplitResult, token: str) -> tuple[bool, str]:
    connection = http.client.HTTPSConnection(target.hostname, target.port, timeout=5)
    try:
        path = target.path.rstrip("/") + "/api/pet/status"
        connection.request("GET", path, headers={"X-Dorf-Token": token})
        response = connection.getresponse()
        status = response.status
        payload = response.read(4097) if status in (200, 503) else b""
    except ssl.SSLCertVerificationError:
        return False, "HTTPS certificate verification failed. Check the Serve URL and certificate."
    except socket.gaierror:
        return False, "The hostname could not be resolved. Check the Serve URL and tailnet DNS."
    except TimeoutError:
        return False, "The request timed out. Check tailnet access and the API behind Serve."
    except (OSError, http.client.HTTPException, UnicodeError):
        return False, "Could not complete the HTTPS request. Check the Serve listener and API."
    finally:
        connection.close()

    if status in (401, 403):
        return False, "Access denied. Check the pet API token and tailnet access policy."
    if 300 <= status < 400:
        return False, "The readiness endpoint redirected. Use the final HTTPS URL printed by Serve."
    if status == 404:
        return False, "The readiness endpoint is missing. Check the Serve target and API version."
    if status in (502, 504):
        return False, f"HTTP {status}. Check that Serve can reach the pet API."

    result = {}
    if payload and len(payload) <= 4096:
        try:
            data = json.loads(payload)
        except (ValueError, RecursionError):
            pass
        else:
            if isinstance(data, dict):
                result = data

    if status == 200 and result.get("status") == "ok":
        return True, "HTTPS verified, API token accepted, and Redis reachable."
    if status == 200:
        return False, "The server returned an unexpected readiness response. Check the Serve target."
    if status == 503:
        detail = result.get("detail")
        if detail == "The server has no pet API token configured":
            return False, "The API has no pet token configured. Check DORF_API_TOKEN on the server."
        if detail == "The request queue is unavailable":
            return False, "The API could not reach Redis. Check its queue connection."
    return False, f"The readiness endpoint returned HTTP {status}. Check the pet API logs."


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url", type=endpoint, help="the HTTPS server URL printed by Tailscale Serve")
    args = parser.parse_args()
    token = os.environ.get("DORF_API_TOKEN", "").strip()
    if not token and sys.stdin.isatty():
        try:
            token = getpass.getpass("Pet API token: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nToken entry cancelled.", file=sys.stderr)
            return 1
    if not token or any(not "!" <= char <= "~" for char in token):
        parser.error("Enter a valid pet API token or set DORF_API_TOKEN in the environment.")

    ok, message = check(args.url, token)
    print(message, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
