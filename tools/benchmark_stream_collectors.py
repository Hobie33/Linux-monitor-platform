
"""Compare always-on ftrace and Bird collectors with per-process cgroup accounting."""
import argparse
import json
import os
import select
import signal
import sqlite3
import statistics
import subprocess
import sys
import time
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path

from benchmark_ftrace_alerts import EVENT_LINE, tracing
from benchmark_sched_ring import child, kernel_tid, loaded, match_points, perf_points, record_target, stop
from event_store import EventStore
from evidence_window import EvidenceWindow
from kernel_evidence import read_kernel_events

NS = 10**9
GROUPS = Path("/sys/fs/cgroup")


class TraceStream:
    def __init__(self, fd, tid):
        self.fd = fd
        self.tid = tid
        self.pending = None
        self.partial = b""
        self.seq = 0
        self.generation = 1

    def read(self):
        data = bytearray(self.partial)
        # Bound single-poll work. Any unread records remain in the kernel pipe.
        for _ in range(16):
            try:
                chunk = os.read(self.fd, 65536)
            except BlockingIOError:
                break
            if not chunk:
                break
            data.extend(chunk)
        payload, _, self.partial = data.rpartition(b"\n")
        rows = []
        for match in EVENT_LINE.finditer(payload.decode("ascii", errors="replace")):
            seconds, fraction, event, _ = match.groups()
            timestamp = int(seconds) * NS + int(fraction.ljust(9, "0"))
            if event == "sched_wakeup":
                if self.pending is None:
                    self.pending = timestamp
            else:
                if self.pending is not None and timestamp >= self.pending:
                    self.seq += 1
                    rows.append((self.seq, timestamp, timestamp - self.pending))
                self.pending = None
        return {"tid": self.tid, "generation_ns": self.generation,
                "overwritten": self.seq - len(rows), "rows": rows}


def overrun_total(tracer):
    total = 0
    for path in tracer.path.glob("per_cpu/cpu*/stats"):
        for line in path.read_text().splitlines():
            key, _, value = line.partition(":")
            if key in ("overrun", "commit overrun", "dropped events"):
                total += int(value.strip())
    return total


def exit_on_signal(signum, frame):
    raise SystemExit(128 + signum)


def collector(mode, module, local_tid, kernel_pid, database, capacity):
    signal.signal(signal.SIGTERM, exit_on_signal)
    store = EventStore(Path(database))
    store.initialize()
    recorder = EvidenceWindow()
    with ExitStack() as cleanup:
        tracer = None
        if mode == "bird":
            cleanup.enter_context(loaded(Path(module), local_tid))
            read = read_kernel_events
            buffer_bytes = 256 * 24
        else:
            tracer = cleanup.enter_context(tracing(kernel_pid, capacity))
            fd = os.open(tracer.path / "trace_pipe", os.O_RDONLY | os.O_NONBLOCK)
            cleanup.callback(os.close, fd)
            read = TraceStream(fd, local_tid).read
            buffer_bytes = tracer.buffer_total_kib * 1024
        print(json.dumps({"kernel_data_buffer_bytes": buffer_bytes}), flush=True)
        next_poll = time.monotonic()
        while True:
            now = time.monotonic()
            if now >= next_poll:
                poll_start = time.monotonic_ns()
                recorder.ingest_ring(read())
                for event, payload in recorder.complete(poll_start):
                    if tracer is not None:
                        # ftrace loss is counted by tracefs rather than sample sequence.
                        payload["capture_at_trigger"] = {"source": "ftrace_trace_pipe"}
                        payload["capture_at_close"] = {"source": "ftrace_trace_pipe",
                                                       "ftrace_overruns": overrun_total(tracer)}
                    store.save_evidence_window(event, payload)
                next_poll = now + recorder.interval
            readable, _, _ = select.select([sys.stdin], [], [], max(0, next_poll - time.monotonic()))
            if readable:
                line = sys.stdin.readline()
                if not line or line.strip() == "stop":
                    break
                event, trigger = json.loads(line)
                if not recorder.begin(event, trigger):
                    raise RuntimeError("Too many pending evidence windows")
        print(json.dumps({"ftrace_overruns": overrun_total(tracer) if tracer else None,
                          "bird_reader_missed": recorder.reader_missed_total if not tracer else None}),
              flush=True)


