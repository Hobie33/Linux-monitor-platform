#!/usr/bin/env python3
"""Run one bounded CPU workload in a transient systemd user service."""

import argparse
import json
import os
from pathlib import Path
import pwd
import subprocess
import sys
import time


def cpu_stat(directory):
    return {key: int(value) for key, value in
            map(str.split, (directory / "cpu.stat").read_text().splitlines())}


def worker(seconds):
    group = next((line[3:] for line in Path("/proc/self/cgroup").read_text().splitlines()
                  if line.startswith("0::")), None)
    if not group:
        raise SystemExit("cgroup v2 is required")
    directory = Path("/sys/fs/cgroup") / group.lstrip("/")
    quota = (directory / "cpu.max").read_text().strip()
    before = cpu_stat(directory)
    start = time.monotonic()
    while time.monotonic() - start < seconds:
        pass
    elapsed = time.monotonic() - start
    after = cpu_stat(directory)
    print(json.dumps({
        "cpu_max": quota,
        "usage_usec_delta": after["usage_usec"] - before["usage_usec"],
        "wall_seconds": round(elapsed, 3),
        "single_core_percent": round((after["usage_usec"] - before["usage_usec"])
                                     / elapsed / 10_000, 1),
        "nr_throttled_delta": after["nr_throttled"] - before["nr_throttled"],
    }))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--quota", type=int, default=25)
    p.add_argument("--seconds", type=int, choices=range(2, 11), default=4)
    p.add_argument("--system-user", help="launch via the system manager as this unprivileged user")
    p.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = p.parse_args()
    if args.worker:
        worker(args.seconds)
        return
    if not 1 <= args.quota <= 99:
        p.error("--quota must be between 1 and 99")
    manager = ["--user"]
    if args.system_user:
        if os.geteuid() != 0:
            p.error("--system-user requires root to create the transient system service")
        try:
            user = pwd.getpwnam(args.system_user)
        except KeyError:
            p.error("unknown --system-user")
        if user.pw_uid < 1000 or user.pw_uid == 65534:
            p.error("--system-user must be an unprivileged login account")
        manager = [f"--uid={user.pw_uid}"]
    elif os.geteuid() == 0:
        p.error("use an unprivileged user or specify --system-user")

    script = str(Path(__file__).resolve())
    for label, properties in (("baseline", []), ("limited", [f"-pCPUQuota={args.quota}%"])):
        result = subprocess.run([
            "systemd-run", *manager, "--quiet", "--wait", "--pipe", "--collect",
            "-pCPUAccounting=yes", f"-pRuntimeMaxSec={args.seconds + 5}s", *properties,
            sys.executable, script, "--worker", "--seconds", str(args.seconds),
        ], check=True, capture_output=True, text=True, timeout=args.seconds + 10)
        print(json.dumps({"run": label, **json.loads(result.stdout)}), flush=True)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as exc:
        raise SystemExit(exc.stderr.strip() or str(exc)) from exc
