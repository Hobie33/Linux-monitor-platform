
"""Measure paired wake-to-run evidence with an identical target-filtered perf baseline."""
import argparse
import asyncio
import json
import math
import os
import re
import statistics
import subprocess
import sys
import time
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path

from benchmark_windows import LINE, child, stop

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
MATCH_NS = 100_000
MIN_DELAY_NS = 2_000_000


def command(perf, path, selectors):
    return [perf, "record", "-a", "--clockid", "mono", "--no-buildid",
            "--no-buildid-cache", "-o", str(path), *selectors]


def trace(perf, path):
    output = subprocess.check_output(
        [perf, "script", "-i", str(path), "--ns", "-F", "tid,time,event,trace"],
        text=True,
    )
    for line in output.splitlines():
        match = LINE.match(line)
        if match:
            tid, seconds, fraction, event, fields = match.groups()
            yield int(tid), int(seconds) * 10**9 + int(fraction.ljust(9, "0")), event, fields


def kernel_tid(perf, out, target, cpu):
    path = out / "mapping.data"
    subprocess.run(
        [*command(perf, path, ["-C", str(cpu), "-e", "sched:sched_stat_runtime"]),
         "--", "sleep", "0.3"],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )
    for tid, _, event, fields in trace(perf, path):
        match = re.search(r"\bpid=(\d+)\b", fields)
        if tid == target and event == "sched_stat_runtime" and match:
            return int(match[1])
    raise RuntimeError(f"Could not map Linux TID {target} from perf sched_stat_runtime")


