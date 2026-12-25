"""Compare evidence recorded for the same controlled bursts on one Linux CPU."""
import argparse
import asyncio
import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import time
import uuid
from collections import deque
from pathlib import Path


MIN_DELAY_NS = 2_000_000
LINE = re.compile(r"\s*(\d+)\s+(\d+)\.(\d+):\s+sched:(\w+):\s+(.*)")


def record(perf, cpu, path, duration=None):
    cmd = [perf, "sched", "record", "-a", "-C", str(cpu), "-e", "sched:sched_wakeup",
           "--clockid", "mono", "-o", str(path)]
    if duration is not None:
        cmd += ["--", "sleep", str(duration)]
    return subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


def stop(proc):
    if proc.poll() is None:
        proc.send_signal(signal.SIGINT)
    _, err = proc.communicate(timeout=12)
    if proc.returncode not in (0, -signal.SIGINT, 130):
        raise RuntimeError(err.decode(errors="replace"))


def read_perf(perf, path, tid):
    waiting = None
    observations = []
    raw_tid = None
    initial = deque(maxlen=1024)

    def match_point(seconds, fraction, event, fields):
        nonlocal waiting
        now = int(seconds) * 10**9 + int(fraction.ljust(9, "0"))
        if event == "sched_wakeup" and re.search(rf"\bpid={raw_tid}\b", fields):
            waiting = now
        elif event == "sched_switch" and re.search(rf"\bnext_pid={raw_tid}\b", fields):
            if waiting is not None and now >= waiting:
                observations.append((waiting, now))
            waiting = None

    command = [perf, "script", "-i", str(path), "--ns", "-F", "tid,time,event,trace"]
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True) as proc:
        for line in proc.stdout:
            match = LINE.match(line)
            if not match:
                continue
            shown_tid, *point = match.groups()
            event, fields = point[-2:]
            if raw_tid is None and int(shown_tid) == tid and event == "sched_stat_runtime":
                mapping = re.search(r"\bpid=(\d+)\b", fields)
                if mapping:
                    raw_tid = int(mapping[1])
                    for cached in initial:
                        match_point(*cached)
                    initial.clear()
            if event in ("sched_wakeup", "sched_switch"):
                if raw_tid is None:
                    initial.append(point)
                else:
                    match_point(*point)
        if proc.wait() != 0:
            raise RuntimeError(f"perf script failed for {path}")
    if raw_tid is None:
        raise RuntimeError(f"No scheduler PID mapping for target TID {tid} in {path}")
    return observations


def hits(points, start, end):
    return sum(start <= start_wait < end_run <= end and end_run - start_wait >= MIN_DELAY_NS
               for start_wait, end_run in points)


@contextlib.contextmanager
def child(command):
    proc = subprocess.Popen(command, stdout=subprocess.PIPE, text=True)
    try:
        if proc.stdout.readline().strip() != "ready":
            raise RuntimeError(f"Child not ready: {command}")
        yield proc
    finally:
        if proc.poll() is None:
            proc.terminate()
        proc.wait(timeout=8)


def worker(cpu, busy):
    os.sched_setaffinity(0, {cpu})
    if not busy:
        os.nice(10)
    print("ready", flush=True)
    if busy:
        while True:
            pass
    while True:
        time.sleep(0.007)
        deadline = time.process_time_ns() + 500_000
        while time.process_time_ns() < deadline:
            pass


