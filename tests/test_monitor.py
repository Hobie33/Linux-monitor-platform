import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

import app as monitor
import process_evidence
import kernel_evidence
from event_store import EventStore
from process_evidence import ProcessCPU, ProcessEvidence, compare_process_cpu
from rules_engine import RulesEngine


@pytest.fixture
def store(tmp_path, monkeypatch):
    store = EventStore(tmp_path / "events.sqlite3")
    store.initialize()
    monkeypatch.setattr(monitor, "STORE", store)
    return store


def nightingale(**changes):
    return {
        "id": 440,
        "hash": "cpu:host-01",
        "rule_name": "CPU load high",
        "cluster": "sandbox",
        "target_ident": "host-01",
        "severity": 2,
        "first_trigger_time": 1760000000,
        "trigger_time": 1760000010,
        "is_recovered": False,
        **changes,
    }


def test_webhook_and_ack_persist(store, monkeypatch):
    monkeypatch.setenv("NIGHTINGALE_WEBHOOK_TOKEN", "fixture-token")
    webhook = "/api/integrations/nightingale/webhook"
    auth = {"Authorization": "Bearer fixture-token"}
    with TestClient(monitor.app) as client:
        firing = nightingale()
        recovered = nightingale(id=441, is_recovered=True, recover_time=1760000020)
        assert client.post(webhook, json=[firing]).status_code == 401
        assert client.post(webhook, json=[firing, {}], headers=auth).status_code == 422
        assert client.post(webhook, json=[firing], headers=auth).json() == {"accepted": 1, "ignored": 0}
        event = client.get("/api/events").json()["events"][0]
        ack = f"/api/events/{event['sequence']}/ack"
        assert client.post(ack).status_code == 200
        assert client.post(ack).status_code == 200
        assert client.post(webhook, json=[firing], headers=auth).json()["ignored"] == 1
        assert client.post(webhook, json=[recovered], headers=auth).json()["accepted"] == 1
        assert client.post(ack).status_code == 409
        assert client.post(webhook, json=[firing], headers=auth).json()["accepted"] == 0
        events = EventStore(store.path).recent(10)
        assert [e["status"] for e in events if e.get("alert_key") == event["alert_key"]] == [
            "resolved", "acknowledged", "firing"
        ]


def test_webhook_recovery_can_arrive_first(store, monkeypatch):
    monkeypatch.setenv("NIGHTINGALE_WEBHOOK_TOKEN", "fixture-token")
    webhook = "/api/integrations/nightingale/webhook"
    auth = {"Authorization": "Bearer fixture-token"}
    with TestClient(monitor.app) as client:
        recovered = nightingale(is_recovered=True, recover_time=1760000020)
        assert client.post(webhook, json=[recovered, nightingale()], headers=auth).json() == {
            "accepted": 1, "ignored": 1
        }
        renewed = nightingale(first_trigger_time=1760000030, trigger_time=1760000040)
        assert client.post(webhook, json=[renewed], headers=auth).json()["accepted"] == 1
        monkeypatch.delenv("NIGHTINGALE_WEBHOOK_TOKEN")
        assert client.post(webhook, json=[renewed], headers=auth).status_code == 503


def test_sse_catches_up_beyond_old_capacity(store, monkeypatch):
    monkeypatch.setattr(monitor, "SSE_POLL_SECONDS", 0.001)
    store.record([{"id": str(i)} for i in range(251)])

    async def consume():
        feed = monitor.stream_events(0)
        for sequence in range(1, 252):
            packet = await asyncio.wait_for(anext(feed), 1)
            assert packet.startswith(f"id: {sequence}\n")
        store.record([{"id": "live"}])
        assert '"id": "live"' in await asyncio.wait_for(anext(feed), 1)
        await feed.aclose()
        response = monitor.api_events_stream(3, "251")
        packet = await asyncio.wait_for(anext(response.body_iterator), 1)
        assert packet.startswith("id: 252\n")
        assert json.loads(packet.split("data: ", 1)[1])["id"] == "live"
        await response.body_iterator.aclose()

    asyncio.run(consume())


