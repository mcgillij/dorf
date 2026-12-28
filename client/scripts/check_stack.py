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

from bot.contract import CONTRACT

try:
    from .manage_stack import checkout_app_pids
except ImportError:
    from manage_stack import checkout_app_pids

CLIENT_DIR = Path(__file__).resolve().parents[1]
TIMEOUT_S = 2
API_HEALTH_URL = "http://127.0.0.1:8100/api/health"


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


def fetch_api_health(timeout=TIMEOUT_S) -> dict:
    with urlopen(API_HEALTH_URL, timeout=timeout) as response:
        data = json.load(response)
        status = getattr(response, "status", 200)
        if not (200 <= status < 300) or not isinstance(data, dict):
            raise ValueError("Invalid API health response")
        return data


def _health_ready(data: dict) -> bool:
    return isinstance(data, dict) and data.get("redis") is True


def _workers_health_ready(data: dict) -> bool:
    components = data.get("components")
    if not isinstance(components, dict):
        return True
    workers = components.get("workers")
    if not isinstance(workers, dict):
        return True
    queues = workers.get("queues")
    if not isinstance(queues, dict):
        return False
    required = CONTRACT["health"]["required_workers"]
    return workers.get("ok") is not False and all(
        isinstance(queues.get(queue), dict) and queues[queue].get("ready")
        for queue in required
    )


def api_ready(timeout=TIMEOUT_S) -> bool:
    return _health_ready(fetch_api_health(timeout=timeout))


def stack_ready(timeout=TIMEOUT_S) -> bool:
    health = fetch_api_health(timeout=timeout)
    return _health_ready(health) and _workers_health_ready(health)


def _health_rows(health: dict) -> list[tuple[str, bool | None, str]]:
    """Translate deep API health components into status rows.

    Optional components return ``None`` so they are shown as SKIP and do not
    fail a stack that has not configured TTS, Whisper, a model, or heartbeats.
    """
    components = health.get("components")
    if not isinstance(components, dict):
        return []
    rows: list[tuple[str, bool | None, str]] = []

    workers = components.get("workers")
    if isinstance(workers, dict):
        states = workers.get("queues") if isinstance(workers.get("queues"), dict) else {}
        required = CONTRACT["health"]["required_workers"]
        parts = []
        for queue in required:
            state = states.get(queue) if isinstance(states.get(queue), dict) else {}
            if state.get("ready"):
                age = state.get("age_seconds")
                suffix = f" age {age:g}s" if isinstance(age, (int, float)) else ""
                parts.append(f"{queue}=ready{suffix}")
            else:
                parts.append(f"{queue}=missing")
        for queue in CONTRACT["health"]["worker_queues"]:
            if queue in required:
                continue
            state = states.get(queue) if isinstance(states.get(queue), dict) else {}
            if state.get("ready"):
                parts.append(f"{queue}=ready")
        ready = workers.get("ok") is not False and all(
            isinstance(states.get(queue), dict) and states[queue].get("ready")
            for queue in required
        )
        rows.append(("API workers", ready, ", ".join(parts)))

    queues = components.get("queues")
    if isinstance(queues, dict):
        items = queues.get("items") if isinstance(queues.get("items"), dict) else {}
        core = [
            CONTRACT["queue_sources"]["discord"],
            CONTRACT["queue_sources"]["android"],
            CONTRACT["queue_sources"]["desktop"],
            CONTRACT["queue_sources"]["quick"],
            CONTRACT["queues"]["pet_tts"],
        ]
        parts = []
        for queue in core:
            state = items.get(queue) if isinstance(items.get(queue), dict) else {}
            depth = state.get("depth", 0)
            limit = state.get("limit")
            parts.append(f"{queue} {depth}/{limit}" if limit is not None else f"{queue} {depth}")
        for queue, state in items.items():
            if queue in core or not isinstance(state, dict) or not state.get("depth"):
                continue
            limit = state.get("limit")
            depth = state["depth"]
            parts.append(f"{queue} {depth}/{limit}" if limit is not None else f"{queue} {depth}")
        ready = queues.get("ok") is not False
        rows.append(("API queues", ready, ", ".join(parts)))

    dead_letters = components.get("dead_letters")
    if isinstance(dead_letters, dict):
        counts = dead_letters.get("counts") if isinstance(dead_letters.get("counts"), dict) else {}
        total = dead_letters.get("total")
        if not isinstance(total, int):
            total = sum(value for value in counts.values() if isinstance(value, int))
        ready = dead_letters.get("ok") is not False and total == 0
        if total:
            detail = ", ".join(
                f"{queue}={count}" for queue, count in counts.items() if count
            )
        else:
            detail = "none"
        rows.append(("API dead letters", ready, detail))

    tts = components.get("tts")
    if isinstance(tts, dict):
        providers = tts.get("providers") if isinstance(tts.get("providers"), dict) else {}
        reported = {
            name: state
            for name, state in providers.items()
            if isinstance(state, dict) and state.get("status") in ("ok", "error")
        }
        if reported:
            ready = tts.get("ok") is not False and all(
                state.get("status") == "ok" for state in reported.values()
            )
            detail = ", ".join(
                f"{name}={state.get('status')}" for name, state in reported.items()
            )
            rows.append(("API TTS", ready, detail))
        else:
            rows.append(("API TTS", None, "not reported"))

    model = components.get("model")
    if isinstance(model, dict):
        status = model.get("status")
        if status == "unconfigured":
            rows.append(("API model", None, "not configured"))
        elif status not in (None, "unknown"):
            rows.append(("API model", model.get("ok") is True, str(status)))

    discord = components.get("discord")
    if isinstance(discord, dict):
        bots = discord.get("bots") if isinstance(discord.get("bots"), dict) else {}
        present = [
            name
            for name, state in bots.items()
            if isinstance(state, dict) and state.get("present")
        ]
        if present:
            rows.append(("Discord heartbeat", discord.get("ok") is not False, ", ".join(present)))
        else:
            rows.append(("Discord heartbeat", None, "not reported"))

    return rows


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
            for probe in (stack_ready, whisper_ready):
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
    health = None
    try:
        health = fetch_api_health()
    except (OSError, ValueError, HTTPException):
        health = None
    api_check = (lambda: _health_ready(health)) if health is not None else api_ready
    checks = (
        ("Redis", redis_ready),
        ("Whisper HTTP", whisper_ready),
        ("Whisper model (just model)", (CLIENT_DIR / "models/ggml-base.en.bin").is_file),
        ("Discord bot", lambda: bool(apps["bot"])),
        ("Whisper worker", lambda: bool(apps["worker"])),
        ("Pet API process", lambda: bool(apps["api"])),
        ("Pet API and Redis", api_check),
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
    if health is not None:
        for name, ready, detail in _health_rows(health):
            label = "OK" if ready is True else "FAIL" if ready is False else "SKIP"
            suffix = f" ({detail})" if detail else ""
            print(f"{name:<28} {label}{suffix}")
            if ready is not None:
                all_ready = all_ready and ready
    return 0 if all_ready else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ready", type=float, metavar="SECONDS", help="wait only for HTTP endpoints")
    raise SystemExit(main(parser.parse_args().ready))
