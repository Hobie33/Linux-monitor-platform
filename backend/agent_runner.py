#!/usr/bin/env python3
"""Run and audit repository-defined local tools under a systemd CPU budget."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import pwd
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone

from agent_audit import save_run


TOOLS = ("checksum", "bounded-worker")
STATS = ("usage_usec", "nr_periods", "nr_throttled", "throttled_usec")
CGROUP = Path("/sys/fs/cgroup")


def tool(tool_id):
    if tool_id == "checksum":
        payload = b"migratory-bird" * 8192
        hashlib.sha256(payload).hexdigest()
        time.sleep(0.8)
        return
    pid = os.fork()
    if pid == 0:
        time.sleep(12)
        os._exit(0)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        pass
    os.waitpid(pid, 0)


def call(*args):
    return subprocess.run(args, capture_output=True, text=True, timeout=8, check=True).stdout


def inspect_unit(manager, unit):
    result = call("systemctl", *manager, "show", unit,
                  "-pActiveState,SubState,Result,ControlGroup,MainPID")
    return dict(line.split("=", 1) for line in result.splitlines() if "=" in line)


def read_stats(directory):
    try:
        fields = dict(line.split() for line in (directory / "cpu.stat").read_text().splitlines())
        return {key: int(fields[key]) for key in STATS if key in fields}
    except (OSError, ValueError):
        return None


def group_empty(directory):
    if directory is None:
        return None
    try:
        return "populated 0" in (directory / "cgroup.events").read_text().splitlines()
    except FileNotFoundError:
        return not directory.exists()
    except OSError:
        return None


def sample_children(pid):
    if pid <= 0:
        return 0
    try:
        return len(Path(f"/proc/{pid}/task/{pid}/children").read_text().split())
    except OSError:
        return 0


def run_tool(tool_id, quota, seconds, launch_user=None):
    run_id = uuid.uuid4().hex
    unit = f"bird-agent-{run_id}.service"
    manager = [] if launch_user else ["--user"]
    launch_flags = [f"--uid={launch_user}"] if launch_user else manager
    launched = False
    group = None
    stats = None
    start = time.monotonic()
    record = {
        "run_id": run_id, "tool": tool_id, "unit": unit,
        "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "cpu_quota_percent": quota, "timeout_sec": seconds, "children_observed": 0,
        "status": "starting",
    }
    save_run(record)
    try:
        call("systemd-run", *launch_flags, "--quiet", f"--unit={unit}", "-pType=exec",
             "-pRemainAfterExit=yes", "-pKillMode=control-group", "-pNoNewPrivileges=yes",
             "-pCPUAccounting=yes", f"-pCPUQuota={quota}%",
             f"-pRuntimeMaxSec={seconds}s", "-pTimeoutStopSec=1s",
             sys.executable, str(Path(__file__).resolve()), "--worker", tool_id)
        launched = True
        deadline = time.monotonic() + seconds + 5
        while True:
            state = inspect_unit(manager, unit)
            cgroup = state.get("ControlGroup", "")
            if cgroup.startswith("/") and cgroup.endswith("/" + unit):
                group = CGROUP / cgroup.lstrip("/")
            if state.get("MainPID", "").isdecimal():
                record["children_observed"] = max(
                    record["children_observed"], sample_children(int(state["MainPID"])),
                )
            if group is not None:
                current = read_stats(group)
                if current is not None:
                    stats = current
            result = state.get("Result", "")
            if state.get("SubState") == "exited":
                record["status"] = "completed"
                break
            if state.get("ActiveState") in ("failed", "inactive"):
                record["status"] = "timed_out" if result == "timeout" else "failed"
                record["systemd_result"] = result
                break
            if time.monotonic() >= deadline:
                raise RuntimeError("systemd did not report a terminal state")
            time.sleep(0.10)
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        record["status"] = "runner_error"
        record["error"] = str(exc)[:240]
    finally:
        try:
            call("systemctl", *manager, "stop", unit)
        except (OSError, subprocess.SubprocessError):
            if launched:
                record["cleanup_error"] = True
        record["cleanup_verified"] = group_empty(group)
        record["cpu_stat_sample"] = stats
        record["elapsed_sec"] = round(time.monotonic() - start, 3)
        save_run(record)
    return record


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--worker" and sys.argv[2] in TOOLS:
        tool(sys.argv[2])
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tool", choices=TOOLS)
    parser.add_argument("--quota", type=int, choices=range(10, 101), default=25)
    parser.add_argument("--seconds", type=int, choices=range(2, 6), default=2)
    parser.add_argument("--system-user", help="use the system manager and run as this login user")
    args = parser.parse_args()
    if args.system_user:
        try:
            uid = pwd.getpwnam(args.system_user).pw_uid
        except KeyError:
            parser.error("unknown --system-user")
        if os.geteuid() != 0 or uid < 1000 or uid == 65534:
            parser.error("--system-user requires root and an unprivileged login user")
    elif os.geteuid() == 0:
        parser.error("run as a normal user or use --system-user")
    result = run_tool(args.tool, args.quota, args.seconds, args.system_user)
    print(json.dumps(result))
    if result["status"] == "runner_error" or result.get("cleanup_verified") is not True:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
