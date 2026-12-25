import asyncio
import gzip
import hmac
import io
import json
import logging
import os
import sqlite3
import time
import uuid
import zlib
from collections import deque
from contextlib import asynccontextmanager, suppress
from datetime import datetime
from pathlib import Path
from typing import Literal

import psutil
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import ValidationError

from agent_audit import recent_runs
from event_store import EventStore, utc_now
from evidence_window import EvidenceWindow
from cpu_diagnosis import RESOURCE_INTERVAL_NS, read_resource_snapshot
from fleet import Fleet, FleetConfig, Heartbeat
from kernel_evidence import read_flight_source, read_kernel_evidence
from nightingale import NIGHTINGALE_BATCH
from process_evidence import ProcessEvidence
from rules_engine import RulesEngine


LOGGER = logging.getLogger("uvicorn.error")
BACKEND_DIR = Path(__file__).resolve().parent
METRICS = ("cpu", "mem", "disk", "net_recv", "net_sent")
HISTORY = deque(maxlen=100)
STORE = EventStore(Path(os.environ.get("MONITOR_DB_PATH", BACKEND_DIR / "data" / "events.sqlite3")))
CONFIG = {}
RULES = None
EVIDENCE = None
FLIGHT_RECORDER = None
FLEET = None
START_AT = time.monotonic()
LAST_SAMPLE_AT = None
SSE_POLL_SECONDS = 0.5


def read_net_bytes():
    counters = psutil.net_io_counters(pernic=True)
    external = [entry for name, entry in counters.items() if name != "lo"]
    return (sum(entry.bytes_recv for entry in external),
            sum(entry.bytes_sent for entry in external))


def read_memory():
    return psutil.virtual_memory().percent


def read_disk():
    return psutil.disk_usage("/").percent


def publish_local_alert(event):
    rule = event["rule"]
    window = None
    trigger_ns = None
    if event["status"] == "firing" and rule["metric"] == "cpu" and rule["comparator"] == ">":
        trigger_ns = time.monotonic_ns()
        event["process_evidence"] = EVIDENCE.for_alert() if EVIDENCE is not None else None
        if os.environ.get("MONITOR_KERNEL_EVIDENCE") == "1":
            event["kernel_evidence"] = read_kernel_evidence()
        window = FLIGHT_RECORDER
        if window is not None and len(window.pending) < window.max_pending:
            event["evidence_window"] = True
    if STORE.record([event], local=True) and event.get("evidence_window") and window is not None:
        window.begin(event["id"], trigger_ns)


async def record_evidence_windows(window):
    async def persist(completed):
        for event_id, payload in completed:
            try:
                await run_in_threadpool(STORE.save_evidence_window, event_id, payload)
            except sqlite3.Error:
                LOGGER.exception("Unable to persist alert evidence window %s", event_id)
    next_resource_ns = 0
    try:
        while True:
            read_started_ns = time.monotonic_ns()
            batch, snapshot = await run_in_threadpool(read_flight_source)
            window.ingest_ring(batch)
            window.ingest(snapshot)
            if batch and batch["rows"] and read_started_ns >= next_resource_ns:
                next_resource_ns = read_started_ns + RESOURCE_INTERVAL_NS
                if read_started_ns - batch["rows"][-1][1] <= 1_000_000_000:
                    resource_sample = await run_in_threadpool(
                        read_resource_snapshot, batch["tid"], batch["generation_ns"])
                    window.ingest_resource(resource_sample)
            await persist(window.complete(read_started_ns))
            await asyncio.sleep(window.interval)
    finally:
        await persist(window.complete(time.monotonic_ns(), stopping=True))


