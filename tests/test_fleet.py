import gzip
import json
import sys
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

import app as monitor
from event_store import EventStore
from fleet import Fleet, FleetConfig, Heartbeat


SETTINGS = {
    "groups": {
        "core": {"cpu_threshold": 80, "consecutive": 2, "offline_seconds": 20},
        "lab": {"cpu_threshold": 40, "consecutive": 2, "offline_seconds": 20},
    },
    "hosts": {"core-1": {"group": "core", "name": "Core 1"}, "lab-1": {"group": "lab", "name": "Lab 1"}},
}


def sample(host="lab-1", time=100, cpu=70):
    return Heartbeat(hostname=host, unixtime=time, cpu_util=cpu, mem_util=30,
                     os="linux", agent_version="v0.5.26")


def test_group_rules_and_heartbeat_lifecycle_survive_restart(tmp_path):
    store = EventStore(tmp_path / "events.sqlite3")
    store.initialize()
    config = FleetConfig.model_validate(SETTINGS)
    fleet = Fleet(store, config)
    fleet.initialize()
    assert [host["status"] for host in fleet.inventory(now=100)["hosts"]] == ["pending", "pending"]
    for host in ("lab-1", "core-1"):
        assert fleet.heartbeat(sample(host), now=100)
        assert not fleet.heartbeat(sample(host), now=101)
        assert fleet.heartbeat(sample(host, time=110), now=110)
    events = store.recent(10)
    assert [(event["source"]["host"], event["status"]) for event in events] == [("lab-1", "firing")]
    assert store.acknowledge(events[0]["sequence"]) is True
    fleet = Fleet(EventStore(store.path), config)
    fleet.sweep(now=130)
    previous_cursor = store.cursor()
    fleet.sweep(now=132)
    assert store.cursor() == previous_cursor
    assert [host["status"] for host in fleet.inventory(now=132)["hosts"]] == ["offline", "offline"]
    assert fleet.heartbeat(sample(time=133, cpu=15), now=133)
    last = store.recent(2)
    assert [(event["type"], event["status"]) for event in last] == [
        ("fleet_threshold", "resolved"), ("fleet_heartbeat", "resolved"),
    ]
    assert fleet.history("lab-1", 30, 2, now=133) == [
        {"received_at": 110.0, "cpu_util": 70.0, "mem_util": 30.0},
        {"received_at": 133.0, "cpu_util": 15.0, "mem_util": 30.0},
    ]
    assert not fleet.heartbeat(sample(time=120), now=140)
    assert fleet.inventory(now=140)["hosts"][1]["age_sec"] == 7


def test_threshold_requires_consecutive_reports_without_an_offline_gap(tmp_path):
    store = EventStore(tmp_path / "events.sqlite3")
    store.initialize()
    fleet = Fleet(store, FleetConfig.model_validate(SETTINGS))
    fleet.initialize()
    fleet.heartbeat(sample(), now=100)
    fleet.heartbeat(sample(time=125), now=125)
    assert not store.recent(1)
    fleet.heartbeat(sample(time=130), now=130)
    assert store.recent(1)[0]["status"] == "firing"


def test_native_gzip_heartbeat_contract(tmp_path, monkeypatch):
    settings = tmp_path / "config.json"
    settings.write_text(json.dumps({"fleet": SETTINGS}), encoding="utf-8")
    monkeypatch.setenv("MONITOR_CONFIG_PATH", str(settings))
    monkeypatch.setenv("FLEET_INGEST_TOKEN", "fixture-token")
    monkeypatch.setattr(monitor, "STORE", EventStore(tmp_path / "http.sqlite3"))
    headers = {"Authorization": "Bearer fixture-token", "Content-Encoding": "gzip"}
    payload = gzip.compress(sample().model_dump_json().encode())
    endpoint = "/v1/n9e/heartbeat"
    with TestClient(monitor.app) as client:
        assert client.post(endpoint, content=payload).status_code == 401
        assert client.post(endpoint, content=b"invalid", headers=headers).status_code == 400
        assert client.post(endpoint, content=gzip.compress(b"x" * 131073), headers=headers).status_code == 413
        unlisted = gzip.compress(sample(host="unlisted").model_dump_json().encode())
        assert client.post(endpoint, content=unlisted, headers=headers).status_code == 404
        assert client.post(endpoint, content=payload, headers=headers).json() == {
            "err": "", "dat": {}, "accepted": True,
        }
        assert client.post(endpoint, content=payload, headers=headers).json()["accepted"] is False
        assert client.get("/api/fleet/hosts/lab-1/history").json()["samples"][0]["cpu_util"] == 70
        assert client.get("/api/fleet/hosts/unlisted/history").status_code == 404
