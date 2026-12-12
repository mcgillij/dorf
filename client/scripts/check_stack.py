"""Check the local DORF stack and return a failing exit status if it is unhealthy."""

import argparse
import json
import math
import os
import signal
import sys
import time
from http.client import HTTPException
from pathlib import Path
from urllib.parse import urljoin
from urllib.request import urlopen

import redis
from dotenv import load_dotenv
from redis.backoff import NoBackoff
from redis.retry import Retry

from .manage_stack import checkout_app_pids

CLIENT_DIR = Path(__file__).resolve().parents[1]
TIMEOUT_S = 2


def redis_ready() -> bool:
    with redis.Redis(
        host=os.getenv("REDIS_HOST", "localhost"),
        port=int(os.getenv("REDIS_PORT", 6379)),
        db=int(os.getenv("REDIS_DB", 0)),
        password=os.getenv("REDIS_PASSWORD") or None,
        socket_connect_timeout=TIMEOUT_S,
        socket_timeout=TIMEOUT_S,
        retry=Retry(NoBackoff(), 0),
    ) as client:
        return bool(client.ping())


def whisper_ready(timeout=TIMEOUT_S) -> bool:
    inference_url = os.getenv("WHISPER_URL", "http://127.0.0.1:9191/inference")
    with urlopen(urljoin(inference_url, "."), timeout=timeout) as response:
        return 200 <= response.status < 300


def api_ready(timeout=TIMEOUT_S) -> bool:
    with urlopen("http://127.0.0.1:8100/api/health", timeout=timeout) as response:
        data = json.load(response)
        return 200 <= response.status < 300 and isinstance(data, dict) and data.get("redis") is True


def wait_ready(timeout: float) -> bool:
    """Bound the whole CLI wait, including DNS and slow HTTP response bodies."""
    if not math.isfinite(timeout) or timeout <= 0:
        return False
    deadline = time.monotonic() + timeout

    def expired(*_):
        raise TimeoutError

    previous = signal.signal(signal.SIGALRM, expired)
    try:
        signal.setitimer(signal.ITIMER_REAL, timeout)
        while time.monotonic() < deadline:
            for probe in (api_ready, whisper_ready):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                try:
                    if not probe(timeout=min(TIMEOUT_S, remaining)):
                        break
                except (OSError, ValueError, HTTPException):
                    break
            else:
                return time.monotonic() < deadline
            time.sleep(max(0, min(1, deadline - time.monotonic())))
    except TimeoutError:
        return False
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
    return False


def main(ready_timeout=None) -> int:
    load_dotenv(CLIENT_DIR / ".env")
    if ready_timeout is not None:
        if wait_ready(ready_timeout):
            return 0
        print(f"Stack endpoints not ready within {ready_timeout:g}s", file=sys.stderr)
        return 1
    apps = checkout_app_pids(CLIENT_DIR)
    checks = (
        ("Redis", redis_ready),
        ("Whisper HTTP", whisper_ready),
        ("Whisper model (just model)", (CLIENT_DIR / "models/ggml-base.en.bin").is_file),
        ("Discord bot", lambda: bool(apps["bot"])),
        ("Whisper worker", lambda: bool(apps["worker"])),
        ("Pet API process", lambda: bool(apps["api"])),
        ("Pet API and Redis", api_ready),
    )
    all_ready = True
    for name, check in checks:
        detail = ""
        try:
            ready = check()
        except (OSError, ValueError, HTTPException, redis.RedisError) as error:
            ready = False
            detail = f" ({type(error).__name__})"
        print(f"{name:<28} {'OK' if ready else 'FAIL'}{detail}")
        all_ready = all_ready and ready
    return 0 if all_ready else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ready", type=float, metavar="SECONDS", help="wait only for HTTP endpoints")
    raise SystemExit(main(parser.parse_args().ready))
