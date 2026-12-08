"""Resource telemetry collection (blueprint section 7).

Uses psutil for CPU/RAM/disk/network/power and, when available, pynvml for
NVIDIA GPU metrics. Every optional dependency is feature-detected so the worker
runs on a plain machine with only psutil installed.
"""

from __future__ import annotations

import os
import platform
import socket
import uuid

import psutil

from ..protocol import GPUInfo, OSType, ResourceSnapshot

# --- optional NVIDIA GPU support ------------------------------------------- #
try:  # pragma: no cover - depends on hardware
    import pynvml

    pynvml.nvmlInit()
    _NVML = True
except Exception:  # noqa: BLE001
    _NVML = False


def detect_os() -> OSType:
    system = platform.system().lower()
    if system.startswith("win"):
        return OSType.windows
    if system == "linux":
        return OSType.linux
    if system == "darwin":
        return OSType.macos
    return OSType.any


def derive_node_id(explicit: str = "") -> str:
    if explicit:
        return explicit
    host = socket.gethostname()
    # Stable per-machine suffix from the MAC-derived uuid node.
    suffix = f"{uuid.getnode():012x}"[-6:]
    return f"{host}-{suffix}"


def collect_gpus() -> list[GPUInfo]:
    if not _NVML:
        return []
    gpus: list[GPUInfo] = []
    try:  # pragma: no cover - hardware dependent
        count = pynvml.nvmlDeviceGetCount()
        for i in range(count):
            h = pynvml.nvmlDeviceGetHandleByIndex(i)
            mem = pynvml.nvmlDeviceGetMemoryInfo(h)
            util = pynvml.nvmlDeviceGetUtilizationRates(h)
            name = pynvml.nvmlDeviceGetName(h)
            if isinstance(name, bytes):
                name = name.decode()
            try:
                temp = pynvml.nvmlDeviceGetTemperature(h, pynvml.NVML_TEMPERATURE_GPU)
            except Exception:
                temp = None
            try:
                power = pynvml.nvmlDeviceGetPowerUsage(h) / 1000.0
            except Exception:
                power = None
            gpus.append(
                GPUInfo(
                    index=i,
                    name=name,
                    total_vram_mb=mem.total / (1024 * 1024),
                    free_vram_mb=mem.free / (1024 * 1024),
                    utilization_pct=float(util.gpu),
                    temperature_c=temp,
                    power_w=power,
                )
            )
    except Exception:  # noqa: BLE001
        return []
    return gpus


def _power_state() -> tuple[bool, float | None]:
    """Returns (on_ac_power, battery_percent)."""
    try:
        batt = psutil.sensors_battery()
    except Exception:  # noqa: BLE001
        batt = None
    if batt is None:
        return True, None  # desktop / no battery => treat as AC
    return bool(batt.power_plugged), float(batt.percent)


def collect_snapshot(cpu_interval: float = 0.0) -> ResourceSnapshot:
    vm = psutil.virtual_memory()
    du = psutil.disk_usage(os.path.abspath(os.sep))

    try:
        load1 = psutil.getloadavg()[0]
    except (AttributeError, OSError):
        load1 = None

    on_ac, batt = _power_state()

    return ResourceSnapshot(
        cpu_logical=psutil.cpu_count(logical=True) or 1,
        cpu_physical=psutil.cpu_count(logical=False) or 1,
        cpu_percent=psutil.cpu_percent(interval=cpu_interval),
        load_avg_1m=load1,
        total_ram_mb=vm.total / (1024 * 1024),
        available_ram_mb=vm.available / (1024 * 1024),
        total_disk_mb=du.total / (1024 * 1024),
        free_disk_mb=du.free / (1024 * 1024),
        gpus=collect_gpus(),
        on_ac_power=on_ac,
        battery_percent=batt,
    )