async def sampler():
    previous_net = None
    previous_time = None
    failures = set()

    def read(name, fn):
        try:
            value = fn()
        except (OSError, psutil.Error, ValueError):
            if name not in failures:
                LOGGER.warning("Metric %s is unavailable", name, exc_info=True)
            failures.add(name)
            return None
        if name in failures:
            LOGGER.info("Metric %s is available again", name)
            failures.remove(name)
        return value

    while True:
        now = time.monotonic()
        sample = {
            "ts": datetime.now().strftime("%H:%M:%S"),
            "cpu": read("cpu", psutil.cpu_percent),
            "mem": read("mem", read_memory),
            "disk": read("disk", read_disk),
            "net_recv": None,
            "net_sent": None,
        }
        net = read("network", read_net_bytes)
        if (net is not None and previous_net is not None and now > previous_time
                and all(new >= old for new, old in zip(net, previous_net))):
            elapsed = now - previous_time
            sample["net_recv"], sample["net_sent"] = (
                (new - old) * 8 / elapsed / 1e6 for new, old in zip(net, previous_net)
            )
        previous_net, previous_time = net, now
        HISTORY.append(sample)
        global LAST_SAMPLE_AT
        LAST_SAMPLE_AT = now
        try:
            RULES.evaluate(sample)
        except sqlite3.Error:
            LOGGER.exception("Unable to record local alert")
        await asyncio.sleep(1)


async def sample_process_evidence(evidence):
    while True:
        await run_in_threadpool(evidence.sample)
        await asyncio.sleep(evidence.interval)


async def sweep_fleet(fleet):
    while True:
        try:
            await run_in_threadpool(fleet.sweep)
        except sqlite3.Error:
            LOGGER.exception("Unable to check fleet heartbeats")
        await asyncio.sleep(3)


@asynccontextmanager
async def lifespan(app):
    global EVIDENCE, FLEET, RULES, START_AT, LAST_SAMPLE_AT, FLIGHT_RECORDER
    START_AT = time.monotonic()
    LAST_SAMPLE_AT = None
    HISTORY.clear()
    config_path = Path(os.environ.get("MONITOR_CONFIG_PATH", BACKEND_DIR / "config.json"))
    CONFIG.clear()
    with config_path.open(encoding="utf-8") as config_file:
        CONFIG.update(json.load(config_file))
    STORE.initialize()
    FLEET = Fleet(STORE, FleetConfig.model_validate(CONFIG.get("fleet", {})))
    FLEET.initialize()
    RULES = RulesEngine(CONFIG, publish_fn=publish_local_alert)
    EVIDENCE = ProcessEvidence() if any(rule.metric == "cpu" and rule.comparator == ">"
                                      for rule in RULES.rules) else None
    FLIGHT_RECORDER = EvidenceWindow() if os.environ.get("MONITOR_EVIDENCE_WINDOW") == "1" else None
    for rule in RULES.rules:
        rule.active = STORE.is_active(RULES.alert_key(rule))
    STORE.record([{
        "id": uuid.uuid4().hex, "timestamp": utc_now(), "level": "info",
        "type": "backend_start", "message": "backend service started",
        "source": {"service": "backend"}, "version": "v1",
    }])
    tasks = [asyncio.create_task(sampler())]
    if EVIDENCE is not None:
        tasks.append(asyncio.create_task(sample_process_evidence(EVIDENCE)))
    if FLIGHT_RECORDER is not None:
        tasks.append(asyncio.create_task(record_evidence_windows(FLIGHT_RECORDER)))
    if FLEET.config.hosts:
        tasks.append(asyncio.create_task(sweep_fleet(FLEET)))
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task
        FLIGHT_RECORDER = None


app = FastAPI(title="候鸟 · Linux CPU 调度诊断与告警平台", version="0.6", lifespan=lifespan)
origins = os.environ.get("MONITOR_UI_ORIGINS", "http://127.0.0.1:8080,http://localhost:8080")
origins_list = [origin.strip() for origin in origins.split(",") if origin.strip()]
app.add_middleware(
    CORSMiddleware, allow_origins=origins_list,
    allow_methods=["GET", "POST"], allow_headers=["Content-Type"],
)


@app.get("/api/data")
def data():
    samples = HISTORY.copy()
    keys = ("ts", *METRICS)
    return {
        "latest": samples[-1] if samples else dict.fromkeys(keys),
        "history": {key: [sample[key] for sample in samples] for key in keys},
    }