@contextmanager
def group():
    path = GROUPS / f"bird-stream-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    path.mkdir()
    try:
        if not all((path / metric).is_file() for metric in ("memory.current", "cpu.stat")):
            raise RuntimeError("cgroup v2 memory and CPU controllers must be available to child groups")
        yield path
    finally:
        path.rmdir()


def read_fields(path):
    return dict((key, int(value)) for key, value in
                (line.split() for line in path.read_text().splitlines()))


def process_pss(pid):
    for line in Path(f"/proc/{pid}/smaps_rollup").read_text().splitlines():
        if line.startswith("Pss:"):
            return int(line.split()[1]) * 1024
    raise RuntimeError("Process PSS not available")


def memory_sample(proc, cgroup):
    stats = read_fields(cgroup / "memory.stat")
    return {"cgroup_current_bytes": int((cgroup / "memory.current").read_text()),
            "cgroup_anon_bytes": stats["anon"], "cgroup_file_bytes": stats["file"],
            "cgroup_kernel_bytes": stats.get("kernel"), "process_pss_bytes": process_pss(proc.pid)}


def report_trial(out, reference, metadata):
    captures, measurements = out
    with sqlite3.connect(captures) as db:
        windows = {event: json.loads(blob) for event, blob in
                   db.execute("SELECT event_id, payload FROM alert_evidence_windows")}
    results = []
    for event, start, end in measurements:
        window = windows[event]
        lower = window["trigger_ns"] - window["pre_ns"]
        upper = window["trigger_ns"] + window["post_ns"]
        ref = [point for point in reference if lower <= point[0] <= upper]
        seen = [(p["updated_ns"], p["last_ns"]) for p in window["samples"]]
        matched = match_points(ref, seen)
        results.append({
            "reference": len(ref), "collected": len(seen), "matched": len(matched),
            "reference_abnormal": sum(start <= ts <= end and wait >= 2_000_000 for ts, wait in ref),
            "matched_abnormal": sum(start <= p[0] <= end and p[1] >= 2_000_000 for p, _ in matched),
            "quality": window["capture_at_close"],
        })
    metadata["windows"] = results
    return metadata


