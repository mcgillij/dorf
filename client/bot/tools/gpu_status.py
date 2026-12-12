"""GPU status tool: utilization, VRAM, and temperature per GPU per host.

Tries nvidia-smi first (clean CSV query interface), falls back to rocm-smi
text parsing. Read-only."""

import logging
import math
import re

from bot.config import GPU_CACHE_TTL
from bot.tools import remote

logger = logging.getLogger(__name__)

NVIDIA_ARGS = [
    "nvidia-smi",
    "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu",
    "--format=csv,noheader",
]
ROCM_ARGS = ["rocm-smi", "--showuse", "--showmemuse", "--showtemp", "--showproductname"]

# rocm-smi prints lines like: "GPU[0]\t: Temperature (Sensor edge) (C): 56.0"
_ROCM_LINE = re.compile(r"GPU\[(\d+)\]\s*:\s*([^:]+):\s*(.+)")
# Field labels carry units and sensor names, so match on substrings, in order
# (used before total, or "vram total" would catch both).
_ROCM_FIELD_RULES = [
    ("gpu use", "util"),
    ("temperature", "temp"),
    ("gpu memory allocated", "vram_pct"),
    ("vram total used", "vram_used"),
    ("vram total memory", "vram_total"),
    ("card series", "name"),
]


def _with_unit(value: str, unit: str) -> str:
    return f"{value}{unit}" if re.fullmatch(r"\d+(?:\.\d+)?", value) else value


def _parse_nvidia(output: str) -> list[str]:
    lines = []
    for line in output.splitlines():
        fields = [f.strip() for f in line.split(",")]
        if len(fields) != 5:
            continue
        name, util, mem_used, mem_total, temp = fields
        lines.append(
            f"{name}: {_with_unit(util, '%')} load, {_with_unit(mem_used, ' MiB')} / "
            f"{_with_unit(mem_total, ' MiB')} VRAM, {_with_unit(temp, '°C')}"
        )
    return lines


def _parse_rocm(output: str) -> list[str]:
    gpus: dict[str, dict[str, str]] = {}
    for line in output.splitlines():
        match = _ROCM_LINE.search(line)
        if not match:
            continue
        index, field, value = match.groups()
        field_lower = field.strip().lower()
        label = next(
            (label for needle, label in _ROCM_FIELD_RULES if needle in field_lower),
            None,
        )
        if label:
            gpus.setdefault(index, {})[label] = value.strip()
    lines = []
    for index, gpu_info in sorted(gpus.items()):
        if "temp" not in gpu_info:
            continue
        if "vram_used" in gpu_info and "vram_total" in gpu_info:
            used_gb = float(gpu_info["vram_used"]) / 1024**3
            total_gb = float(gpu_info["vram_total"]) / 1024**3
            if not (math.isfinite(used_gb) and math.isfinite(total_gb) and 0 <= used_gb <= total_gb):
                raise ValueError("Invalid VRAM measurements")
            vram = f"{used_gb:.1f}/{total_gb:.1f} GiB VRAM"
        else:
            # Some rocm-smi versions only report allocation as a percentage.
            vram = f"VRAM {_with_unit(gpu_info.get('vram_pct', '?'), '%')}"
        name = gpu_info.get("name", "GPU")
        util = gpu_info.get("util", "?")
        lines.append(f"{name} (GPU{index}): {_with_unit(util, '%')} load, {vram}, {_with_unit(gpu_info['temp'], '°C')}")
    return lines


def gpu_measurements(host: str) -> list[str]:
    for args in (NVIDIA_ARGS, ROCM_ARGS):
        try:
            output = (
                remote.run_local(args) if host == "local" else remote.run_remote(host, args)
            )
        except Exception:
            continue
        parsed = _parse_nvidia(output) or _parse_rocm(output)
        if parsed:
            return parsed
    return []


def _query_gpu(host: str) -> str:
    return f"{host}: " + ("; ".join(gpu_measurements(host)) or "no GPU detected")


def collect_gpu_status(hosts: list[str]) -> str:
    readings = remote.map_hosts(hosts, _query_gpu, lambda host, exc: f"{host}: GPU reading unavailable")
    return "\n".join(readings)


def get_gpu_status(hosts: str = "") -> str:
    """Get GPU utilization, VRAM usage, and temperature on dorf's server and the remote servers. Optionally pass one host name to only report on that host. Pass hosts='local' for only dorf's own server."""
    targets = remote.resolve_hosts(remote.parse_host_param(hosts))
    key = f"gpu_status:cache:{','.join(targets)}"
    return remote.cached(key, GPU_CACHE_TTL, lambda: collect_gpu_status(targets))