def record_target(perf, path, raw_tid):
    selectors = ["-e", "sched:sched_wakeup", "--filter", f"pid == {raw_tid}",
                 "-e", "sched:sched_switch", "--filter", f"next_pid == {raw_tid}"]
    return subprocess.Popen(command(perf, path, selectors),
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


def perf_points(perf, path, raw_tid):
    pending = None
    points = []
    for _, now, event, fields in trace(perf, path):
        if event == "sched_wakeup" and re.search(rf"\bpid={raw_tid}\b", fields):
            if pending is None:
                pending = now
        elif event == "sched_switch" and re.search(rf"\bnext_pid={raw_tid}\b", fields):
            if pending is not None and now >= pending:
                points.append((now, now - pending))
            pending = None
    return points


def match_points(reference, observed):
    ri = oi = 0
    pairs = []
    while ri < len(reference) and oi < len(observed):
        offset = observed[oi][0] - reference[ri][0]
        if abs(offset) <= MATCH_NS:
            pairs.append((reference[ri], observed[oi]))
            ri += 1
            oi += 1
        elif offset > MATCH_NS:
            ri += 1
        else:
            oi += 1
    return pairs


def p95(values):
    samples = sorted(values)
    return samples[math.ceil(.95 * len(samples)) - 1] if samples else None


@contextmanager
def loaded(module, tid):
    subprocess.run(["insmod", str(module), f"tid={tid}"], check=True)
    try:
        yield
    finally:
        subprocess.run(["rmmod", "linux_monitor_sched"], check=True)


async def wait_stored(store, event_id):
    until = time.monotonic() + 4
    while time.monotonic() < until:
        window = store.evidence_window(event_id)
        if window is not None:
            return window
        await asyncio.sleep(.02)
    raise RuntimeError("Alert evidence window was not stored")


async def snapshots(result, stop_reading):
    from kernel_evidence import read_kernel_snapshot

    seen = None
    while not stop_reading.is_set():
        snapshot = await asyncio.to_thread(read_kernel_snapshot)
        if snapshot is not None and snapshot["updated_ns"] != seen:
            seen = snapshot["updated_ns"]
            result.append((seen, snapshot["last_ns"]))
        await asyncio.sleep(.05)


async def capture(args, cpu):
    import app as monitor

    args.raw.mkdir(parents=True, exist_ok=False)
    monitor.STORE = monitor.EventStore(args.raw / "events.sqlite3")
    monitor.STORE.initialize()
    monitor.FLIGHT_RECORDER = monitor.EvidenceWindow()
    worker = [sys.executable, str(Path(__file__).with_name("benchmark_windows.py")), "--worker", str(cpu)]
    trace_path = args.raw / "filtered.data"
    items = []
    legacy = []
    stop_reading = asyncio.Event()
    with child(worker + ["victim"]) as victim:
        raw_tid = kernel_tid(args.perf, args.raw, victim.pid, cpu)
        with loaded(args.module, victim.pid):
            perf = record_target(args.perf, trace_path, raw_tid)
            recorder = asyncio.create_task(monitor.record_evidence_windows(monitor.FLIGHT_RECORDER))
            polling = asyncio.create_task(snapshots(legacy, stop_reading))
            try:
                await asyncio.sleep(2.3)
                if perf.poll() is not None:
                    stop(perf)
                    raise RuntimeError("Filtered perf ended before the first fault")
                for index in range(args.rounds):
                    if items:
                        prior = items[-1][2]["trigger_ns"]
                        earliest = prior + 2 * monitor.EvidenceWindow.pre_ns
                        await asyncio.sleep(max(0, (earliest - time.monotonic_ns()) / 1e9))
                    with ExitStack() as workers:
                        for _ in range(2 + index % 2):
                            workers.enter_context(child(worker + ["busy"]))
                        fault_start = time.monotonic_ns()
                        await asyncio.sleep((.20, .40, .60)[index % 3])
                        fault_end = time.monotonic_ns()
                    await asyncio.sleep(.15)
                    event_id = uuid.uuid4().hex
                    monitor.publish_local_alert({"id": event_id, "status": "firing",
                                                 "rule": {"metric": "cpu", "comparator": ">"}})
                    window = await wait_stored(monitor.STORE, event_id)
                    if window["capture_at_close"]["source"] != "kernel_ring":
                        raise RuntimeError("Recorder did not use the kernel ring")
                    items.append((fault_start, fault_end, window))
            finally:
                stop_reading.set()
                recorder.cancel()
                await asyncio.gather(recorder, polling, return_exceptions=True)
                stop(perf)

    perf_events = perf_points(args.perf, trace_path, raw_tid)
    reference_total = ring_total = legacy_total = matched_total = matched_legacy = 0
    ref_delays, ring_delays, errors = [], [], []
    fault_reference = fault_ring = fault_legacy = 0
    windows = []
    for start, end, window in items:
        first = window["trigger_ns"] - window["pre_ns"]
        last = window["trigger_ns"] + window["post_ns"]
        reference = [point for point in perf_events if first <= point[0] <= last]
        observed = [(p["updated_ns"], p["last_ns"]) for p in window["samples"] if "seq" in p]
        snapshots_in_window = [point for point in legacy if first <= point[0] <= last]
        ring_pairs = match_points(reference, observed)
        old_pairs = match_points(reference, snapshots_in_window)
        delayed = lambda p: start <= p[0] <= end and p[1] >= MIN_DELAY_NS
        ref_count = sum(delayed(p) for p in reference)
        ring_count = sum(delayed(p) for p, _ in ring_pairs)
        old_count = sum(delayed(p) for p, _ in old_pairs)
        fault_reference += ref_count
        fault_ring += ring_count
        fault_legacy += old_count
        reference_total += len(reference)
        ring_total += len(observed)
        legacy_total += len(snapshots_in_window)
        matched_total += len(ring_pairs)
        matched_legacy += len(old_pairs)
        ref_delays.extend(delay for _, delay in reference)
        ring_delays.extend(delay for _, delay in observed)
        errors.extend(abs(ref[1] - got[1]) for ref, got in ring_pairs)
        windows.append({
            "fault_duration_ns": end - start, "perf_pairs": len(reference),
            "ring_pairs": len(observed), "ring_matched": len(ring_pairs),
            "legacy_matched": len(old_pairs), "perf_fault_delays_ge_2ms": ref_count,
            "ring_fault_delays_matched": ring_count, "legacy_fault_delays_matched": old_count,
            "ring_capacity_truncated": window["capacity_truncated"],
            "ring_window_json_bytes": len(json.dumps(window, separators=(",", ":")).encode()),
            "common_perf_rows_bytes": len(json.dumps(reference, separators=(",", ":")).encode()),
            "common_ring_rows_bytes": len(json.dumps(observed, separators=(",", ":")).encode()),
            "capture_at_close": window["capture_at_close"],
        })
    if not matched_total:
        raise RuntimeError("No matches between perf and the ring")
    return {
        "match_tolerance_ns": MATCH_NS, "reference_pairs": reference_total,
        "ring_pairs": ring_total, "ring_matched": matched_total,
        "legacy_pairs": legacy_total, "legacy_matched": matched_legacy,
        "all_windows_perf_p95_ns": p95(ref_delays), "all_windows_ring_p95_ns": p95(ring_delays),
        "paired_absolute_error_p95_ns": p95(errors), "paired_absolute_error_max_ns": max(errors),
        "perf_fault_delays_ge_2ms": fault_reference, "ring_fault_delays_matched": fault_ring,
        "legacy_fault_delays_matched": fault_legacy, "perf_session_bytes": trace_path.stat().st_size,
        "all_perf_pairs_in_full_session": len(perf_events),
        "ring_windows_json_bytes": sum(w["ring_window_json_bytes"] for w in windows),
        "common_perf_rows_bytes": sum(w["common_perf_rows_bytes"] for w in windows),
        "common_ring_rows_bytes": sum(w["common_ring_rows_bytes"] for w in windows),
        "windows": windows,
    }


async def timed_trial(args, cpu, mode, trial):
    from kernel_evidence import read_kernel_events

    proc = await asyncio.create_subprocess_exec(
        sys.executable, str(Path(__file__).resolve()), "--timed-worker", str(cpu),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
    )
    try:
        if (await proc.stdout.readline()).strip() != b"ready":
            raise RuntimeError("Fixed-work worker did not start")
        with ExitStack() as resources:
            perf = None
            if mode == "ring":
                resources.enter_context(loaded(args.module, proc.pid))
            if mode == "perf":
                # The worker sends its initial-namespace PID via a perf mapping
                # pilot while it is active, before the timed part begins.
                proc.stdin.write(b"pilot\n")
                await proc.stdin.drain()
                raw_pid = await asyncio.to_thread(kernel_tid, args.perf, args.raw, proc.pid, cpu)
                await proc.stdout.readline()
                perf = record_target(args.perf, args.raw / f"overhead-{trial}.data", raw_pid)
                resources.callback(stop, perf)
                await asyncio.sleep(.25)
                if perf.poll() is not None:
                    raise RuntimeError("perf ended before the fixed-work trial")
            controller_start = time.process_time_ns()
            proc.stdin.write(b"go\n")
            await proc.stdin.drain()
            reading = asyncio.create_task(proc.stdout.readline())
            while not reading.done():
                if mode == "ring":
                    await asyncio.to_thread(read_kernel_events)
                await asyncio.wait({reading}, timeout=.05)
            return int(reading.result()), time.process_time_ns() - controller_start
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        await proc.wait()


def fixed_worker(cpu):
    os.sched_setaffinity(0, {cpu})
    print("ready", flush=True)
    action = sys.stdin.readline().strip()
    if action == "pilot":
        until = time.monotonic() + .65
        while time.monotonic() < until:
            time.sleep(.001)
        print("pilot complete", flush=True)
        action = sys.stdin.readline().strip()
    if action != "go":
        return
    start = time.monotonic_ns()
    for _ in range(450):
        time.sleep(.0015)
        sum(value * value for value in range(1400))
    print(time.monotonic_ns() - start, flush=True)


async def run(args):
    affinity = os.sched_getaffinity(0)
    cpu = min(affinity)
    if len(affinity) > 1:
        os.sched_setaffinity(0, affinity - {cpu})
    result = {"kernel": os.uname().release, "cpu": cpu,
              "perf_version": subprocess.check_output([args.perf, "version"], text=True).strip()}
    result["evidence"] = await capture(args, cpu)
    times = {"baseline": [], "ring": [], "perf": []}
    controller_cpu = {mode: [] for mode in times}
    modes = list(times)
    for index in range(args.repeats):
        for mode in modes[index % 3:] + modes[:index % 3]:
            duration, cpu_time = await timed_trial(args, cpu, mode, index)
            times[mode].append(duration)
            controller_cpu[mode].append(cpu_time)
    medians = {mode: statistics.median(values) for mode, values in times.items()}
    result["fixed_work"] = {
        "blocks": 450, "trial_wall_times_ns": times, "median_wall_time_ns": medians,
        "controller_cpu_time_ns": controller_cpu,
        "median_controller_cpu_time_ns": {mode: statistics.median(values)
                                          for mode, values in controller_cpu.items()},
        "median_wall_time_change_pct": {mode: (medians[mode] / medians["baseline"] - 1) * 100
                                        for mode in ("ring", "perf")},
    }
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({**result, "evidence": {k: v for k, v in result["evidence"].items()
                                            if k != "windows"}}, indent=2))


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--timed-worker":
        fixed_worker(int(sys.argv[2]))
        sys.exit(0)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--perf", default="perf")
    parser.add_argument("--module", type=Path, required=True)
    parser.add_argument("--raw", type=Path, required=True, help="New directory for local trace files")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--rounds", type=int, default=12)
    parser.add_argument("--repeats", type=int, default=5)
    args = parser.parse_args()
    if args.rounds < 1 or args.repeats < 1:
        parser.error("--rounds and --repeats must be positive")
    asyncio.run(run(args))