def trial(args, mode, index, cpu):
    raw = args.raw / f"{index}-{mode}"
    raw.mkdir()
    database = raw / "alerts.sqlite"
    worker = [sys.executable, str(Path(__file__).with_name("benchmark_windows.py")),
              "--worker", str(cpu)]
    measurements = []
    samples = []
    with child(worker + ["victim"]) as victim, group() as cgroup:
        trace_path = raw / "perf.data"
        kernel_pid = kernel_tid(args.perf, raw, victim.pid, cpu)
        command = ["sh", "-c", 'echo $$ > "$1/cgroup.procs" || exit; shift; exec "$@"',
                   "collector", str(cgroup), sys.executable, str(Path(__file__).resolve()),
                   "--collector", mode, str(args.module), str(victim.pid), str(kernel_pid),
                   str(database), str(args.ftrace_kib)]
        proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            metadata = json.loads(proc.stdout.readline())
            perf = record_target(args.perf, trace_path, kernel_pid)
            try:
                time.sleep(.25)
                if perf.poll() is not None:
                    stop(perf)
                    raise RuntimeError("Reference perf exited early")
                start_cpu = read_fields(cgroup / "cpu.stat")
                start_at = time.monotonic_ns()
                sample_at = 0

                def wait_until(deadline):
                    nonlocal sample_at
                    while (now := time.monotonic_ns()) < deadline:
                        if now >= sample_at:
                            samples.append(memory_sample(proc, cgroup))
                            sample_at = now + NS
                        time.sleep(min(.10, (deadline - now) / NS))

                wait_until(start_at + 2_100_000_000)
                for turn in range(args.windows):
                    if turn:
                        wait_until(trigger + 4_050_000_000)
                    with ExitStack() as workers:
                        for _ in range(2 + (turn + index) % 2):
                            workers.enter_context(child(worker + ["busy"]))
                        fault_start = time.monotonic_ns()
                        time.sleep((.2, .4, .6)[turn % 3])
                        fault_end = time.monotonic_ns()
                    time.sleep(.15)
                    event = uuid.uuid4().hex
                    trigger = time.monotonic_ns()
                    proc.stdin.write(json.dumps([event, trigger]) + "\n")
                    proc.stdin.flush()
                    measurements.append((event, fault_start, fault_end))
                    wait_until(trigger + 2_400_000_000)
                finish_at = time.monotonic_ns()
                finish_cpu = read_fields(cgroup / "cpu.stat")
                metadata.update({"duration_ns": finish_at - start_at, "memory_samples": samples,
                                 "cpu_usec": {key: finish_cpu[key] - start_cpu[key]
                                              for key in ("usage_usec", "user_usec", "system_usec")}})
            finally:
                stop(perf)
            proc.stdin.write("stop\n")
            proc.stdin.flush()
            stdout, _ = proc.communicate(timeout=10)
            if proc.returncode:
                raise RuntimeError(f"{mode} worker exited with {proc.returncode}")
            metadata.update(json.loads(stdout))
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=10)
    return report_trial((database, measurements), perf_points(args.perf, trace_path, kernel_pid),
                        metadata)


def aggregate(trials):
    rows = [w for trial in trials for w in trial["windows"]]
    memories = [s for trial in trials for s in trial["memory_samples"]]
    return {
        **{key: sum(w[key] for w in rows) for key in
           ("reference", "collected", "matched", "reference_abnormal", "matched_abnormal")},
        "cpu_single_core_pct_per_trial": [
            {key: value * 1e5 / t["duration_ns"] for key, value in t["cpu_usec"].items()}
            for t in trials],
        "kernel_data_buffer_bytes": [t["kernel_data_buffer_bytes"] for t in trials],
        "memory_bytes": {key: {"median": statistics.median(values), "max_sampled": max(values)}
                         for key in memories[0] if (values := [r[key] for r in memories
                                                              if r[key] is not None])},
    }


def main(args):
    cpu = min(affinity := os.sched_getaffinity(0))
    if len(affinity) > 1:
        os.sched_setaffinity(0, affinity - {cpu})
    args.raw.mkdir(parents=True, exist_ok=False)
    modes = {"bird": [], "ftrace": []}
    for index in range(args.repeats):
        for mode in (tuple(modes) if index % 2 == 0 else tuple(reversed(modes))):
            modes[mode].append(trial(args, mode, index, cpu))
    result = {"kernel": os.uname().release, "cpu": cpu, "poll_ms": 50,
              "ftrace_requested_kib_per_cpu": args.ftrace_kib,
              "summary": {mode: aggregate(records) for mode, records in modes.items()}}
    args.output.write_text(json.dumps({**result, "trials": modes}, indent=2) + "\n")
    print(json.dumps(result, indent=2), flush=True)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--collector":
        mode, module, local, raw_tid, database, capacity = sys.argv[2:]
        collector(mode, module, int(local), int(raw_tid), database, int(capacity))
        sys.exit(0)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--module", required=True, type=Path)
    parser.add_argument("--perf", default="perf")
    parser.add_argument("--raw", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--ftrace-kib", type=int, default=16)
    parser.add_argument("--windows", type=int, default=3)
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    if min(args.ftrace_kib, args.windows, args.repeats) < 1:
        parser.error("buffer size, window count and trial count must be positive")
    main(args)
