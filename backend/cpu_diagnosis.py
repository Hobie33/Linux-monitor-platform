
"""Correlate the observed thread with Linux cgroup v2 and CPU pressure data."""
import os
import time
from pathlib import Path

PROC = Path("/proc")
CGROUP = Path("/sys/fs/cgroup")
RESOURCE_INTERVAL_NS = 200_000_000
MAX_GAP_NS = 650_000_000
NS = 1_000_000_000


def fields(path):
    return {key: int(value) for key, value in
            (line.split() for line in path.read_text().splitlines())}


def psi_some(path):
    for line in path.read_text().splitlines():
        tag, *values = line.split()
        if tag == "some":
            return int(dict(pair.split("=") for pair in values)["total"])
    raise ValueError("Missing CPU PSI some counter")


def proc_identity(thread):
    stat = (thread / "stat").read_text().rsplit(")", 1)[1].split()
    member = next(line[3:] for line in (thread / "cgroup").read_text().splitlines()
                  if line.startswith("0::/"))
    return int(stat[19]), member


def cpu_busy_usec(proc, cpu):
    prefix = f"cpu{cpu}"
    tick = os.sysconf("SC_CLK_TCK")
    with (proc / "stat").open() as source:
        for line in source:
            cpu_id, *values = line.split()
            if cpu_id == prefix:
                return sum(int(values[index]) for index in (0, 1, 2, 5, 6)) * 1_000_000 // tick
            if not cpu_id.startswith("cpu"):
                break
    raise ValueError("Missing pinned CPU counter")


def read_resource_snapshot(tid, generation_ns, proc=PROC, cgroup_root=CGROUP):
    thread = proc / str(tid)
    try:
        started, member = proc_identity(thread)
        group = (cgroup_root / member.lstrip("/")).resolve(strict=True)
        root = cgroup_root.resolve()
        if not group.is_relative_to(root):
            return None
        group_stat = group.stat()
        stats = fields(group / "cpu.stat")
        quota, period = (group / "cpu.max").read_text().split() if group != root else ("max", "100000")
        pinned = os.sched_getaffinity(tid)
        cpu = next(iter(pinned)) if len(pinned) == 1 else None
        busy = cpu_busy_usec(proc, cpu) if cpu is not None else None
        try:
            group_psi = psi_some(group / "cpu.pressure")
        except (OSError, ValueError, KeyError):
            group_psi = None
        try:
            host_psi = psi_some(proc / "pressure/cpu")
        except (OSError, ValueError, KeyError):
            host_psi = None
        ancestor_quota = group != root and any(
            (path / "cpu.max").read_text().split()[0] != "max"
            for path in group.parents if path != root and path.is_relative_to(root))
        if proc_identity(thread) != (started, member):
            return None
        return {
            "updated_ns": time.monotonic_ns(), "tid": tid, "generation_ns": generation_ns,
            "thread_start_ticks": started, "cgroup": member, "cgroup_inode": group_stat.st_ino,
            "quota_usec": None if quota == "max" else int(quota), "period_usec": int(period),
            "ancestor_quota": ancestor_quota, "cpu": cpu, "cpu_busy_usec": busy,
            "usage_usec": stats["usage_usec"], "nr_throttled": stats.get("nr_throttled"),
            "throttled_usec": stats.get("throttled_usec"),
            "cgroup_psi_some_usec": group_psi, "host_psi_some_usec": host_psi,
        }
    except (OSError, ValueError, IndexError, KeyError, StopIteration, AttributeError):
        return None


def counter_delta(left, right, field):
    initial, final = left[field], right[field]
    return final - initial if initial is not None and final is not None and final >= initial else None