async def benchmark(args):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
    import app as monitor

    cpu = min(os.sched_getaffinity(0))
    args.raw.mkdir(parents=True, exist_ok=False)
    os.environ["MONITOR_EVIDENCE_WINDOW"] = "1"
    monitor.STORE = monitor.EventStore(args.raw / "events.sqlite3")
    monitor.STORE.initialize()
    recorder = monitor.EvidenceWindow()
    monitor.FLIGHT_RECORDER = recorder
    own_worker = [sys.executable, str(Path(__file__).resolve()), "--worker", str(cpu)]
    continuous_path = args.raw / "continuous.data"
    items = []
    with child(own_worker + ["victim"]) as victim:
        tid = victim.pid
        subprocess.run(["insmod", str(args.module), f"tid={tid}"], check=True)
        capture_task = asyncio.create_task(monitor.record_evidence_windows(recorder))
        continuous = None
        try:
            continuous = record(args.perf, cpu, continuous_path)
            await asyncio.sleep(2.2)
            if continuous.poll() is not None:
                stop(continuous)
                raise RuntimeError("perf ended before the first burst")
            for index in range(args.rounds):
                late_path = args.raw / f"after-{index + 1}.data"
                with contextlib.ExitStack() as workers:
                    workers.enter_context(child(own_worker + ["busy"]))
                    workers.enter_context(child(own_worker + ["busy"]))
                    workers.enter_context(child(own_worker + ["busy"]))
                    start_ns = time.monotonic_ns()
                    await asyncio.sleep(0.60)
                    end_ns = time.monotonic_ns()
                await asyncio.sleep(0.25)
                event_id = uuid.uuid4().hex
                monitor.publish_local_alert({"id": event_id, "status": "firing",
                                             "rule": {"metric": "cpu", "comparator": ">"}})
                late = record(args.perf, cpu, late_path, duration=2)
                try:
                    while late.poll() is None:
                        await asyncio.sleep(.05)
                finally:
                    stop(late)
                until = time.monotonic() + 2
                while (window := monitor.STORE.evidence_window(event_id)) is None:
                    if time.monotonic() >= until:
                        raise RuntimeError("Alert evidence window was not stored")
                    await asyncio.sleep(.05)
                points = [(p["updated_ns"] - p["last_ns"], p["updated_ns"])
                          for p in window["samples"] if p["tid"] == tid]
                before = sum(p["updated_ns"] <= window["trigger_ns"] for p in window["samples"])
                items.append({
                    "event_id": event_id, "fault_start_ns": start_ns, "fault_end_ns": end_ns,
                    "trigger_ns": window["trigger_ns"], "candidate_hits": hits(points, start_ns, end_ns),
                    "candidate_before": before, "candidate_after": len(points) - before,
                    "candidate_bytes": len(json.dumps(window, separators=(",", ":")).encode()),
                    "perf_after_bytes": late_path.stat().st_size,
                })
                print(f"Round {index + 1}: window saved, {items[-1]['candidate_hits']} candidate hits", flush=True)
        finally:
            try:
                if continuous is not None:
                    stop(continuous)
            finally:
                capture_task.cancel()
                try:
                    with contextlib.suppress(asyncio.CancelledError):
                        await capture_task
                finally:
                    subprocess.run(["rmmod", "linux_monitor_sched"], check=True)
    comparison = read_perf(args.perf, continuous_path, tid)
    for index, item in enumerate(items, start=1):
        item["perf_continuous_hits"] = hits(comparison, item["fault_start_ns"], item["fault_end_ns"])
        item["perf_after_hits"] = hits(read_perf(args.perf, args.raw / f"after-{index}.data", tid),
                                      item["fault_start_ns"], item["fault_end_ns"])
    return {"tid": tid, "cpu": cpu, "min_delay_ns": MIN_DELAY_NS, "kernel": os.uname().release,
            "perf_version": subprocess.check_output([args.perf, "version"], text=True).strip(),
            "perf_continuous_bytes": continuous_path.stat().st_size, "rounds": items}


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--worker":
        worker(int(sys.argv[2]), sys.argv[3] == "busy")
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("module", type=Path)
        parser.add_argument("perf")
        parser.add_argument("raw", type=Path)
        parser.add_argument("output", type=Path)
        parser.add_argument("--rounds", type=int, default=8, choices=range(1, 21))
        args = parser.parse_args()
        if os.geteuid() != 0 or Path("/sys/module/linux_monitor_sched").exists():
            parser.error("run in the lab as root with the previous module unloaded")
        result = asyncio.run(benchmark(args))
        with args.output.open("x") as output:
            json.dump(result, output, indent=2)
