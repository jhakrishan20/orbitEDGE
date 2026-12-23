"""FC bridge (BRIEF §6.11): records ORBIT and ATTITUDE into ANC products, M7.

ORBIT (1 Hz) and ATTITUDE (10 Hz) messages are buffered by mission time. For every
ACQ_CMD the bridge waits until mission time passes `end + margin_s`, then writes
`anc.orbit` and `anc.attitude` for [start - margin_s, end + margin_s] with put_ancillary
(supervisor role). Records are the FC messages minus `t`, plus the time_base_version of
the TIME model in force. A record set whose CBOR would exceed `max_message_bytes` is
decimated (every 2nd record, repeatedly), so one store API message stays under the 64 KiB
inbound cap; the decimation factor is kept in each record set's log line.

Pure buffering/selection here; the supervisor owns the store connection.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Any

import cbor2

ANC_TYPES = {"ORBIT": "anc.orbit", "ATTITUDE": "anc.attitude"}


@dataclass
class Window:
    acq_id: int
    lo_ns: int
    hi_ns: int
    done: set[str]
    first_try_mono: float | None = None


class FcBridge:
    def __init__(self, margin_s: float = 30.0, buffer_s: float = 1800.0,
                 max_message_bytes: int = 48 * 1024) -> None:
        self.margin_ns = int(margin_s * 1e9)
        self.buffer_ns = int(buffer_s * 1e9)
        self.max_bytes = max_message_bytes
        self.buf: dict[str, deque[dict[str, Any]]] = {t: deque() for t in ANC_TYPES}
        self.windows: dict[int, Window] = {}
        self.tbv = 0
        self.c = {"orbit_rx": 0, "attitude_rx": 0, "anc_written": 0, "anc_failed": 0,
                  "anc_empty": 0, "decimated": 0}

    def on_time(self, msg: dict[str, Any]) -> None:
        self.tbv = int(msg.get("time_base_version", self.tbv))

    def on_sample(self, t: str, msg: dict[str, Any]) -> None:
        if t not in self.buf or "mission_time_ns" not in msg:
            return
        rec = {k: v for k, v in msg.items() if k != "t"}
        rec["time_base_version"] = self.tbv
        q = self.buf[t]
        q.append(rec)
        self.c["orbit_rx" if t == "ORBIT" else "attitude_rx"] += 1
        newest = int(rec["mission_time_ns"])
        while q and newest - int(q[0]["mission_time_ns"]) > self.buffer_ns:
            q.popleft()

    def on_acq_cmd(self, msg: dict[str, Any]) -> None:
        acq = int(msg["acq_id"])
        if acq not in self.windows:
            self.windows[acq] = Window(acq, int(msg["start_ns"]) - self.margin_ns,
                                       int(msg["end_ns"]) + self.margin_ns, set())

    def select(self, t: str, w: Window) -> tuple[list[dict[str, Any]], int]:
        recs = [r for r in self.buf[t] if w.lo_ns <= int(r["mission_time_ns"]) <= w.hi_ns]
        step = 1
        while len(recs) > 1 and len(cbor2.dumps(recs)) > self.max_bytes:
            recs = recs[::2]
            step *= 2
        if step > 1:
            self.c["decimated"] += 1
        return recs, step

    def due(self, now_ns: int | None) -> list[Window]:
        """Windows whose end + margin has passed and that still have record sets to write."""
        if now_ns is None:
            return []
        return [w for w in self.windows.values()
                if now_ns >= w.hi_ns and len(w.done) < len(ANC_TYPES)]

    def finish(self, w: Window, t: str) -> None:
        w.done.add(t)
        if len(w.done) == len(ANC_TYPES):
            self.windows.pop(w.acq_id, None)