@app.get("/api/config")
def get_config():
    return {key: value for key, value in CONFIG.items() if key != "fleet"}


@app.get("/api/fleet")
def api_fleet():
    return FLEET.inventory()


@app.get("/api/fleet/hosts/{host_id}/history")
def api_host_history(
    host_id: str, minutes: int = Query(30, ge=1, le=1440), limit: int = Query(600, ge=2, le=2000),
):
    if host_id not in FLEET.config.hosts:
        raise HTTPException(404, "Host is not configured")
    return {"samples": FLEET.history(host_id, minutes, limit)}


@app.get("/api/top")
def api_top(count: int = 10, by: str = "cpu"):
    """
    按需计算 Top-N 进程，默认按 CPU% 排序；也支持按内存排序（by=mem）。
    为减少开销，CPU 使用非阻塞的即时采样（interval=None），首次调用可能为 0，后续更准确。
    """
    items = []
    try:
        for p in psutil.process_iter(["pid", "name", "username", "memory_percent"]):
            try:
                info = p.info
                cpu = p.cpu_percent(interval=None)  # 非阻塞即时值
                mem = info.get("memory_percent") or 0.0
                items.append({
                    "pid": info.get("pid"),
                    "name": info.get("name") or "",
                    "user": info.get("username") or "",
                    "cpu": round(cpu or 0.0, 1),
                    "mem": round(mem, 1)
                })
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue
            except Exception:
                continue
    except Exception:
        items = []

    key = "cpu" if by == "cpu" else "mem"
    items.sort(key=lambda x: x.get(key, 0.0), reverse=True)
    return {"top": items[:max(1, count)], "by": key, "count": count}


@app.get("/api/metrics")
def api_metrics():
    samples = HISTORY.copy()
    stats = {"window_sec": len(samples)}
    for metric in METRICS:
        values = [sample[metric] for sample in samples if sample[metric] is not None]
        stats[metric] = {
            "count": len(values),
            "avg": round(sum(values) / len(values), 2) if values else None,
            "max": round(max(values), 2) if values else None,
        }
    return stats


@app.get("/api/events")
def api_events(limit: int = Query(50, ge=1, le=200)):
    events = STORE.recent(limit)
    return {"events": events, "count": len(events), "cursor": events[0]["sequence"] if events else 0}


@app.get("/api/events/{event_id}/evidence-window")
def api_evidence_window(event_id: str):
    window = STORE.evidence_window(event_id)
    if window is None:
        raise HTTPException(404, "Evidence window not available")
    return window


@app.get("/api/alerts")
def api_alerts(
    status: Literal["open", "firing", "acknowledged", "resolved"] = "open",
    limit: int = Query(100, ge=1, le=200),
    host: str | None = Query(None, max_length=200),
    level: Literal["info", "warning", "critical"] | None = None,
    event_type: str | None = Query(None, max_length=60),
):
    return STORE.alert_snapshot(status, limit, host=host, level=level, event_type=event_type)


async def stream_events(cursor):
    last_sent = time.monotonic()
    while True:
        events = await run_in_threadpool(STORE.after, cursor)
        if events:
            for event in events:
                cursor = event["sequence"]
                yield f"id: {cursor}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
            last_sent = time.monotonic()
            continue
        if time.monotonic() - last_sent >= 15:
            yield ": keepalive\n\n"
            last_sent = time.monotonic()
        await asyncio.sleep(SSE_POLL_SECONDS)


