
"""Measure CPU charged to a fixed workload and its continuous collector together."""
import argparse
import json
import os
import statistics
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path

from benchmark_sched_ring import kernel_tid
from benchmark_stream_collectors import group, read_fields


def start_in_group(cgroup, *command):
    return subprocess.Popen(
        ["sh", "-c", 'echo $$ > "$1/cgroup.procs" || exit; shift; exec "$@"',
         "bench", str(cgroup), *command],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)


def cleanup(proc):
    if proc.poll() is None:
        proc.terminate()
        proc.wait(timeout=10)


def fixed_work(args, cpu, mode, trial):
    directory = args.raw / f"{trial}-{mode}"
    directory.mkdir()
    with group() as cgroup, ExitStack() as resources:
        worker = start_in_group(cgroup, sys.executable,
                                str(Path(__file__).with_name("benchmark_sched_ring.py")),
                                "--timed-worker", str(cpu))
        resources.callback(cleanup, worker)
        if worker.stdout.readline().strip() != "ready":
            raise RuntimeError("Workload did not start")
        worker.stdin.write("pilot\n")
        worker.stdin.flush()
        global_tid = kernel_tid(args.perf, directory, worker.pid, cpu) if mode == "ftrace" else 0
        if worker.stdout.readline().strip() != "pilot complete":
            raise RuntimeError("Workload warm-up failed")
        collector = None
        if mode != "control":
            collector = start_in_group(
                cgroup, sys.executable, str(Path(__file__).with_name("benchmark_stream_collectors.py")),
                "--collector", mode, str(args.module), str(worker.pid), str(global_tid),
                str(directory / "alerts.sqlite"), str(args.ftrace_kib))
            resources.callback(cleanup, collector)
            json.loads(collector.stdout.readline())
        time.sleep(.15)
        start = read_fields(cgroup / "cpu.stat")
        worker.stdin.write("go\n")
        worker.stdin.flush()
        elapsed = int(worker.stdout.readline())
        finish = read_fields(cgroup / "cpu.stat")
        if collector:
            collector.stdin.write("stop\n")
            collector.stdin.flush()
            collector.communicate(timeout=10)
            if collector.returncode:
                raise RuntimeError("Collector did not exit cleanly")
        return {"workload_wall_ns": elapsed,
                **{key: finish[key] - start[key]
                   for key in ("usage_usec", "user_usec", "system_usec")}}


def main(args):
    affinity = os.sched_getaffinity(0)
    cpu = min(affinity)
    if len(affinity) > 1:
        os.sched_setaffinity(0, affinity - {cpu})
    args.raw.mkdir(parents=True, exist_ok=False)
    modes = ("control", "bird", "ftrace")
    results = {mode: [] for mode in modes}
    for trial in range(args.repeats):
        start = trial % len(modes)
        for mode in modes[start:] + modes[:start]:
            results[mode].append(fixed_work(args, cpu, mode, trial))
    medians = {mode: {key: statistics.median(row[key] for row in rows)
                      for key in rows[0]} for mode, rows in results.items()}
    report = {"kernel": os.uname().release, "cpu": cpu, "workload_blocks": 450,
              "ftrace_kib_per_cpu": args.ftrace_kib, "medians": medians, "trials": results}
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(medians, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--module", type=Path, required=True)
    parser.add_argument("--perf", default="perf")
    parser.add_argument("--raw", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--ftrace-kib", type=int, default=16)
    parser.add_argument("--repeats", type=int, default=5)
    args = parser.parse_args()
    if min(args.repeats, args.ftrace_kib) < 1:
        parser.error("buffer size and trial count must be positive")
    main(args)
