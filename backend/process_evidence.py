import math
import time
from dataclasses import dataclass

import psutil

from event_store import utc_now


@dataclass(frozen=True)
class ProcessCPU:
    pid: int
    started_at: float
    name: str
    cpu_seconds: float


def read_process_cpu():
    readings = []
    for pid in psutil.pids():
        try:
            process = psutil.Process(pid)
            with process.oneshot():
                started_at = process.create_time()
                cpu = process.cpu_times()
                name = process.name()
            if process.is_running():
                readings.append(ProcessCPU(pid, started_at, name, cpu.user + cpu.system))
        except (psutil.Error, OSError):
            # Processes can exit or be inaccessible while being sampled.
            continue
    return readings


def compare_process_cpu(before, after, seconds, logical_cpus, limit):
    previous = {(p.pid, p.started_at): p.cpu_seconds for p in before}
    candidates = []
    matched = 0
    for current in after:
        baseline = previous.get((current.pid, current.started_at))
        if baseline is None:
            continue
        delta = current.cpu_seconds - baseline
        if not math.isfinite(delta) or delta < 0:
            continue
        matched += 1
        if delta:
            core_percent = 100 * delta / seconds
            candidates.append({
                "pid": current.pid,
                "name": current.name,
                "cpu_seconds": round(delta, 3),
                "single_core_percent": round(core_percent, 1),
                "host_capacity_percent": round(core_percent / logical_cpus, 1),
            })
    candidates.sort(key=lambda row: (-row["single_core_percent"], row["pid"]))
    return matched, candidates[:limit]


class ProcessEvidence:
    def __init__(self, interval=2.0, limit=5, read=read_process_cpu):
        self.interval = interval
        self.limit = limit
        self.read = read
        self.previous = None
        self.latest = None
        self.next_sample_at = 0.0
        self.logical_cpus = psutil.cpu_count() or 1

    def sample(self):
        now = time.monotonic()
        if now < self.next_sample_at:
            return
        self.next_sample_at = now + self.interval
        try:
            current = self.read()
        except (psutil.Error, OSError):
            # A failed collection cannot supply a baseline for the next window.
            self.previous = self.latest = None
            return
        previous = self.previous
        self.previous = (now, current)
        if previous is None:
            self.latest = None
            return
        seconds = now - previous[0]
        if not 0 < seconds <= 3 * self.interval:
            self.latest = None
            return
        matched, entries = compare_process_cpu(
            previous[1], current, seconds, self.logical_cpus, self.limit,
        )
        self.latest = (
            (now, {
                "window_sec": round(seconds, 2),
                "captured_at": utc_now(),
                "logical_cpus": self.logical_cpus,
                "matched_processes": matched,
                "observed_processes": len(current),
                "processes": entries,
            }) if matched else None
        )

    def for_alert(self):
        latest = self.latest
        if latest is None:
            return None
        now, evidence = latest
        age = time.monotonic() - now
        if age > 2 * self.interval:
            return None
        return {**evidence, "age_sec": round(age, 2)}
