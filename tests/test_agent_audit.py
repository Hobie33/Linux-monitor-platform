import sys
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from agent_audit import save_run
from app import app


def test_audit_reads_latest_state_without_creating_a_database(tmp_path, monkeypatch):
    database = tmp_path / "agent.sqlite3"
    monkeypatch.setenv("MONITOR_AGENT_DB_PATH", str(database))
    client = TestClient(app)
    assert client.get("/api/agent-runs").json() == {"runs": []}
    assert not database.exists()

    save_run({"run_id": "first", "status": "starting"})
    save_run({"run_id": "second", "status": "completed"})
    save_run({"run_id": "first", "status": "timed_out", "cleanup_verified": True})
    assert client.get("/api/agent-runs?limit=1").json() == {
        "runs": [{"run_id": "second", "status": "completed"}],
    }
    assert client.get("/api/agent-runs").json()["runs"][1]["cleanup_verified"] is True
    assert client.get("/api/agent-runs?limit=101").status_code == 422
