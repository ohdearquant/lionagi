# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""How loaded the machine running this command is: load average and memory pressure.

Both figures come from the kernel through the calling process itself, so a read
starts no process: ``uptime`` and ``memory_pressure`` would report the same
numbers, and a caller asking whether the machine has room is the caller least
able to afford a child process for every question.

Each figure travels in the availability wrapper of the machine-result contract.
A platform that does not publish one is a different answer from a kernel that
refused the read, and both differ from a level this code does not recognise;
none of them is reported as "normal".
"""

from __future__ import annotations

import ctypes
import os
import sys
from datetime import UTC, datetime
from typing import Any

__all__ = (
    "PRESSURE_LEVELS",
    "REASON_UNRECOGNIZED",
    "REASON_UNSUPPORTED_PLATFORM",
    "host_load",
    "load_average",
    "memory_pressure",
)

REASON_UNSUPPORTED_PLATFORM = "unsupported_platform"
REASON_UNRECOGNIZED = "unrecognized"

# The values darwin's kern.memorystatus_vm_pressure_level takes. They are bit
# values from the kernel's pressure notifications, which is why 3 is not one.
PRESSURE_LEVELS: dict[int, str] = {1: "normal", 2: "warning", 4: "critical"}

_PRESSURE_SYSCTL = "kern.memorystatus_vm_pressure_level"


def _platform() -> str:
    return sys.platform


def _read_sysctl_int(name: str) -> int:
    """Read one integer sysctl by name, in this process.

    Raises OSError with the kernel's errno when the read is refused, and when the
    kernel answers with a size other than an int's, because then the bytes in
    hand are not the number that was asked for.
    """
    libc = ctypes.CDLL(None, use_errno=True)
    sysctlbyname = libc.sysctlbyname
    sysctlbyname.argtypes = (
        ctypes.c_char_p,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_size_t),
        ctypes.c_void_p,
        ctypes.c_size_t,
    )
    sysctlbyname.restype = ctypes.c_int
    value = ctypes.c_int(0)
    size = ctypes.c_size_t(ctypes.sizeof(value))
    if sysctlbyname(name.encode(), ctypes.byref(value), ctypes.byref(size), None, 0) != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))
    if size.value != ctypes.sizeof(value):
        raise OSError(f"answered {size.value} bytes where an int is {ctypes.sizeof(value)}")
    return value.value


def load_average() -> dict[str, Any]:
    """The 1, 5 and 15 minute load averages, in the availability wrapper."""
    from .machine import REASON_UNREADABLE, available, unavailable

    getloadavg = getattr(os, "getloadavg", None)
    if getloadavg is None:
        return unavailable(
            REASON_UNSUPPORTED_PLATFORM, f"this Python publishes no load average on {_platform()}"
        )
    try:
        one, five, fifteen = getloadavg()
    except OSError as exc:
        return unavailable(REASON_UNREADABLE, f"load average: {exc.strerror or exc}")
    return available({"one_minute": one, "five_minutes": five, "fifteen_minutes": fifteen})


def memory_pressure() -> dict[str, Any]:
    """The kernel's memory pressure level, in the availability wrapper.

    Read on darwin only. Free memory and swap are left out on purpose: the
    kernel drains its free list by design and grows swap under pressure, so
    neither says whether the machine has room, and the level is the kernel's own
    answer to that question.
    """
    from .machine import REASON_UNREADABLE, available, unavailable

    platform = _platform()
    if platform != "darwin":
        return unavailable(
            REASON_UNSUPPORTED_PLATFORM,
            f"the memory pressure level is read from the darwin kernel; this is {platform}",
        )
    try:
        raw = _read_sysctl_int(_PRESSURE_SYSCTL)
    except (OSError, AttributeError) as exc:
        # AttributeError: the C library this process loaded has no sysctlbyname.
        reason = getattr(exc, "strerror", None) or exc
        return unavailable(REASON_UNREADABLE, f"{_PRESSURE_SYSCTL}: {reason}")
    level = PRESSURE_LEVELS.get(raw)
    if level is None:
        known = ", ".join(str(value) for value in PRESSURE_LEVELS)
        return unavailable(
            REASON_UNRECOGNIZED, f"{_PRESSURE_SYSCTL} answered {raw}, which is not one of {known}"
        )
    return available({"level": level, "raw": raw})


def host_load() -> dict[str, Any]:
    """Both figures, with when and where they were read.

    ``cpu_count`` is beside the load average because a load of 8 is idle on one
    machine and saturated on another; it is null when the interpreter cannot
    tell.
    """
    return {
        "read_at": datetime.now(UTC).isoformat(),
        "platform": _platform(),
        "cpu_count": os.cpu_count(),
        "load_average": load_average(),
        "memory_pressure": memory_pressure(),
    }
