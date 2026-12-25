
"""Validate alert-linked CPU diagnosis against controlled Linux cgroup workloads."""
import argparse
import asyncio
import contextlib
import json
import os
import statistics
import sys
import time
import uuid
from collections import Counter
from pathlib import Path

from benchmark_sched_ring import child, loaded, wait_stored
from benchmark_stream_cpu import cleanup, group, start_in_group

CASES = {
    "idle": ("inconclusive", False, False, False),
    "quota_without_pressure": ("inconclusive", True, False, False),
    "competition": ("competition", False, True, True),
    "throttling": ("throttling", True, False, True),
    "mixed": ("mixed", True, True, True),
}


def worker(cpu, busy_ms):
    os.sched_setaffinity(0, {cpu})
    os.nice(5)
    print("ready", flush=True)
    while True:
        deadline = time.process_time_ns() + busy_ms * 1_000_000
        while time.process_time_ns() < deadline:
            pass
        time.sleep(.006)


async def scenario(args, monitor, store, cpu, name):
    expected, quota, neighbors, busy = CASES[name]
    monitor.FLIGHT_RECORDER = monitor.EvidenceWindow()
    recorder = monitor.FLIGHT_RECORDER
    event = uuid.uuid4().hex
    with group() as cgroup, contextlib.ExitStack() as resources:
        if quota:
            (cgroup / "cpu.max").write_text("25000 100000")
        victim = start_in_group(cgroup, sys.executable, str(Path(__file__).resolve()),
                                "--worker", str(cpu), str(5 if busy else 1))
        resources.callback(cleanup, victim)
        if victim.stdout.readline().strip() != "ready":
            raise RuntimeError("Target worker did not start")
        resources.enter_context(loaded(args.module, victim.pid))
        collection = asyncio.create_task(monitor.record_evidence_windows(recorder))
        external_task = None
        external_result = None
        with contextlib.ExitStack() as rivals:
            try:
                await asyncio.sleep(1.1)
                if neighbors:
                    neighbor = [sys.executable, str(Path(__file__).with_name("benchmark_windows.py")),
                                "--worker", str(cpu), "busy"]
                    for _ in range(2):
                        rivals.enter_context(child(neighbor))
                await asyncio.sleep(1.1)
                monitor.publish_local_alert({"id": event, "status": "firing",
                                             "rule": {"metric": "cpu", "comparator": ">"}})
                if external := getattr(args, "external_audit", None):
                    trigger = recorder.pending[event]["trigger_ns"]
                    external_task = asyncio.create_task(external(recorder, event, trigger))
                observed = await wait_stored(store, event)
                if external_task is not None:
                    external_result = await external_task
            finally:
                if external_task is not None and not external_task.done():
                    external_task.cancel()
                    await asyncio.gather(external_task, return_exceptions=True)
                collection.cancel()
                await asyncio.gather(collection, return_exceptions=True)

    diagnosis = monitor.api_evidence_window(event)["cpu_diagnosis"]
    ready_after_ms = (store.ready_at[event] - observed["trigger_ns"] - observed["post_ns"]) / 1e6
    peak_only = "competition" if diagnosis["wake_peak_ns"] >= 2_000_000 else "inconclusive"
    return {"scenario": name, "expected": expected, "predicted": diagnosis["label"],
            "wakeup_peak_only": peak_only,
            "diagnosis": diagnosis, "capture_quality": observed["capture_at_close"],
            "event_id": event, "diagnosis_ready_after_window_ms": ready_after_ms,
            **({"external": external_result} if external_result else {})}


async def run(args):
    import app as monitor

    available = os.sched_getaffinity(0)
    cpu = max(available)
    if len(available) > 1:
        os.sched_setaffinity(0, available - {cpu})
    args.database.parent.mkdir(parents=True, exist_ok=True)
    class TimedStore(monitor.EventStore):
        def __init__(self, path):
            super().__init__(path)
            self.ready_at = {}

        def save_evidence_window(self, event, window):
            super().save_evidence_window(event, window)
            self.ready_at[event] = time.monotonic_ns()

    store = TimedStore(args.database)
    store.initialize()
    monitor.STORE = store
    results = []
    for index in range(args.repeats):
        cases = tuple(CASES)
        start = index % len(cases)
        for case in cases[start:] + cases[:start]:
            result = await scenario(args, monitor, store, cpu, case)
            results.append(result)
            print(json.dumps({"scenario": case, "expected": result["expected"],
                              "predicted": result["predicted"], "reason": result["diagnosis"]["reason"],
                              "coverage": result["diagnosis"].get("coverage_pct"),
                              "throttled": result["diagnosis"].get("nr_throttled_delta"),
                              "psi_usec": result["diagnosis"].get("cpu_psi_some_usec_delta"),
                              "contention_ms": result["diagnosis"].get("contention_signal_ms"),
                              "peak_ms": result["diagnosis"]["wake_peak_ns"] / 1e6}), flush=True)
    summary = Counter((row["expected"], row["predicted"]) for row in results)
    report = {
        "kernel": os.uname().release, "cpu": cpu,
        "summary": [{"expected": e, "predicted": p, "count": n}
                    for (e, p), n in sorted(summary.items())],
        "correct": sum(row["expected"] == row["predicted"] for row in results),
        "peak_only_correct": sum(row["expected"] == row["wakeup_peak_only"] for row in results),
        "rounds": len(results),
        "coverage_median_pct": statistics.median(row["diagnosis"].get("coverage_pct", 0)
                                                 for row in results),
        "results": results,
    }
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--worker":
        worker(int(sys.argv[2]), int(sys.argv[3]))
        sys.exit(0)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--module", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--repeats", default=3, type=int)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("Provide at least one repetition")
    asyncio.run(run(args))
