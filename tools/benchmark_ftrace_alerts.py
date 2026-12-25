
"""Compare alert archives from the Bird ring and an isolated ftrace instance."""
import argparse
import asyncio
import json
import os
import re
import statistics
import sys
import time
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path

from benchmark_sched_ring import (
    child, kernel_tid, loaded, match_points, p95, perf_points, record_target, stop,
    wait_stored,
)

TRACEFS = Path("/sys/kernel/tracing")
EVENT_LINE = re.compile(r"\s(\d+)\.(\d+):\s+(sched_wakeup|sched_switch):\s+(.+)")
NS = 10**9


class Ftrace:
    def __init__(self, path, tid, buffer_kib):
        self.path = path
        self.tid = tid
        self.buffer_kib = buffer_kib

    def write(self, key, value):
        (self.path / key).write_text(value, encoding="ascii")

    def enable(self):
        self.write("tracing_on", "0")
        self.write("trace_clock", "mono")
        self.write("buffer_size_kb", str(self.buffer_kib))
        for event, field in (("sched_wakeup", "pid"), ("sched_switch", "next_pid")):
            self.write(f"events/sched/{event}/filter", f"{field} == {self.tid}")
            self.write(f"events/sched/{event}/enable", "1")
        self.write("tracing_on", "1")

    def export(self):
        # Without CONFIG_TRACER_SNAPSHOT, freeze only this private instance.
        # Re-enable before parsing or saving the copy.
        native = self.path / "snapshot"
        if native.exists():
            self.write("snapshot", "1")
            return native.read_bytes(), "snapshot", 0
        start = time.monotonic_ns()
        self.write("tracing_on", "0")
        try:
            data = (self.path / "trace").read_bytes()
        finally:
            self.write("tracing_on", "1")
        return data, "freeze_read_resume", time.monotonic_ns() - start

    @property
    def buffer_total_kib(self):
        value, *_ = (self.path / "buffer_total_size_kb").read_text().split()
        return int(value)


@contextmanager
def tracing(tid, buffer_kib):
    path = TRACEFS / "instances" / f"bird-compare-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    path.mkdir()
    tracer = Ftrace(path, tid, buffer_kib)
    try:
        tracer.enable()
        yield tracer
    finally:
        path.rmdir()


def ftrace_points(data, target):
    points = []
    pending = None
    for match in EVENT_LINE.finditer(data.decode("ascii", errors="replace")):
        seconds, fraction, event, fields = match.groups()
        now = int(seconds) * NS + int(fraction.ljust(9, "0"))
        if event == "sched_wakeup" and re.search(rf"\bpid={target}\b", fields):
            if pending is None:
                pending = now
        elif event == "sched_switch" and re.search(rf"\bnext_pid={target}\b", fields):
            if pending is not None and now >= pending:
                points.append((now, now - pending))
            pending = None
    return points


def archive_ftrace(tracer, store, event, trigger, pre_ns, post_ns):
    start = time.thread_time_ns()
    contents, mechanism, pause = tracer.export()
    pairs = ftrace_points(contents, tracer.tid)
    window = {
        "trigger_ns": trigger, "pre_ns": pre_ns, "post_ns": post_ns, "complete": True,
        "samples": [{"tid": tracer.tid, "updated_ns": timestamp, "last_ns": delay}
                    for timestamp, delay in pairs
                    if trigger - pre_ns <= timestamp <= trigger + post_ns],
    }
    store.save_evidence_window(event, window)
    return window, {
        "capture_mechanism": mechanism, "raw_trace_export_bytes": len(contents),
        "trace_pause_ns": pause, "archive_thread_cpu_ns": time.thread_time_ns() - start,
    }


def compact_size(value):
    return len(json.dumps(value, separators=(",", ":")).encode())


