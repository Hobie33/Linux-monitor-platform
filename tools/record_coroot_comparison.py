
"""Record the same CPU fault cases, adding counters used by Coroot's CPU inspection."""
import argparse
import asyncio
import sys
from pathlib import Path

from benchmark_cpu_diagnosis import run
from cpu_diagnosis import read_resource_snapshot


def resource_for_replay(tid, generation_ns):
    sample = read_resource_snapshot(tid, generation_ns)
    if sample is None:
        return None
    sample["cpu_mode_ticks"] = {}
    with Path("/proc/stat").open() as source:
        for line in source:
            key, *values = line.split()
            if not key.startswith("cpu"):
                break
            if key == "cpu" or key == f"cpu{sample['cpu']}":
                sample["cpu_mode_ticks"][key] = [int(value) for value in values[:8]]
    try:
        sample["task_run_delay_ns"] = int(
            Path(f"/proc/{tid}/schedstat").read_text().split()[1])
    except (OSError, ValueError, IndexError):
        sample["task_run_delay_ns"] = None
    return sample


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--worker":
        from benchmark_cpu_diagnosis import worker

        worker(int(sys.argv[2]), int(sys.argv[3]))
        sys.exit(0)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--module", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--repeats", default=4, type=int)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("Provide at least one repetition")
    import app as monitor

    monitor.read_resource_snapshot = resource_for_replay
    asyncio.run(run(args))
