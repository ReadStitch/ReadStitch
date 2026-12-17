"""Dynamic RAM pressure monitor and backpressure gate for parallel workloads."""
from __future__ import annotations

import ctypes
import os
from dataclasses import dataclass
from typing import Callable


_DEFAULT_RAM_PAUSE_PCT = 82
_DEFAULT_RAM_RESUME_PCT = 75
_DEFAULT_RAM_PAUSE_FREE_MB = 2048   # 2.0 GB
_DEFAULT_RAM_RESUME_FREE_MB = 2560  # 2.5 GB


@dataclass(frozen=True)
class MemoryStatus:
    """Snapshot of physical system memory."""

    memory_load_pct: int
    total_bytes: int
    available_bytes: int


def _read_int_env(name: str, default: int, minimum: int, maximum: int) -> int:
    value = (os.getenv(name) or "").strip()
    if not value:
        return default
    try:
        parsed = int(value)
    except ValueError:
        return default
    return max(minimum, min(parsed, maximum))


def get_memory_status() -> MemoryStatus | None:
    """Return current physical memory status, or None if unavailable."""
    if os.name == "nt":
        try:
            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            status = _MEMORYSTATUSEX()
            status.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return MemoryStatus(
                    memory_load_pct=int(status.dwMemoryLoad),
                    total_bytes=int(status.ullTotalPhys),
                    available_bytes=int(status.ullAvailPhys),
                )
        except Exception:
            return None
        return None

    # Best-effort fallback for Linux (/proc/meminfo)
    try:
        total_kb = 0
        avail_kb = 0
        with open("/proc/meminfo", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemTotal:"):
                    total_kb = int(line.split()[1])
                elif line.startswith("MemAvailable:"):
                    avail_kb = int(line.split()[1])
        if total_kb > 0:
            used_pct = int(round((1.0 - (avail_kb / total_kb)) * 100))
            return MemoryStatus(
                memory_load_pct=max(0, min(100, used_pct)),
                total_bytes=total_kb * 1024,
                available_bytes=avail_kb * 1024,
            )
    except Exception:
        return None
    return None


class MemoryGate:
    """Hysteresis-based RAM backpressure gate.

    When system RAM usage crosses the high watermark (or free RAM falls below
    the low watermark), new task dispatches are paused so in-flight tasks can
    finish and release memory first.

    Anti-deadlock guarantee: when ``in_flight == 0``, ``can_dispatch`` always
    allows a single task to run so processing never stalls indefinitely even
    if external applications are holding RAM above the pause threshold.
    """

    def __init__(
        self,
        *,
        pause_load_pct: int | None = None,
        resume_load_pct: int | None = None,
        pause_min_free_bytes: int | None = None,
        resume_min_free_bytes: int | None = None,
        status_fn: Callable[[], MemoryStatus | None] = get_memory_status,
    ) -> None:
        self.pause_load_pct = (
            pause_load_pct
            if pause_load_pct is not None
            else _read_int_env("ReadStitch_RAM_PAUSE_PCT", _DEFAULT_RAM_PAUSE_PCT, 50, 98)
        )
        default_resume_pct = min(_DEFAULT_RAM_RESUME_PCT, self.pause_load_pct - 5)
        self.resume_load_pct = (
            resume_load_pct
            if resume_load_pct is not None
            else _read_int_env(
                "ReadStitch_RAM_RESUME_PCT",
                default_resume_pct,
                40,
                max(40, self.pause_load_pct - 1),
            )
        )
        if self.resume_load_pct >= self.pause_load_pct:
            self.resume_load_pct = max(40, self.pause_load_pct - 5)

        pause_mb = _read_int_env("ReadStitch_RAM_PAUSE_FREE_MB", _DEFAULT_RAM_PAUSE_FREE_MB, 256, 32768)
        resume_mb = _read_int_env("ReadStitch_RAM_RESUME_FREE_MB", _DEFAULT_RAM_RESUME_FREE_MB, 256, 32768)
        self.pause_min_free_bytes = (
            pause_min_free_bytes if pause_min_free_bytes is not None else pause_mb * 1024 * 1024
        )
        self.resume_min_free_bytes = (
            resume_min_free_bytes
            if resume_min_free_bytes is not None
            else max(resume_mb, pause_mb + 256) * 1024 * 1024
        )
        self._status_fn = status_fn
        self._paused = False
        self._last_status: MemoryStatus | None = None

    @property
    def is_paused(self) -> bool:
        return self._paused

    @property
    def last_status(self) -> MemoryStatus | None:
        return self._last_status

    def check_pressure(self) -> bool:
        """Refresh memory state and return True if RAM is currently under pressure."""
        status = self._status_fn()
        self._last_status = status
        if status is None:
            self._paused = False
            return False

        # Cap absolute free-RAM thresholds proportionally so low-RAM systems
        # (e.g. 4-8 GB) still have a sensible hysteresis band.
        eff_pause_free = min(self.pause_min_free_bytes, int(status.total_bytes * 0.25))
        eff_resume_free = min(self.resume_min_free_bytes, int(status.total_bytes * 0.30))

        if not self._paused:
            if (
                status.memory_load_pct >= self.pause_load_pct
                or status.available_bytes <= eff_pause_free
            ):
                self._paused = True
        else:
            if (
                status.memory_load_pct <= self.resume_load_pct
                and status.available_bytes >= eff_resume_free
            ):
                self._paused = False

        return self._paused

    def can_dispatch(self, in_flight: int, max_workers: int) -> bool:
        """Return True if another task may be dispatched right now."""
        if in_flight >= max_workers:
            return False

        under_pressure = self.check_pressure()
        if not under_pressure:
            return True

        # Under RAM pressure: pause all new dispatches while anything is in flight
        # so active tasks finish and free memory first; allow 1 task when idle to
        # guarantee forward progress (anti-deadlock).
        return in_flight == 0