async def capture(args, cpu):
    import app as monitor
    from event_store import EventStore

    class TimedStore(EventStore):
        def __init__(self, path):
            super().__init__(path)
            self.ready_at = {}

        def save_evidence_window(self, event_id, window):
            super().save_evidence_window(event_id, window)
            self.ready_at[event_id] = time.monotonic_ns()

    bird = TimedStore(args.raw / "bird.sqlite")
    baseline = TimedStore(args.raw / "ftrace.sqlite")
    for store in (bird, baseline):
        store.initialize()
    monitor.STORE = bird
    monitor.FLIGHT_RECORDER = monitor.EvidenceWindow()
    recorder = monitor.FLIGHT_RECORDER
    worker = [sys.executable, str(Path(__file__).with_name("benchmark_windows.py")),
              "--worker", str(cpu)]
    items = []
    with child(worker + ["victim"]) as victim:
        raw_tid = await asyncio.to_thread(kernel_tid, args.perf, args.raw, victim.pid, cpu)
        with loaded(args.module, victim.pid), tracing(raw_tid, args.buffer_kib) as tracer:
            kernel_buffer_kib = tracer.buffer_total_kib
            perf_path = args.raw / "filtered.data"
            perf = record_target(args.perf, perf_path, raw_tid)
            task = asyncio.create_task(monitor.record_evidence_windows(recorder))
            try:
                await asyncio.sleep(2.3)
                if perf.poll() is not None:
                    stop(perf)
                    raise RuntimeError("perf exited before starting the comparison")
                for index in range(args.rounds):
                    if items:
                        after = items[-1][2]["trigger_ns"] + recorder.pre_ns + recorder.post_ns
                        await asyncio.sleep(max(0, (after - time.monotonic_ns()) / NS))
                    with ExitStack() as workers:
                        for _ in range(2 + index % 2):
                            workers.enter_context(child(worker + ["busy"]))
                        started = time.monotonic_ns()
                        await asyncio.sleep((.20, .40, .60)[index % 3])
                        ended = time.monotonic_ns()
                    await asyncio.sleep(.15)
                    event = uuid.uuid4().hex
                    monitor.publish_local_alert({"id": event, "status": "firing",
                                                 "rule": {"metric": "cpu", "comparator": ">"}})
                    trigger = recorder.pending[event]["trigger_ns"]
                    end = trigger + recorder.post_ns
                    await asyncio.sleep(max(0, (end - time.monotonic_ns()) / NS))
                    window, metadata = await asyncio.to_thread(
                        archive_ftrace, tracer, baseline, event, trigger, recorder.pre_ns, recorder.post_ns)
                    metadata["ready_after_end_ns"] = baseline.ready_at[event] - end
                    candidate = await wait_stored(bird, event)
                    items.append((started, ended, candidate, window, metadata,
                                  bird.ready_at[event] - end))
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                stop(perf)

    reference = perf_points(args.perf, perf_path, raw_tid)
    windows = []
    for index, (started, ended, candidate, window, metadata, ready) in enumerate(items, 1):
        first = candidate["trigger_ns"] - candidate["pre_ns"]
        last = candidate["trigger_ns"] + candidate["post_ns"]
        ref = [point for point in reference if first <= point[0] <= last]

        def summarize(payload, ready_after):
            observed = [(row["updated_ns"], row["last_ns"]) for row in payload["samples"]]
            matches = match_points(ref, observed)
            return {
                "events": len(observed), "matched": len(matches),
                "abnormal_matched": sum(started <= point[0] <= ended and point[1] >= 2_000_000
                                        for point, _ in matches),
                "paired_error_p95_ns": p95([abs(a[1] - b[1]) for a, b in matches]),
                "same_schema_bytes": compact_size(observed),
                "sqlite_payload_bytes": compact_size(payload),
                "ready_after_end_ns": ready_after,
            }

        candidate_metrics = summarize(candidate, ready)
        candidate_metrics["ring_missed_total"] = candidate["capture_at_close"]["reader_missed_total"]
        candidate_metrics["capacity_truncated"] = candidate["capacity_truncated"]
        windows.append({
            "round": index, "reference_events": len(ref),
            "reference_abnormal": sum(started <= ts <= ended and delay >= 2_000_000 for ts, delay in ref),
            "bird": candidate_metrics,
            "ftrace": {**summarize(window, metadata["ready_after_end_ns"]), **metadata},
        })
    if not any(row["bird"]["matched"] for row in windows) or not any(
            row["ftrace"]["matched"] for row in windows):
        raise RuntimeError("No comparable event records from one collector")
    return {
        "ftrace_per_cpu_requested_kib": args.buffer_kib,
        "ftrace_primary_buffer_kib": kernel_buffer_kib,
        "snapshot_supported": windows[0]["ftrace"]["capture_mechanism"] == "snapshot",
        "reference_events": sum(w["reference_events"] for w in windows),
        "reference_abnormal": sum(w["reference_abnormal"] for w in windows),
        "summary": {
            mode: {
                **{key: sum(w[mode][key] for w in windows) for key in
                   ("events", "matched", "abnormal_matched", "same_schema_bytes", "sqlite_payload_bytes")},
                "ready_after_end_p95_ns": p95([w[mode]["ready_after_end_ns"] for w in windows]),
                "ready_after_end_median_ns": statistics.median(
                    [w[mode]["ready_after_end_ns"] for w in windows]),
            }
            for mode in ("bird", "ftrace")},
        "windows": windows,
    }


