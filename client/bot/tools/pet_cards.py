"""Measured results for the phone's built-in checks."""

import asyncio
import time
from http.client import HTTPException
from urllib.parse import urlsplit

from bot.config import SERVICE_URLS
from bot.contract import PET_CHECKS as CONTRACT_PET_CHECKS
from bot.tools import remote
from bot.tools.gpu_status import gpu_measurements
from bot.tools.service_health import probe_services


async def service_health():
    rows = []
    measurements = await probe_services(list(SERVICE_URLS)) if SERVICE_URLS else []
    for index, (url, detail) in enumerate(measurements, 1):
        try:
            parts = urlsplit(url)
            label = parts.netloc.rsplit("@", 1)[-1] + parts.path.rstrip("/") if parts.hostname else ""
        except ValueError:
            label = ""
        if not label:
            label, detail = f"Configured service {index}", "FAIL (invalid service URL)"
        rows.append({"label": label, "detail": detail, "attention": detail.startswith("FAIL")})
    if not SERVICE_URLS:
        from scripts.check_stack import api_ready, whisper_ready

        def check_local(label, probe):
            started = time.monotonic()
            try:
                ok = probe()
                detail = f"Ready ({round((time.monotonic() - started) * 1000)} ms)" if ok else "Readiness check failed"
            except (OSError, ValueError, HTTPException) as exc:
                ok, detail = False, f"Readiness check failed ({type(exc).__name__})"
            return {"label": label, "detail": detail, "attention": not ok}

        rows = list(await asyncio.gather(
            asyncio.to_thread(check_local, "Dorf API and Redis", api_ready),
            asyncio.to_thread(check_local, "Whisper HTTP", whisper_ready),
        ))
    rows.sort(key=lambda row: not row["attention"])
    failures = sum(row["attention"] for row in rows)
    if failures:
        summary = "1 service needs attention." if failures == 1 else f"{failures} services need attention."
    else:
        summary = f"All {len(rows)} services responded successfully." if len(rows) > 1 else "The service responded successfully."
    return summary, {"kind": "services", "checked_at": int(time.time()), "rows": rows}


async def gpu_load():
    hosts = remote.resolve_hosts()
    readings = await asyncio.to_thread(remote.map_hosts, hosts, gpu_measurements, lambda host, exc: [])
    rows = []
    for host, devices in zip(hosts, readings):
        for device in devices:
            rows.append({"label": host, "detail": device, "attention": False})
        if not devices:
            rows.append({"label": host, "detail": "No GPU reading available", "attention": True})
    rows.sort(key=lambda row: not row["attention"])
    count = sum(map(len, readings))
    summary = f"Readings from {count} GPUs." if count != 1 else "Reading from one GPU."
    return summary, {"kind": "gpu", "checked_at": int(time.time()), "rows": rows}


_CHECK_FUNCTIONS = {
    "service health": service_health,
    "gpu load": gpu_load,
}
CHECKS = {
    check["id"]: (check["stage"], _CHECK_FUNCTIONS[check["id"]])
    for check in CONTRACT_PET_CHECKS
}
