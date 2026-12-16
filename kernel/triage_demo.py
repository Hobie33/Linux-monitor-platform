#!/usr/bin/env python3
"""Compare a periodic workload under baseline, competition, and CPU quota."""

import argparse
import json
import os
from pathlib import Path
import pwd
import select
import signal
import subprocess
import sys
import time
import uuid

from quota_demo import cpu_stat


DEVICE = Path("/dev/linux_monitor_sched")
MODULE = Path("/sys/module/linux_monitor_sched")
STAT_FIELDS = ("usage_usec", "nr_periods", "nr_throttled", "throttled_usec")


def workload(seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        cpu_deadline = time.process_time() + 0.012
        while time.process_time() < cpu_deadline and time.monotonic() < deadline:
            pass
        time.sleep(0.008)


def worker(case, cpu, seconds):
    os.sched_setaffinity(0, {cpu})
    group = next(line[3:] for line in Path("/proc/self/cgroup").read_text().splitlines()
                 if line.startswith("0::/"))
    directory = Path("/sys/fs/cgroup") / group.lstrip("/")
    quota = (directory / "cpu.max").read_text().strip()
    print(os.getpid(), flush=True)
    if sys.stdin.readline().strip() != "start":
        raise SystemExit("measurement was not started")
    before = cpu_stat(directory)
    competitor = None
    start = time.monotonic()
    try:
        if case == "competition":
            competitor = os.fork()
            if competitor == 0:
                while True:
                    pass
        workload(seconds)
    finally:
        if competitor:
            os.kill(competitor, signal.SIGTERM)
            os.waitpid(competitor, 0)
    elapsed = time.monotonic() - start
    after = cpu_stat(directory)
    print(json.dumps({
        "cpu_max": quota,
        "window_sec": round(elapsed, 3),
        "cgroup_delta": {field: after[field] - before[field] for field in STAT_FIELDS},
    }), flush=True)


def systemctl(action, unit):
    subprocess.run(["systemctl", action, unit], capture_output=True, timeout=8)


def run_case(case, cpu, seconds, uid, module):
    unit = f"migratory-bird-{uuid.uuid4().hex}.service"
    properties = ["-pCPUQuota=25%"] if case == "quota" else []
    command = [
        "systemd-run", "--quiet", "--wait", "--pipe", "--collect", f"--unit={unit}",
        f"--uid={uid}", "-pCPUAccounting=yes", f"-pRuntimeMaxSec={seconds + 15}s",
        *properties, sys.executable, str(Path(__file__).resolve()), "--worker",
        case, str(cpu), str(seconds),
    ]
    loaded = False
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True) as process:
        try:
            if not select.select([process.stdout], [], [], 8)[0]:
                raise RuntimeError(f"{case}: workload start timed out")
            ready = process.stdout.readline().strip()
            if not ready.isdecimal() or int(ready) <= 0:
                detail = process.stderr.read().strip() if process.poll() is not None else ""
                raise RuntimeError(f"{case}: {detail or 'missing TID'}")
            tid = int(ready)
            subprocess.run(["insmod", str(module), f"tid={tid}"], check=True, timeout=8)
            loaded = True
            out, err = process.communicate(input="start\n", timeout=seconds + 10)
            if process.returncode:
                raise RuntimeError(f"{case}: {err.strip() or 'workload failed'}")
            stats = dict(line.split() for line in DEVICE.read_text().splitlines())
            if int(stats["tid"]) != tid or int(stats["samples"]) == 0:
                raise RuntimeError(f"{case}: no kernel scheduling samples")
            return {
                "case": case,
                "cpu": cpu,
                "tid": tid,
                **json.loads(out),
                "wake_to_run": {key: int(stats[key]) for key in ("samples", "last_ns", "max_ns")},
            }
        finally:
            try:
                if process.poll() is None:
                    try:
                        systemctl("stop", unit)
                    finally:
                        if process.poll() is None:
                            process.kill()
            finally:
                if loaded:
                    subprocess.run(["rmmod", "linux_monitor_sched"], check=True, timeout=8)


def main():
    if len(sys.argv) == 5 and sys.argv[1] == "--worker":
        worker(sys.argv[2], int(sys.argv[3]), int(sys.argv[4]))
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("module", type=Path)
    parser.add_argument("--user", default=os.environ.get("SUDO_USER"))
    parser.add_argument("--seconds", type=int, choices=range(3, 11), default=5)
    args = parser.parse_args()
    try:
        uid = pwd.getpwnam(args.user).pw_uid if args.user else 0
    except KeyError:
        parser.error("--user must be an existing account")
    if os.geteuid() != 0 or uid < 1000 or uid == 65534:
        parser.error("run via sudo from a normal login account, or specify --user")
    if MODULE.exists() or DEVICE.exists():
        parser.error("unload the existing linux_monitor_sched instance first")
    module = args.module.resolve()
    if not module.is_file() or module.suffix != ".ko":
        parser.error("provide a compiled linux_monitor_sched .ko")
    info = subprocess.run(["modinfo", "-F", "name", str(module)], check=True,
                          capture_output=True, text=True, timeout=8)
    if info.stdout.strip() != "linux_monitor_sched":
        parser.error("provided file is not the linux_monitor_sched module")
    cpu = min(os.sched_getaffinity(0))
    for case in ("baseline", "competition", "quota"):
        print(json.dumps(run_case(case, cpu, args.seconds, uid, module)), flush=True)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        raise SystemExit(str(exc)) from exc
