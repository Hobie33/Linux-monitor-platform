import json
import sqlite3
import time
import uuid
from contextlib import closing
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from event_store import utc_now


HostID = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")]
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
Percent = Annotated[float, Field(ge=0, le=100, allow_inf_nan=False)]


class Heartbeat(BaseModel):
    # Categraf heartbeat: other upstream fields are deliberately not stored.
    hostname: HostID
    unixtime: Annotated[int, Field(strict=True, gt=0)]
    agent_version: str = Field(default="", max_length=80)
    os: str = Field(default="", max_length=80)
    arch: str = Field(default="", max_length=80)
    cpu_num: int | None = Field(default=None, ge=0)
    cpu_util: Percent | None = None
    mem_util: Percent | None = None


class GroupPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cpu_threshold: Percent | None = None
    memory_threshold: Percent | None = None
    consecutive: int = Field(default=3, ge=1, le=30)
    offline_seconds: int = Field(default=35, ge=5, le=3600)


class HostSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Label
    group: Label


class FleetConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    history_hours: int = Field(default=24, ge=1, le=168)
    groups: dict[Label, GroupPolicy] = Field(default_factory=dict)
    hosts: dict[HostID, HostSpec] = Field(default_factory=dict, max_length=100)

    @model_validator(mode="after")
    def known_groups(self):
        unknown = {host.group for host in self.hosts.values()} - self.groups.keys()
        if unknown:
            raise ValueError(f"Undefined fleet groups: {', '.join(sorted(unknown))}")
        return self


class Fleet:
    METRICS = {"cpu_util": "cpu_threshold", "mem_util": "memory_threshold"}

    def __init__(self, store, config):
        self.store = store
        self.config = config

    def initialize(self):
        with closing(self.store.connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS fleet_hosts (
                    host_id TEXT PRIMARY KEY,
                    agent_at INTEGER NOT NULL,
                    received_at REAL NOT NULL,
                    payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS fleet_samples (
                    host_id TEXT NOT NULL,
                    agent_at INTEGER NOT NULL,
                    received_at REAL NOT NULL,
                    cpu_util REAL,
                    mem_util REAL,
                    PRIMARY KEY (host_id, agent_at)
                );
                CREATE INDEX IF NOT EXISTS fleet_samples_received_at ON fleet_samples(received_at);
            """)

    def heartbeat(self, sample, now=None):
        host = self.config.hosts[sample.hostname]
        policy = self.config.groups[host.group]
        now = time.time() if now is None else now
        with closing(self.store.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            changed = db.execute(
                """INSERT INTO fleet_hosts VALUES (?, ?, ?, ?)
                   ON CONFLICT(host_id) DO UPDATE SET
                   agent_at=excluded.agent_at, received_at=excluded.received_at, payload=excluded.payload
                   WHERE excluded.agent_at > fleet_hosts.agent_at""",
                (sample.hostname, sample.unixtime, now, sample.model_dump_json()),
            ).rowcount
            if not changed:
                return False
            db.execute("INSERT INTO fleet_samples VALUES (?, ?, ?, ?, ?)",
                       (sample.hostname, sample.unixtime, now, sample.cpu_util, sample.mem_util))
            self.transition(db, sample.hostname, "offline", False, {"offline_seconds": policy.offline_seconds})
            self.evaluate_group(db, sample.hostname, policy)
        return True

    def evaluate_group(self, db, host_id, policy):
        recent = db.execute(
            """SELECT received_at, cpu_util, mem_util FROM fleet_samples
               WHERE host_id=? ORDER BY agent_at DESC LIMIT ?""",
            (host_id, policy.consecutive),
        ).fetchall()
        consecutive = len(recent) == policy.consecutive and all(
            0 <= newer[0] - older[0] < policy.offline_seconds
            for newer, older in zip(recent, recent[1:])
        )
        for index, (metric, threshold_name) in enumerate(self.METRICS.items(), start=1):
            threshold = getattr(policy, threshold_name)
            current = recent[0][index]
            if threshold is None or current is None:
                continue
            context = {"threshold": threshold, "consecutive": policy.consecutive, "value": current}
            if current < threshold:
                self.transition(db, host_id, metric, False, context)
            elif consecutive and all(row[index] is not None and row[index] >= threshold for row in recent):
                self.transition(db, host_id, metric, True, context)

    def transition(self, db, host_id, signal, firing, context):
        key = f"fleet:{host_id}:{signal}"
        latest = self.store.latest_status(db, key)
        active = latest is not None and latest[1] in ("firing", "acknowledged")
        if active == firing:
            return
        host = self.config.hosts[host_id]
        label = {"offline": "采集心跳失联", "cpu_util": "CPU 持续超阈值", "mem_util": "内存持续超阈值"}[signal]
        self.store.insert(db, {
            "id": uuid.uuid4().hex,
            "alert_key": key,
            "status": "firing" if firing else "resolved",
            "timestamp": utc_now(),
            "level": "warning",
            "type": "fleet_heartbeat" if signal == "offline" else "fleet_threshold",
            "message": label,
            "source": {"service": "categraf", "host": host_id, "group": host.group},
            "rule": {"name": f"{host.group} / {label}", "metric": signal, **context},
            "version": "v1",
        })

    def sweep(self, now=None):
        now = time.time() if now is None else now
        with closing(self.store.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            for host_id, received_at in db.execute("SELECT host_id, received_at FROM fleet_hosts"):
                host = self.config.hosts.get(host_id)
                if host is None:
                    continue
                timeout = self.config.groups[host.group].offline_seconds
                if now - received_at >= timeout:
                    self.transition(db, host_id, "offline", True, {"offline_seconds": timeout})
            db.execute("DELETE FROM fleet_samples WHERE received_at < ?",
                       (now - self.config.history_hours * 3600,))

    def inventory(self, now=None):
        now = time.time() if now is None else now
        with closing(self.store.connect()) as db:
            snapshots = {row[0]: row[1:] for row in db.execute(
                "SELECT host_id, received_at, payload FROM fleet_hosts"
            )}
        hosts = []
        for host_id, host in sorted(self.config.hosts.items()):
            policy = self.config.groups[host.group]
            seen_at, payload = snapshots.get(host_id, (None, "{}"))
            age = None if seen_at is None else max(0, now - seen_at)
            status = "pending" if age is None else "offline" if age >= policy.offline_seconds else "online"
            hosts.append({
                "id": host_id, "name": host.name, "group": host.group,
                "status": status, "last_seen_at": seen_at, "age_sec": age,
                "sample": json.loads(payload),
            })
        return {
            "hosts": hosts,
            "groups": {name: policy.model_dump() for name, policy in self.config.groups.items()},
            "history_hours": self.config.history_hours,
        }

    def history(self, host_id, minutes, limit, now=None):
        now = time.time() if now is None else now
        with closing(self.store.connect()) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(
                """SELECT received_at, cpu_util, mem_util FROM fleet_samples
                   WHERE host_id=? AND received_at>=? ORDER BY agent_at DESC LIMIT ?""",
                (host_id, now - minutes * 60, limit),
            ).fetchall()
        return [dict(row) for row in reversed(rows)]
