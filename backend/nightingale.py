import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Annotated

from pydantic import BaseModel, Field, StringConstraints, TypeAdapter, model_validator


ShortText = Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)]
Epoch = Annotated[int, Field(strict=True, ge=0, le=253402300799)]


class NightingaleEvent(BaseModel):
    hash: Annotated[ShortText, Field(min_length=1)]
    rule_name: Annotated[ShortText, Field(min_length=1)]
    first_trigger_time: Epoch = 0
    trigger_time: Epoch = 0
    recover_time: Epoch = 0
    last_eval_time: Epoch = 0
    is_recovered: Annotated[bool, Field(strict=True)]
    severity: Annotated[int, Field(strict=True, ge=1, le=3)] = 2
    target_ident: ShortText = ""
    cluster: ShortText = ""

    @model_validator(mode="after")
    def require_episode_start(self):
        if not (self.first_trigger_time or self.trigger_time):
            raise ValueError("first_trigger_time or trigger_time is required")
        return self

    def to_event(self):
        start = self.first_trigger_time or self.trigger_time
        identity = json.dumps([self.cluster, self.hash, start], ensure_ascii=False)
        key = "nightingale:" + hashlib.sha256(identity.encode()).hexdigest()
        status = "resolved" if self.is_recovered else "firing"
        timestamp = (self.recover_time or self.last_eval_time or start
                     if self.is_recovered else self.trigger_time or start)
        return {
            "id": f"{key}:{status}",
            "alert_key": key,
            "status": status,
            "timestamp": (datetime(1970, 1, 1, tzinfo=timezone.utc)
                          + timedelta(seconds=timestamp)).isoformat(),
            "level": {1: "critical", 2: "warning", 3: "info"}[self.severity],
            "type": "nightingale_alert",
            "message": self.rule_name,
            "source": {"service": "nightingale", "host": self.target_ident},
            "rule": {"name": self.rule_name},
            "version": "v1",
        }


NIGHTINGALE_BATCH = TypeAdapter(Annotated[list[NightingaleEvent], Field(min_length=1, max_length=100)])