async def cost_trial(args, cpu, mode):
    from kernel_evidence import read_kernel_events

    worker = Path(__file__).with_name("benchmark_sched_ring.py")
    proc = await asyncio.create_subprocess_exec(
        sys.executable, str(worker), "--timed-worker", str(cpu),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
    try:
        if (await proc.stdout.readline()).strip() != b"ready":
            raise RuntimeError("Workload did not become ready")
        with ExitStack() as resources:
            if mode == "bird":
                resources.enter_context(loaded(args.module, proc.pid))
            elif mode == "ftrace":
                proc.stdin.write(b"pilot\n")
                await proc.stdin.drain()
                target = await asyncio.to_thread(kernel_tid, args.perf, args.raw, proc.pid, cpu)
                await proc.stdout.readline()
                resources.enter_context(tracing(target, args.buffer_kib))
            start_cpu = time.process_time_ns()
            proc.stdin.write(b"go\n")
            await proc.stdin.drain()
            result = asyncio.create_task(proc.stdout.readline())
            while not result.done():
                if mode == "bird":
                    await asyncio.to_thread(read_kernel_events)
                await asyncio.wait({result}, timeout=.05)
            return {"work_wall_ns": int(result.result()),
                    "controller_cpu_ns": time.process_time_ns() - start_cpu}
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        await proc.wait()


async def main(args):
    affinity = os.sched_getaffinity(0)
    cpu = min(affinity)
    if len(affinity) > 1:
        os.sched_setaffinity(0, affinity - {cpu})
    args.raw.mkdir(parents=True, exist_ok=False)
    output = {"kernel": os.uname().release, "cpu": cpu,
              "capture": await capture(args, cpu)}
    cost = {mode: [] for mode in ("control", "bird", "ftrace")}
    modes = list(cost)
    for trial in range(args.repeats):
        for mode in modes[trial % 3:] + modes[:trial % 3]:
            cost[mode].append(await cost_trial(args, cpu, mode))
    output["cost_trials"] = cost
    output["cost_medians"] = {mode: {key: statistics.median(r[key] for r in runs)
                                    for key in runs[0]} for mode, runs in cost.items() if runs}
    args.output.write_text(json.dumps(output, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({**output, "capture": {k: v for k, v in output["capture"].items()
                                          if k != "windows"}, "cost_trials": "see JSON"}, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--module", type=Path, required=True)
    parser.add_argument("--perf", default="perf")
    parser.add_argument("--raw", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--rounds", type=int, default=10)
    parser.add_argument("--repeats", type=int, default=7)
    parser.add_argument("--buffer-kib", type=int, default=64, help="Requested ftrace KiB per CPU")
    args = parser.parse_args()
    if min(args.rounds, args.buffer_kib) < 1 or args.repeats < 0:
        parser.error("Provide a positive number of fault rounds and a positive buffer size")
    asyncio.run(main(args))
