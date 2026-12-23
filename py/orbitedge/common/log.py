"""Structured JSON-line logging to stdout (BRIEF §13).

One JSON object per line with ts_wall, ts_mission (None until the FC time service
exists, M2+), component, level, event, plus arbitrary fields. Matches the C++ logger.
"""
from __future__ import annotations

import json
import os
import sys
import time
from typing import Any


class Logger:
    def __init__(self, component: str) -> None:
        self.component = component
        self._mission_ns: int | None = None
        # OE_LOG_DEBUG=1 enables debug lines (per-frame chatter such as the FC's hk_rx).
        self.debug_on = os.environ.get("OE_LOG_DEBUG", "") not in ("", "0")

    def set_mission_time(self, ns: int | None) -> None:
        self._mission_ns = ns

    def log(self, level: str, event: str, **fields: Any) -> None:
        rec = dict(fields)
        rec.update(
            ts_wall=time.time_ns(),
            ts_mission=self._mission_ns,
            component=self.component,
            level=level,
            event=event,
        )
        sys.stdout.write(json.dumps(rec, separators=(",", ":")) + "\n")
        sys.stdout.flush()

    def debug(self, event: str, **fields: Any) -> None:
        if self.debug_on:
            self.log("debug", event, **fields)

    def info(self, event: str, **fields: Any) -> None:
        self.log("info", event, **fields)

    def warn(self, event: str, **fields: Any) -> None:
        self.log("warn", event, **fields)

    def error(self, event: str, **fields: Any) -> None:
        self.log("error", event, **fields)
