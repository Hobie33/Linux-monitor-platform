import json
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime, timezone


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class EventStore:
    def __init__(self, path):
        self.path = path

    def connect(self):
        return sqlite3.connect(self.path)

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS events (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL UNIQUE,
                    alert_key TEXT,
                    status TEXT,
                    payload TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS event_alert_history
                    ON events (alert_key, sequence DESC);
                CREATE TABLE IF NOT EXISTS alert_evidence_windows (
                    event_id TEXT PRIMARY KEY,
                    payload TEXT NOT NULL
                );
            """)

    @staticmethod
    def decode(row):
        sequence, payload = row
        return {**json.loads(payload), "sequence": sequence}

    @staticmethod
    def insert(db, event):
        return db.execute(
            """INSERT INTO events (event_id, alert_key, status, payload)
               VALUES (?, ?, ?, ?) ON CONFLICT(event_id) DO NOTHING""",
            (event["id"], event.get("alert_key"), event.get("status"),
             json.dumps(event, ensure_ascii=False, allow_nan=False)),
        ).rowcount == 1

    @staticmethod
    def latest_status(db, key):
        return db.execute(
            "SELECT sequence, status FROM events WHERE alert_key = ? "
            "ORDER BY sequence DESC LIMIT 1", (key,),
        ).fetchone()

    def record(self, events, *, local=False):
        inserted = 0
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            for event in events:
                key = event.get("alert_key")
                status = event.get("status")
                latest = self.latest_status(db, key) if key else None
                if latest:
                    previous = latest[1]
                    if status == previous:
                        continue
                    if status == "firing" and (previous == "acknowledged" or not local):
                        continue
                elif local and status == "resolved":
                    continue
                inserted += self.insert(db, event)
        return inserted

    def is_active(self, key):
        with closing(self.connect()) as db:
            latest = self.latest_status(db, key)
        return latest is not None and latest[1] in ("firing", "acknowledged")

    def save_evidence_window(self, event_id, window):
        payload = json.dumps(window, separators=(",", ":"), allow_nan=False)
        with closing(self.connect()) as db, db:
            db.execute("INSERT INTO alert_evidence_windows VALUES (?, ?) "
                       "ON CONFLICT(event_id) DO NOTHING", (event_id, payload))

    def evidence_window(self, event_id):
        with closing(self.connect()) as db:
            row = db.execute("SELECT payload FROM alert_evidence_windows WHERE event_id=?",
                             (event_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def acknowledge(self, sequence):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT sequence, payload FROM events WHERE sequence = ?", (sequence,),
            ).fetchone()
            if row is None:
                return None
            event = self.decode(row)
            if event.get("status") != "firing":
                return False
            latest = self.latest_status(db, event["alert_key"])
            if latest[1] == "acknowledged":
                last_firing = db.execute(
                    "SELECT MAX(sequence) FROM events WHERE alert_key = ? AND status = 'firing'",
                    (event["alert_key"],),
                ).fetchone()[0]
                return last_firing == sequence
            if latest != (sequence, "firing"):
                return False
            event.pop("sequence")
            event.pop("process_evidence", None)
            self.insert(db, {**event, "id": uuid.uuid4().hex, "status": "acknowledged",
                             "timestamp": utc_now()})
            return True

    def recent(self, limit):
        with closing(self.connect()) as db:
            rows = db.execute(
                "SELECT sequence, payload FROM events ORDER BY sequence DESC LIMIT ?", (limit,),
            ).fetchall()
        return [self.decode(row) for row in rows]

    def alert_snapshot(self, status, limit, *, host=None, level=None, event_type=None):
        # Filter after selecting the latest transition, so a resolved alarm cannot
        # reappear in the active queue through its earlier firing event.
        latest = """
            WITH latest AS (
                SELECT MAX(sequence) AS sequence FROM events
                WHERE alert_key IS NOT NULL GROUP BY alert_key
            )
            SELECT events.sequence, events.status, events.payload
            FROM latest JOIN events USING (sequence)
            WHERE (? IS NULL OR json_extract(payload, '$.source.host') = ?)
              AND (? IS NULL OR json_extract(payload, '$.level') = ?)
              AND (? IS NULL OR json_extract(payload, '$.type') = ?)
        """
        conditions = (host, host, level, level, event_type, event_type)
        with closing(self.connect()) as db, db:
            db.execute("BEGIN")
            counts = dict(db.execute(
                f"SELECT status, COUNT(*) FROM ({latest}) GROUP BY status", conditions,
            ).fetchall())
            rows = db.execute(
                f"""SELECT sequence, payload FROM ({latest})
                    WHERE CASE WHEN ? = 'open'
                        THEN status IN ('firing', 'acknowledged') ELSE status = ? END
                    ORDER BY CASE json_extract(payload, '$.level')
                        WHEN 'critical' THEN 0 WHEN 'warning' THEN 1 ELSE 2 END, sequence DESC
                    LIMIT ?""",
                (*conditions, status, status, limit),
            ).fetchall()
        return {
            "alerts": [self.decode(row) for row in rows],
            "counts": {state: counts.get(state, 0)
                       for state in ("firing", "acknowledged", "resolved")},
        }

    def after(self, sequence, limit=200):
        with closing(self.connect()) as db:
            rows = db.execute(
                "SELECT sequence, payload FROM events WHERE sequence > ? "
                "ORDER BY sequence LIMIT ?", (sequence, limit),
            ).fetchall()
        return [self.decode(row) for row in rows]

    def cursor(self):
        with closing(self.connect()) as db:
            return db.execute("SELECT COALESCE(MAX(sequence), 0) FROM events").fetchone()[0]
