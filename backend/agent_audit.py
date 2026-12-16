import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path


def audit_path():
    default = Path(__file__).resolve().parent / "data" / "agent-runs.sqlite3"
    return Path(os.environ.get("MONITOR_AGENT_DB_PATH", default)).resolve()


def save_run(run):
    path = audit_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS agent_runs (
            run_id TEXT PRIMARY KEY, payload TEXT NOT NULL
        )""")
        db.execute("""INSERT INTO agent_runs (run_id, payload) VALUES (?, ?)
            ON CONFLICT(run_id) DO UPDATE SET payload=excluded.payload
        """, (run["run_id"], json.dumps(run)))


def recent_runs(limit):
    path = audit_path()
    if not path.is_file():
        return []
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='agent_runs'").fetchone():
            return []
        return [json.loads(row[0]) for row in db.execute(
            "SELECT payload FROM agent_runs ORDER BY rowid DESC LIMIT ?", (limit,),
        )]
