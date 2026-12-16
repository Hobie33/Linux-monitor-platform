import time
from pathlib import Path


DEVICE = Path("/dev/linux_monitor_sched")
FIELDS = ("tid", "samples", "last_ns", "max_ns", "updated_ns")


def read_kernel_evidence(device=DEVICE):
    try:
        with device.open(encoding="ascii") as source:
            lines = source.read(512).splitlines()
        snapshot = {name: int(value) for name, value in map(str.split, lines)}
        if len(lines) != len(FIELDS) or set(snapshot) != set(FIELDS):
            return None
    except (OSError, ValueError):
        return None

    age_ns = time.monotonic_ns() - snapshot["updated_ns"]
    if (snapshot["tid"] <= 0 or snapshot["samples"] <= 0
            or not 0 <= snapshot["last_ns"] <= snapshot["max_ns"]
            or snapshot["updated_ns"] <= 0 or not 0 <= age_ns <= 5_000_000_000):
        return None

    return {
        "tid": snapshot["tid"],
        "samples": snapshot["samples"],
        "last_ms": round(snapshot["last_ns"] / 1e6, 3),
        "max_ms": round(snapshot["max_ns"] / 1e6, 3),
        "age_sec": round(age_ns / 1e9, 3),
    }