def test_local_rule_does_not_recover_on_missing_data(store):
    rules = RulesEngine(
        {"rules": [{"name": "CPU", "metric": "cpu", "threshold": 80,
                    "consecutive": 2, "cooldown_sec": 0}]},
        lambda event: store.record([event], local=True),
    )
    for value in (85, 90, None):
        rules.evaluate({"cpu": value})
    firing = store.recent(1)[0]
    assert firing["status"] == "firing"
    assert store.acknowledge(firing["sequence"]) is True
    rules.evaluate({"cpu": 40})
    assert store.recent(1)[0]["status"] == "resolved"
    rules.evaluate({"cpu": 85})
    rules.evaluate({"cpu": 85})
    assert store.recent(1)[0]["status"] == "firing"
    assert store.acknowledge(firing["sequence"]) is False


def test_sampler_survives_one_disk_failure(store, monkeypatch):
    original_sleep = asyncio.sleep
    ticks = iter(range(10))
    monkeypatch.setattr(monitor, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    monkeypatch.setattr(monitor, "RULES", RulesEngine({}, lambda event: None))
    monkeypatch.setattr(monitor, "HISTORY", monitor.deque(maxlen=100))
    monkeypatch.setattr(monitor, "LAST_SAMPLE_AT", None)
    monkeypatch.setattr(monitor, "read_memory", lambda: 23)
    monkeypatch.setattr(monitor, "read_net_bytes", lambda: (100, 100))
    monkeypatch.setattr(monitor.psutil, "cpu_percent", lambda: 12)

    async def fast_tick(delay):
        await original_sleep(0)

    async def run():
        with patch.object(monitor, "read_disk", side_effect=[OSError("fixture error"), 58]):
            with patch.object(monitor.asyncio, "sleep", fast_tick):
                task = asyncio.create_task(monitor.sampler())
                try:
                    await original_sleep(0)
                    health = monitor.api_health()
                    assert health["status"] == "degraded"
                    assert "disk" in health["missing_metrics"]
                    await original_sleep(0)
                    assert monitor.api_health()["status"] == "ok"
                    assert monitor.data()["history"]["disk"] == [None, 58]
                    assert monitor.api_metrics()["disk"]["count"] == 1
                finally:
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task

    asyncio.run(run())


def test_process_evidence_uses_cpu_deltas_and_excludes_reused_pids():
    baseline = [
        ProcessCPU(10, 100, "small", 1.0),
        ProcessCPU(20, 100, "worker", 2.0),
        ProcessCPU(30, 100, "previous_pid_owner", 1.0),
        ProcessCPU(40, 100, "counter_reset", 3.0),
    ]
    current = [
        ProcessCPU(10, 100, "small", 1.1),
        ProcessCPU(20, 100, "worker", 3.5),
        ProcessCPU(30, 101, "new_pid_owner", 10.0),
        ProcessCPU(40, 100, "counter_reset", 2.0),
    ]
    matched, ranked = compare_process_cpu(baseline, current, 2, 4, 1)
    assert matched == 2
    assert ranked == [{
        "pid": 20, "name": "worker", "cpu_seconds": 1.5,
        "single_core_percent": 75.0, "host_capacity_percent": 18.8,
    }]


def test_process_evidence_expires_and_resets_after_failed_collection(monkeypatch):
    clock = iter((10, 12, 12.5, 17, 18, 20))
    monkeypatch.setattr(process_evidence, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    readings = [
        [ProcessCPU(10, 100, "worker", 0.0)],
        [ProcessCPU(10, 100, "worker", 1.0)],
        OSError("fixture failure"),
        [ProcessCPU(10, 100, "worker", 2.0)],
    ]
    with patch.object(process_evidence, "read_process_cpu", side_effect=readings) as read:
        evidence = ProcessEvidence(read=read)
        evidence.sample()
        evidence.sample()
        assert evidence.for_alert()["processes"][0]["pid"] == 10
        assert evidence.for_alert() is None
        evidence.sample()
        evidence.sample()
        assert evidence.latest is None


def test_cpu_alert_persists_evidence_on_firing_only(store, monkeypatch):
    monkeypatch.setattr(monitor, "EVIDENCE", SimpleNamespace(for_alert=lambda: {"window_sec": 2.0}))
    rules = RulesEngine(
        {"rules": [{"metric": "cpu", "threshold": 80, "consecutive": 1}]},
        monitor.publish_local_alert,
    )
    rules.evaluate({"cpu": 90})
    firing = store.recent(1)[0]
    assert firing["process_evidence"]["window_sec"] == 2.0
    assert store.acknowledge(firing["sequence"]) is True
    rules.evaluate({"cpu": 40})
    recent = EventStore(store.path).recent(3)
    assert [e["status"] for e in recent] == ["resolved", "acknowledged", "firing"]
    assert ["process_evidence" in e for e in recent] == [False, False, True]


def test_kernel_evidence_checks_freshness_and_survives_alert_recovery(store, tmp_path, monkeypatch):
    device = tmp_path / "linux_monitor_sched"
    device.write_text("tid 42\nsamples 10\nlast_ns 2000000\nmax_ns 5000000\nupdated_ns 9000000000\n")
    monkeypatch.setattr(kernel_evidence, "time", SimpleNamespace(monotonic_ns=lambda: 10_000_000_000))
    monkeypatch.setattr(monitor, "read_kernel_evidence", lambda: kernel_evidence.read_kernel_evidence(device))
    monkeypatch.setenv("MONITOR_KERNEL_EVIDENCE", "1")
    rules = RulesEngine(
        {"rules": [{"metric": "cpu", "threshold": 80, "consecutive": 1}]},
        monitor.publish_local_alert,
    )
    rules.evaluate({"cpu": 90})
    device.unlink()
    assert kernel_evidence.read_kernel_evidence(device) is None
    rules.evaluate({"cpu": 40})
    recovered, fired = EventStore(store.path).recent(2)
    assert "kernel_evidence" not in recovered
    assert fired["kernel_evidence"] == {
        "tid": 42, "samples": 10, "last_ms": 2.0, "max_ms": 5.0, "age_sec": 1.0,
    }


def test_kernel_evidence_rejects_stale_or_invalid_snapshot(tmp_path, monkeypatch):
    device = tmp_path / "stats"
    device.write_text("tid 42\nsamples 10\nlast_ns 2\nmax_ns 5\nupdated_ns 99\n")
    monkeypatch.setattr(kernel_evidence, "time", SimpleNamespace(monotonic_ns=lambda: 7_000_000_000))
    assert kernel_evidence.read_kernel_evidence(device) is None
    device.write_text("malformed\n")
    assert kernel_evidence.read_kernel_evidence(device) is None


def test_alert_queue_uses_latest_state_and_filters_before_limiting(store, monkeypatch):
    def alert(key, status, host, level="warning"):
        return {
            "id": f"{key}-{status}", "alert_key": key, "status": status, "level": level,
            "type": "fleet_threshold", "source": {"host": host},
        }

    with TestClient(monitor.app) as client:
        store.record([
            alert("gone", "firing", "lab"),
            alert("gone", "resolved", "lab"),
            alert("ack", "firing", "lab"),
            alert("priority", "firing", "lab", "critical"),
            alert("last", "firing", "lab"),
            alert("other", "firing", "elsewhere", "critical"),
        ])
        firing = next(event for event in store.recent(10) if event["id"] == "ack-firing")
        assert client.post(f"/api/events/{firing['sequence']}/ack").status_code == 200
        response = client.get("/api/alerts", params={"host": "lab", "limit": 1})
        assert response.status_code == 200
        assert response.json()["counts"] == {"firing": 2, "acknowledged": 1, "resolved": 1}
        assert [event["id"] for event in response.json()["alerts"]] == ["priority-firing"]
        resolved = client.get("/api/alerts", params={"host": "lab", "status": "resolved"}).json()
        assert [event["id"] for event in resolved["alerts"]] == ["gone-resolved"]
        critical = client.get("/api/alerts", params={"host": "lab", "level": "critical"}).json()
        assert critical["counts"] == {"firing": 1, "acknowledged": 0, "resolved": 0}
