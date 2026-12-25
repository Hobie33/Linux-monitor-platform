
from collections import deque

from cpu_diagnosis import diagnose


class EvidenceWindow:
    """Keep bounded wake-to-run observations around host alerts."""

    interval = 0.05
    pre_ns = 2_000_000_000
    post_ns = 2_000_000_000
    max_points = 4096
    max_pending = 16

    def __init__(self):
        self.recent = deque()
        self.resources = deque(maxlen=32)
        self.pending = {}
        self.last_snapshot_ns = None
        self.generation_ns = None
        self.next_seq = 1
        self.reader_missed_total = 0
        self.kernel_overwritten_total = 0
        self.source_resets = 0
        self.unavailable_polls = 0
        self.last_evicted_ns = None

    def diagnostics(self):
        return {
            "source": "kernel_ring" if self.generation_ns is not None else "latest_snapshot",
            "generation_ns": self.generation_ns,
            "reader_missed_total": self.reader_missed_total,
            "kernel_overwritten_total": self.kernel_overwritten_total,
            "source_resets": self.source_resets,
            "unavailable_polls": self.unavailable_polls,
        }

    def begin(self, event_id, trigger_ns):
        if len(self.pending) >= self.max_pending:
            return False
        cutoff = trigger_ns - self.pre_ns
        self.pending[event_id] = {
            "trigger_ns": trigger_ns,
            "pre_ns": self.pre_ns,
            "post_ns": self.post_ns,
            "samples": [point for point in self.recent
                        if cutoff <= point["updated_ns"] <= trigger_ns],
            "capacity_truncated": (self.last_evicted_ns is not None
                                   and self.last_evicted_ns >= cutoff),
            "capture_at_trigger": self.diagnostics(),
            "resource_samples": [sample for sample in self.resources
                                 if cutoff <= sample["updated_ns"] <= trigger_ns],
        }
        return True

    def ingest(self, snapshot):
        if self.generation_ns is not None or not snapshot:
            return
        if snapshot["updated_ns"] == self.last_snapshot_ns:
            return
        self.last_snapshot_ns = snapshot["updated_ns"]
        self._append({key: snapshot[key] for key in ("tid", "updated_ns", "last_ns")})

    def ingest_ring(self, batch):
        if batch is None:
            self.unavailable_polls += 1
            return
        if batch["generation_ns"] != self.generation_ns:
            if self.generation_ns is not None:
                self.source_resets += 1
            self.generation_ns = batch["generation_ns"]
            self.next_seq = 1
        self.kernel_overwritten_total = batch["overwritten"]
        self.reader_missed_total += max(0, batch["overwritten"] + 1 - self.next_seq)
        for seq, updated_ns, wait_ns in batch["rows"]:
            if seq < self.next_seq:
                continue
            self._append({"tid": batch["tid"], "updated_ns": updated_ns,
                          "last_ns": wait_ns, "seq": seq,
                          "generation_ns": self.generation_ns})
        self.next_seq = batch["overwritten"] + len(batch["rows"]) + 1

    def ingest_resource(self, sample):
        if sample is None:
            return
        sample = {**sample, "capture": self.diagnostics()}
        self.resources.append(sample)
        for window in self.pending.values():
            trigger = window["trigger_ns"]
            if trigger - self.pre_ns <= sample["updated_ns"] <= trigger + self.post_ns:
                window["resource_samples"].append(sample)

    def _append(self, point):
        now = point["updated_ns"]
        self.recent.append(point)
        while self.recent[0]["updated_ns"] < now - self.pre_ns:
            self.recent.popleft()
        if len(self.recent) > self.max_points:
            self.last_evicted_ns = self.recent.popleft()["updated_ns"]
        for window in self.pending.values():
            trigger = window["trigger_ns"]
            if trigger - self.pre_ns <= now <= trigger + self.post_ns:
                if len(window["samples"]) < 2 * self.max_points:
                    window["samples"].append(point)
                else:
                    window["capacity_truncated"] = True

    def complete(self, now_ns, *, stopping=False):
        result = []
        for event_id, window in list(self.pending.items()):
            end_ns = window["trigger_ns"] + self.post_ns
            if stopping or now_ns >= end_ns:
                payload = self.pending.pop(event_id)
                payload["complete"] = now_ns >= end_ns
                payload["capture_at_close"] = self.diagnostics()
                payload["cpu_diagnosis"] = diagnose(payload)
                result.append((event_id, payload))
        return result