@app.get("/api/events/stream")
def api_events_stream(after: int | None = Query(None, ge=0), last_event_id: str | None = Header(None)):
    # Without a cursor, replay a recent window for existing SSE consumers.
    latest = STORE.cursor()
    try:
        cursor = int(last_event_id) if last_event_id else after
    except ValueError:
        raise HTTPException(400, "Invalid Last-Event-ID") from None
    if cursor is None:
        recent = STORE.recent(200)
        cursor = recent[-1]["sequence"] - 1 if recent else latest
    if not 0 <= cursor <= latest:
        raise HTTPException(400, "Event cursor is outside the stored history")
    return StreamingResponse(
        stream_events(cursor), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/events/{sequence}/ack")
def acknowledge_event(sequence: int, request: Request):
    # The operator UI is local by default; never proxy this endpoint publicly.
    if request.headers.get("origin") and request.headers["origin"] not in origins_list:
        raise HTTPException(403, "Origin is not allowed")
    result = STORE.acknowledge(sequence)
    if result is None:
        raise HTTPException(404, "Event not found")
    if not result:
        raise HTTPException(409, "This event is no longer awaiting acknowledgement")
    return {"status": "acknowledged"}


def require_ingest_token(variable, authorization):
    token = os.environ.get(variable)
    if not token:
        raise HTTPException(503, "This ingestion endpoint is disabled")
    if not hmac.compare_digest((authorization or "").encode(), f"Bearer {token}".encode()):
        raise HTTPException(401, "Invalid ingestion credential", headers={"WWW-Authenticate": "Bearer"})


async def bounded_request_body(request, limit):
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise HTTPException(413, "Request body is too large")
        body.extend(chunk)
    return body


@app.post("/v1/n9e/heartbeat")
async def categraf_heartbeat(request: Request, authorization: str | None = Header(None)):
    require_ingest_token("FLEET_INGEST_TOKEN", authorization)
    limit = 128 * 1024
    encoding = request.headers.get("Content-Encoding", "identity").lower()
    if encoding not in ("identity", "gzip"):
        raise HTTPException(415, "Unsupported heartbeat encoding")
    body = await bounded_request_body(request, limit)
    if encoding == "gzip":
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(body)) as compressed:
                body = compressed.read(limit + 1)
        except (OSError, EOFError, zlib.error):
            raise HTTPException(400, "Invalid gzip heartbeat") from None
        if len(body) > limit:
            raise HTTPException(413, "Decoded heartbeat is too large")
    try:
        heartbeat = Heartbeat.model_validate_json(body)
    except ValidationError:
        raise HTTPException(422, "Invalid Categraf heartbeat") from None
    if heartbeat.hostname not in FLEET.config.hosts:
        raise HTTPException(404, "Host is not configured")
    accepted = await run_in_threadpool(FLEET.heartbeat, heartbeat)
    # Keep the Categraf heartbeat response envelope. No remote update is requested.
    return {"err": "", "dat": {}, "accepted": accepted}


@app.post("/api/integrations/nightingale/webhook")
async def nightingale_webhook(request: Request, authorization: str | None = Header(None)):
    require_ingest_token("NIGHTINGALE_WEBHOOK_TOKEN", authorization)
    body = await bounded_request_body(request, 1024 * 1024)
    try:
        incoming = NIGHTINGALE_BATCH.validate_json(body)
    except ValidationError:
        raise HTTPException(422, "Expected a Nightingale Callback event array") from None
    accepted = await run_in_threadpool(STORE.record, [event.to_event() for event in incoming])
    return {"accepted": accepted, "ignored": len(incoming) - accepted}


@app.get("/api/rules")
def api_rules():
    return RULES.to_dict() if RULES is not None else {"rules": []}


@app.get("/api/agent-runs")
def api_agent_runs(limit: int = Query(50, ge=1, le=100)):
    try:
        return {"runs": recent_runs(limit)}
    except sqlite3.Error:
        LOGGER.exception("Unable to read Agent tool audit records")
        raise HTTPException(503, "Agent tool audit is unavailable") from None


@app.get("/api/health")
def api_health():
    now = time.monotonic()
    age = None if LAST_SAMPLE_AT is None else round(now - LAST_SAMPLE_AT, 2)
    latest = HISTORY[-1] if HISTORY else None
    missing = [metric for metric in METRICS if latest is not None and latest[metric] is None]
    status = "init" if age is None else "ok" if age < 3 and not missing else "degraded"
    return {
        "status": status,
        "sampler_last_age_sec": age,
        "missing_metrics": missing,
        "backend_uptime_sec": round(now - START_AT, 1),
        "events_buffer": {"size": len(STORE.recent(200)), "capacity": 200},
        "event_cursor": STORE.cursor(),
    }
