
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from cpu_diagnosis import diagnose


def window(quota=False, competition=False):
    samples = []
    state = {"source": "kernel_ring", "generation_ns": 1, "reader_missed_total": 0,
             "source_resets": 0, "unavailable_polls": 0}
    for step in range(20):
        samples.append({
            "updated_ns": 8_100_000_000 + step * 200_000_000,
            "tid": 10, "generation_ns": 1, "thread_start_ticks": 1,
            "cpu": 2, "cgroup": "/test", "cgroup_inode": 7,
            "quota_usec": 25_000 if quota else None, "period_usec": 100_000,
            "ancestor_quota": False, "usage_usec": step * 45_000,
            "nr_throttled": step if quota else 0, "throttled_usec": step * 40_000 if quota else 0,
            "cpu_busy_usec": step * (188_000 if competition else 50_000),
            "cgroup_psi_some_usec": step * 40_000 if competition else 0,
            "host_psi_some_usec": step * 50_000,
        })
    return {
        "pre_ns": 2_000_000_000, "post_ns": 2_000_000_000, "trigger_ns": 10_000_000_000,
        "samples": [{"last_ns": 3_000_000, "tid": 10, "generation_ns": 1}] * 2,
        "resource_samples": samples, "complete": True, "capacity_truncated": False,
        "capture_at_trigger": state, "capture_at_close": state.copy(),
    }


@pytest.mark.parametrize("quota,competition,expected", [
    (False, False, "inconclusive"),
    (False, True, "competition"),
    (True, False, "throttling"),
    (True, True, "mixed"),
])
def test_does_not_infer_cause_from_wakeup_delay_alone(quota, competition, expected):
    assert diagnose(window(quota, competition))["label"] == expected


def test_changes_and_reader_loss_block_contention_claim():
    capture = window(competition=True)
    capture["capture_at_close"]["reader_missed_total"] = 4
    assert diagnose(capture)["label"] == "inconclusive"

    capture = window(quota=True)
    capture["resource_samples"][-1]["cgroup_inode"] = 8
    assert diagnose(capture)["reason"] == "scope_changed"

    capture = window(quota=True)
    capture["resource_samples"] = capture["resource_samples"][:6]
    assert diagnose(capture)["reason"] == "insufficient_resource_coverage"
