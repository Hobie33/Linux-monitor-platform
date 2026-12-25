
"""Measure live alert-to-archive latency for Coroot CPU checks on shared fault windows."""
import argparse
import asyncio
import json
import os
import statistics
import subprocess
import time
from pathlib import Path

from benchmark_cpu_diagnosis import run
from compare_coroot_replay import nearest_p95, proxy, window_values
from event_store import EventStore
from record_coroot_comparison import resource_for_replay


class CorootPeer:
    def __init__(self, executable_root, image, database):
        self.root = executable_root
        self.image = image
        self.store = EventStore(database)
        self.store.initialize()

    def __enter__(self):
        self.proc = subprocess.Popen(
            ["docker", "run", "--rm", "--network", "none", "-i",
             "-e", "BIRD_COROOT_INPUT=/dev/stdin", "-e", "BIRD_COROOT_OUTPUT=/dev/stdout",
             "-v", f"{self.root}:/src:ro", self.image,
             "/src/bird-coroot-auditor.test", "-test.run", "^TestBirdCPUReplay$"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            warm = self.check({"id": "warm", "node_pct": 95, "node_cores": 1,
                               "container_cores": .95, "limit_cores": 1})
            if not warm["node_warning"] or not warm["container_warning"]:
                raise RuntimeError("Coroot high-usage control did not raise both checks")
        except (OSError, ValueError, RuntimeError):
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, exc_type, value, traceback):
        try:
            self.proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            self.proc.wait(timeout=10)
        if exc_type is None and self.proc.returncode != 0:
            raise RuntimeError(f"Coroot evaluation process exited with {self.proc.returncode}")

    def check(self, values):
        self.proc.stdin.write(json.dumps(values) + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        result = json.loads(line)
        if result["id"] != values["id"]:
            raise RuntimeError("Coroot request and response identifiers differ")
        return result

    def persist(self, event, trigger, budget, samples):
        started = time.monotonic_ns()
        values = window_values({"resource_samples": samples})
        response = self.check({"id": event, "node_cores": os.cpu_count(), **values})
        self.store.save_evidence_window(event, response)
        ready = time.monotonic_ns()
        return {
            "mapped_result": proxy(response), "coroot_checks": response["checks"],
            "shared_samples": len(samples), "node_cpu_pct": values["node_pct"],
            "after_alert_ms": (ready - trigger) / 1e6,
            "after_window_ms": (ready - trigger - budget) / 1e6,
            "evidence_to_archive_ms": (ready - started) / 1e6,
        }

    async def __call__(self, recorder, event, trigger):
        await asyncio.sleep(max(0, (trigger + recorder.post_ns - time.monotonic_ns()) / 1e9))
        samples = [sample for sample in recorder.resources
                   if trigger - recorder.pre_ns <= sample["updated_ns"] <= trigger + recorder.post_ns]
        return await asyncio.to_thread(self.persist, event, trigger, recorder.post_ns, samples)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--module", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--coroot-database", required=True, type=Path)
    parser.add_argument("--coroot-repo", required=True, type=Path)
    parser.add_argument("--image", default="golang:1.25.5-bookworm")
    parser.add_argument("--repeats", default=2, type=int)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("Provide at least one repetition")
    import app as monitor

    monitor.read_resource_snapshot = resource_for_replay
    with CorootPeer(args.coroot_repo, args.image, args.coroot_database) as peer:
        args.external_audit = peer
        asyncio.run(run(args))
    results = json.loads(args.output.read_text(encoding="utf-8"))
    bird = [2000 + row["diagnosis_ready_after_window_ms"] for row in results["results"]]
    coroot = [row["external"]["after_alert_ms"] for row in results["results"]]
    summary = {"bird": {"alert_to_archive_p50_ms": statistics.median(bird),
                        "alert_to_archive_p95_ms": nearest_p95(bird)},
               "coroot": {"alert_to_archive_p50_ms": statistics.median(coroot),
                          "alert_to_archive_p95_ms": nearest_p95(coroot)}}
    results["live_latency"] = summary
    args.output.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=2), flush=True)
