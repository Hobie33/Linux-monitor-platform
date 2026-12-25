
"""Prepare real incident-window inputs and score unmodified Coroot CPU checks."""
import argparse
import json
import math
import sqlite3
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from cpu_diagnosis import diagnose

REVISION = "8046c0567342a3840d0adbe42d96b3e9f939bf8b"
NS = 10**9
DUPLICATES = 15


def read_evidence(database, candidate):
    run = json.loads(candidate.read_text(encoding="utf-8"))
    with sqlite3.connect(database) as db:
        evidence = {event: json.loads(blob) for event, blob in
                    db.execute("SELECT event_id, payload FROM alert_evidence_windows")}
    return [(row, evidence[row["event_id"]]) for row in run["results"]]


def utilization(first, last):
    delta = [right - left for left, right in zip(first, last)]
    if any(value < 0 for value in delta) or sum(delta) <= 0:
        raise ValueError("CPU counters must form a nonempty monotonic interval")
    return 100 * (sum(delta) - delta[3]) / sum(delta)


def window_values(window):
    # Use the full common 4-second budget to compute rates. This replaces
    # Prometheus' scrape/rate stage at the input boundary of the CPU inspector.
    first, last = window["resource_samples"][0], window["resource_samples"][-1]
    seconds = (last["updated_ns"] - first["updated_ns"]) / NS

    def rate(key, units):
        start, end = first[key], last[key]
        return None if start is None or end is None or end < start else (end - start) / units / seconds

    cpu = f"cpu{last['cpu']}"
    return {
        "node_pct": utilization(first["cpu_mode_ticks"]["cpu"], last["cpu_mode_ticks"]["cpu"]),
        "single_core_pct": utilization(first["cpu_mode_ticks"][cpu], last["cpu_mode_ticks"][cpu]),
        "container_cores": rate("usage_usec", 1e6),
        "limit_cores": None if last["quota_usec"] is None else last["quota_usec"] / last["period_usec"],
        "delay": rate("task_run_delay_ns", NS),
        "throttle": rate("throttled_usec", 1e6),
    }


def prepare(args, evidence):
    with args.input.open("w", encoding="utf-8") as target:
        target.write(json.dumps({"id": "calibration:reference:0", "node_pct": 95,
                                 "node_cores": 1, "container_cores": .95,
                                 "limit_cores": 1}) + "\n")
        for row, window in evidence:
            values = window_values(window)
            for mode in ("node", "pinned_core"):
                for repeat in range(DUPLICATES):
                    data = dict(values)
                    if mode == "pinned_core":
                        data["node_pct"] = values["single_core_pct"]
                    data["id"] = f"{row['event_id']}:{mode}:{repeat}"
                    data["node_cores"] = args.node_cores if mode == "node" else 1
                    target.write(json.dumps(data, separators=(",", ":")) + "\n")


def proxy(status):
    if status["node_warning"] and status["container_warning"]:
        return "mixed"
    if status["node_warning"]:
        return "competition"
    return "throttling" if status["container_warning"] else "inconclusive"


def nearest_p95(values):
    return sorted(values)[math.ceil(.95 * len(values)) - 1]


def report(args, evidence):
    upstream = {}
    for line in args.coroot_output.read_text(encoding="utf-8").splitlines():
        check = json.loads(line)
        event, mode, _ = check["id"].split(":")
        upstream.setdefault((event, mode), []).append(check)
    calibration = upstream[("calibration", "reference")][0]
    if not calibration["node_warning"] or not calibration["container_warning"]:
        raise RuntimeError("Coroot high-usage control did not raise both checks")
    entries = []
    for row, window in evidence:
        values = window_values(window)
        bird_cpu = []
        for _ in range(DUPLICATES):
            start = time.perf_counter_ns()
            matched = diagnose(window)
            bird_cpu.append(time.perf_counter_ns() - start)
            if matched["label"] != row["predicted"]:
                raise RuntimeError("Live and replayed Bird decisions differ")

        def inspection(mode):
            replays = upstream[(row["event_id"], mode)]
            labels = {proxy(report) for report in replays}
            if len(replays) != DUPLICATES or len(labels) != 1:
                raise RuntimeError("Coroot replay result missing or unstable")
            first = replays[0]
            return {
                "label_proxy": labels.pop(), "checks": first["checks"],
                "thresholds": first["thresholds"],
                "eval_median_ns": statistics.median(r["cpu_inspection_ns"] for r in replays[1:]),
            }

        entries.append({
            "event_id": row["event_id"], "scenario": row["scenario"], "expected": row["expected"],
            "candidate": row["predicted"], "coroot_native_scope": inspection("node"),
            "coroot_core_scope_sensitivity": inspection("pinned_core"),
            "window_values": values, "bird_eval_median_ns": statistics.median(bird_cpu[1:]),
            "bird_live_after_alert_ms": window["post_ns"] / 1e6 + row["diagnosis_ready_after_window_ms"],
        })
    payload = {"coroot_rev": REVISION, "case_count": len(entries), "rows": entries,
               "summary": {
                    "bird_matches": sum(v["candidate"] == v["expected"] for v in entries),
                    "coroot_native_proxy_matches": sum(v["coroot_native_scope"]["label_proxy"] == v["expected"]
                                                       for v in entries),
                    "coroot_core_proxy_matches": sum(
                        v["coroot_core_scope_sensitivity"]["label_proxy"] == v["expected"] for v in entries),
                    "bird_replay_median_us": statistics.median(v["bird_eval_median_ns"] for v in entries) / 1000,
                    "coroot_replay_median_us": statistics.median(
                        v["coroot_native_scope"]["eval_median_ns"] for v in entries) / 1000,
                    "bird_live_p95_ms": nearest_p95([v["bird_live_after_alert_ms"] for v in entries]),
               }}
    args.report.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(payload["summary"], indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("prepare", "report"))
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--input", type=Path)
    parser.add_argument("--node-cores", type=int)
    parser.add_argument("--coroot-output", type=Path)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    evidence = read_evidence(args.database, args.candidate)
    if args.phase == "prepare":
        if not args.input or not args.node_cores:
            parser.error("prepare requires --input and --node-cores")
        prepare(args, evidence)
    else:
        if not args.coroot_output or not args.report:
            parser.error("report requires --coroot-output and --report")
        report(args, evidence)
