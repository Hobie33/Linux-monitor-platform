import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from fastapi.testclient import TestClient
import app as monitor
from event_store import EventStore
from evidence_window import EvidenceWindow


def test_evidence_window_persists_pre_post_and_excludes_duplicates(tmp_path, monkeypatch):
    store = EventStore(tmp_path / "events.sqlite")
    store.initialize()
    monkeypatch.setattr(monitor, "STORE", store)
    recorder = EvidenceWindow()
    trigger = 10_000_000_000
    for offset in (-3, -1, -1):
        recorder.ingest({"tid": 12, "updated_ns": trigger + offset * 10**9, "last_ns": 9})
    assert recorder.begin("incident", trigger)
    recorder.ingest({"tid": 12, "updated_ns": trigger + 10**9, "last_ns": 16})
    recorder.ingest({"tid": 12, "updated_ns": trigger + 3 * 10**9, "last_ns": 17})
    assert recorder.complete(trigger + 10**9) == []
    with TestClient(monitor.app) as client:
        assert client.get("/api/events/incident/evidence-window").status_code == 404
        for event_id, capture in recorder.complete(trigger + 3 * 10**9):
            store.save_evidence_window(event_id, capture)
        response = client.get("/api/events/incident/evidence-window").json()
    assert response["complete"] is True
    assert [s["last_ns"] for s in response["samples"]] == [9, 16]


def test_ring_deduplicates_and_reports_reader_gap(tmp_path):
    from kernel_evidence import read_kernel_events

    device = tmp_path / "ring"
    recorder = EvidenceWindow()
    device.write_text("v1 12 100 0 2\n1 120 3\n2 130 8\n", encoding="ascii")
    result = read_kernel_events(device)
    recorder.ingest_ring(result)
    assert recorder.begin("incident", 135)
    recorder.ingest_ring(result)
    device.write_text("v1 12 100 4 2\n5 140 5\n6 150 9\n", encoding="ascii")
    recorder.ingest_ring(read_kernel_events(device))
    [(event_id, capture)] = recorder.complete(135 + recorder.post_ns)
    assert event_id == "incident"
    assert [p["seq"] for p in capture["samples"]] == [1, 2, 5, 6]
    assert capture["capture_at_close"]["kernel_overwritten_total"] == 4
    assert capture["capture_at_close"]["reader_missed_total"] == 2
    device.write_text("v1 12 155 0 1\n1 170 2\n", encoding="ascii")
    recorder.ingest_ring(read_kernel_events(device))
    assert recorder.diagnostics()["source_resets"] == 1
    assert recorder.recent[-1]["generation_ns"] == 155
    device.write_text("v1 12 155 0 2\n1 170 2\n3 180 5\n", encoding="ascii")
    assert read_kernel_events(device) is None
