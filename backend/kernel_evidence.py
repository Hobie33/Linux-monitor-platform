import time
from pathlib import Path


DEVICE = Path("/dev/linux_monitor_sched")
FIELDS = ("tid", "samples", "last_ns", "max_ns", "updated_ns")


def read_kernel_snapshot(device=DEVICE):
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

    return snapshot


def read_kernel_evidence(device=DEVICE):
    snapshot = read_kernel_snapshot(device)
    if snapshot is None:
        return None
    return {
        "tid": snapshot["tid"],
        "samples": snapshot["samples"],
        "last_ms": round(snapshot["last_ns"] / 1e6, 3),
        "max_ms": round(snapshot["max_ns"] / 1e6, 3),
        "age_sec": round((time.monotonic_ns() - snapshot["updated_ns"]) / 1e9, 3),
    }

EVENT_DEVICE = Path("/dev/linux_monitor_sched_events")
EVENT_CAPACITY = 256
EVENT_LIMIT = EVENT_CAPACITY * 64 + 96


def read_kernel_events(device=EVENT_DEVICE):
    try:
        with device.open(encoding="ascii") as source:
            data = source.read(EVENT_LIMIT + 1)
        if len(data) > EVENT_LIMIT or not data.endswith("\n"):
            return None
        header, *lines = data.splitlines()
        version, *fields = header.split()
        tid, generation_ns, overwritten, count = map(int, fields)
        if (version != "v1" or tid <= 0 or generation_ns <= 0
                or overwritten < 0 or count != len(lines) or count > EVENT_CAPACITY):
            return None
        rows = []
        previous_ns = generation_ns
        for index, line in enumerate(lines, start=overwritten + 1):
            seq, updated_ns, wait_ns = map(int, line.split())
            if seq != index or updated_ns < previous_ns or not 0 <= wait_ns <= updated_ns - generation_ns:
                return None
            rows.append((seq, updated_ns, wait_ns))
            previous_ns = updated_ns
    except (OSError, ValueError):
        return None
    return {"tid": tid, "generation_ns": generation_ns, "overwritten": overwritten, "rows": rows}


def read_flight_source():
    batch = read_kernel_events()
    return (batch, None) if batch is not None else (None, read_kernel_snapshot())