def diagnose(window):
    """Classify observed pressure signals, leaving insufficient cases unresolved."""
    samples = window.get("resource_samples", [])
    peak_ns = max((row["last_ns"] for row in window["samples"]), default=0)
    result = {"label": "inconclusive", "reason": "insufficient_resource_coverage",
              "wake_peak_ns": peak_ns, "resource_samples": len(samples),
              "intervals": []}
    width = window["pre_ns"] + window["post_ns"]
    start = window["trigger_ns"] - window["pre_ns"]
    end = window["trigger_ns"] + window["post_ns"]
    identity = ("tid", "generation_ns", "thread_start_ticks", "cgroup", "cgroup_inode", "cpu",
                "quota_usec", "period_usec", "ancestor_quota")
    scopes = {tuple(sample[k] for k in identity) for sample in samples}
    if len(scopes) > 1:
        result["reason"] = "scope_changed"
        return result
    if not window["complete"] or len(samples) < 2:
        return result

    scope = {key: samples[-1][key] for key in ("tid", "cgroup", "cpu", "quota_usec", "period_usec")}
    result["scope"] = scope
    result["ancestor_quota"] = samples[-1]["ancestor_quota"]
    blocked = stalled = competitor_usec = 0
    covered = 0
    group_psi_available = True
    quota_stats_available = True
    overlap = 0
    nr_throttled = 0
    for left, right in zip(samples, samples[1:]):
        a, b = left["updated_ns"], right["updated_ns"]
        if not start <= a < b <= end or b - a > MAX_GAP_NS:
            continue
        elapsed_usec = (b - a) / 1000
        count = counter_delta(left, right, "nr_throttled")
        throttle = counter_delta(left, right, "throttled_usec")
        psi = counter_delta(left, right, "cgroup_psi_some_usec")
        host_psi = counter_delta(left, right, "host_psi_some_usec")
        used = counter_delta(left, right, "usage_usec")
        busy = counter_delta(left, right, "cpu_busy_usec")
        covered += b - a
        quota_stats_available &= count is not None and throttle is not None
        group_psi_available &= psi is not None
        nr_throttled += count or 0
        blocked += throttle or 0
        stalled += psi or 0
        # Subtract all group CPU time. Unrelated work on the pinned CPU is
        # a conservative lower bound when this cgroup also uses other CPUs.
        external = max(0, busy - used) if busy is not None and used is not None else None
        contention_bin = (external is not None and external >= .45 * elapsed_usec
                          and psi is not None and psi >= .03 * elapsed_usec)
        if contention_bin:
            competitor_usec += elapsed_usec
            if scope["quota_usec"] is not None and count:
                overlap += elapsed_usec
        result["intervals"].append({
            "end_offset_ms": round((b - window["trigger_ns"]) / 1e6, 1),
            "throttled_count": count, "throttled_usec": throttle, "cpu_psi_some_usec": psi,
            "host_cpu_psi_some_usec": host_psi,
            "external_busy_pct_lower_bound": round(min(100, 100 * external / elapsed_usec), 1)
            if external is not None else None,
        })

    result.update({"coverage_pct": round(100 * covered / width, 1),
                   "nr_throttled_delta": nr_throttled if quota_stats_available else None,
                   "throttled_usec_delta": blocked if quota_stats_available else None,
                   "cpu_psi_some_usec_delta": stalled if group_psi_available else None,
                   "contention_signal_ms": round(competitor_usec / 1000, 1)})
    if covered < .75 * width or not quota_stats_available:
        return result

    generation = samples[-1]["generation_ns"]
    ring_samples = [point for point in window["samples"]
                    if point.get("generation_ns") == generation and point["tid"] == scope["tid"]]
    capture_start = samples[0].get("capture", window["capture_at_trigger"])
    capture_end = window["capture_at_close"]
    capture_clean = (capture_start["source"] == capture_end["source"] == "kernel_ring"
                     and capture_start["generation_ns"] == capture_end["generation_ns"] == generation
                     and not window["capacity_truncated"]
                     and all(capture_start[key] == capture_end[key] for key in
                             ("reader_missed_total", "source_resets", "unavailable_polls")))
    quota_signal = scope["quota_usec"] is not None and nr_throttled >= 2 and blocked >= 20_000
    contention = (capture_clean and group_psi_available and competitor_usec >= 400_000
                  and sum(p["last_ns"] >= 2_000_000 for p in ring_samples) >= 2)
    if quota_signal and contention and overlap:
        result.update(label="mixed", reason="throttling_and_external_cpu_pressure")
    elif quota_signal and contention:
        result.update(reason="signals_in_separate_intervals")
    elif quota_signal:
        result.update(label="throttling", reason="local_quota_exhausted")
    elif result["ancestor_quota"]:
        result.update(reason="ancestor_quota_unresolved")
    elif nr_throttled:
        result.update(reason="weak_throttling_signal")
    elif contention:
        result.update(label="competition", reason="external_cpu_pressure_with_runnable_wait")
    else:
        result.update(reason="no_corroborated_signal")
    return result
