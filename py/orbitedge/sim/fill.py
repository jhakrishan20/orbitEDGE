"""oe-sim-fill — storage-fill fault injector (BRIEF §2 step 8, M7 console "fill storage").

Sim only. Writes junk products into oe-stored through the normal API until the store
reports the target pressure level, so the console shows the §6.7 policy actions:

    l0       adapter role, stream msi0 (2), 1-band frames                  -> L0  R2
    cal      adapter role, stream sar0_noise (11)                          -> CAL R3
    l1       pipeline role, type sim.fill.l1                              -> R1
    r0       pipeline role, type sim.fill.derived (--level black only)    -> R0 (reserve)

Phases run in that order, each until its class quota refuses (E_NOSPACE) or five writes in
a row fail to grow that class (the policy evicting as fast as we write), and
the run ends as soon as the store publishes the target. R2+R3+R1 quotas (90%) reach Red
without touching R0; R0 past its quota is what Black means (§6.7). No R4 phase: Amber
drops R4 first, so scratch junk only churns.
The l0 junk triggers the MSI pipeline, whose msi_l1 step rejects it (1 band, not 7) and
logs a failure: the pipeline is not told about the fault.

Every junk product belongs to one reserved acquisition (FILL_ACQ: orbit 0xFFFFFF) and is
given priority 0 (lowest), so Red evicts it before real data. A fill that stops making
progress (quotas full, or Red evicting as fast as it writes) ends with "plateau".

`--level clear` deletes every product of FILL_ACQ with the ground_cmd role. That is a sim
shortcut for the authenticated ground DELETE (which needs a pass), and is labelled so in
the console.

    python -m orbitedge.sim.fill --level amber|red|black|clear [--run-dir DIR]

Result: one JSON line on stdout: {result, level, pressure (now), peak (highest level the
store published during the run), transitions, fill, products, bytes, acq_id}.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from orbitedge.common.config import get_service_config
from orbitedge.contracts import ids
from orbitedge.contracts.frame import FrameHeader
from orbitedge.sdk.store_client import StoreClient, StoreError

LEVELS = ("green", "amber", "red", "black")
FILL_ORBIT = 0xFFFFFF
FRAME_BYTES = 1 << 20          # one L0 frame
FRAMES_PER_SEG = 32            # 32 MiB per L0 junk product
STAGED_BYTES = 32 << 20        # per L1 junk product
R0_BYTES = 4 << 20             # per R0 junk product


def fill_acq(sat_id: int) -> int:
    return ((sat_id & 0xFFFF) << 48) | (FILL_ORBIT << 24) | 1


def _rank(level: str) -> int:
    return LEVELS.index(level) if level in LEVELS else 0


class Filler:
    def __init__(self, run_dir: str, sat_id: int) -> None:
        self.run_dir = run_dir
        self.acq = fill_acq(sat_id)
        self.products = 0
        self.bytes = 0
        self.seq = 0
        self._tmp = tempfile.TemporaryDirectory(prefix="oe-sim-fill-")
        self.ring = Path(self._tmp.name) / "fill_ring"
        self.ring_slots = 4
        self.ring.write_bytes(os.urandom(self.ring_slots * FRAME_BYTES))
        self.adapter = StoreClient(run_dir, "adapter", timeout=30.0)
        self.pipe = StoreClient(run_dir, "pipeline", timeout=30.0)
        # Pressure is a transient: at Red the store evicts R2 back below the threshold, so
        # polling usage can miss it. The store's `pressure` events give every transition.
        self.watch = StoreClient(run_dir, "pipeline", timeout=30.0)
        self.watch.subscribe(["pressure"])
        self.peak = "green"
        self.transitions: list[str] = []

    def _drain(self) -> None:
        while True:
            ev = self.watch.next_event(timeout=0.0)
            if ev is None:
                return
            if ev.get("event") == "pressure":
                lvl = str(ev.get("level"))
                self.transitions.append(lvl)
                if _rank(lvl) > _rank(self.peak):
                    self.peak = lvl

    def _class_used(self, rc: str) -> int:
        return int((self.usage().get("by_class") or {}).get(rc, 0))

    def _await_level(self, want: int, seconds: float) -> bool:
        """Wait (bounded) for a `pressure` event at or above `want`."""
        end = time.monotonic() + seconds
        while not self._reached(want):
            left = end - time.monotonic()
            if left <= 0:
                return False
            ev = self.watch.next_event(timeout=left)
            if ev is not None and ev.get("event") == "pressure":
                lvl = str(ev.get("level"))
                self.transitions.append(lvl)
                if _rank(lvl) > _rank(self.peak):
                    self.peak = lvl
        return True

    def _reached(self, want: int) -> bool:
        self._drain()
        return _rank(self.peak) >= want or _rank(str(self.usage()["pressure"])) >= want

    def close(self) -> None:
        self.watch.close()
        self.adapter.close()
        self.pipe.close()
        self._tmp.cleanup()

    def usage(self) -> dict[str, Any]:
        return self.pipe.usage()

    def write_l0(self, stream: int) -> int | None:
        fd = os.open(self.ring, os.O_RDONLY)
        try:
            sid = self.adapter.open_segment(stream, self.acq, fd, self.ring.name)
        finally:
            os.close(fd)
        if stream == ids.OE_STREAM_MSI0:
            kind, fmt = ids.OE_FK_MSI_LINE_BLOCK, ids.OE_SF_U12_IN_U16
            dims = (FRAME_BYTES // 2, 1, 1)
        else:
            kind, fmt, dims = ids.OE_FK_SAR_NOISE, ids.OE_SF_BAQ4, (FRAME_BYTES, 1, 1)
        for _ in range(FRAMES_PER_SEG):
            self.seq += 1
            slot = self.seq % self.ring_slots
            t0 = 1_000_000 + self.seq * 1000
            fh = FrameHeader(stream_id=stream, kind=kind, sample_fmt=fmt, t_start_ns=t0,
                             t_end_ns=t0 + 999, seq_first=self.seq, seq_last=self.seq,
                             dims=dims, acq_id=self.acq, quality_flags=0,
                             payload_bytes=FRAME_BYTES, ring_slot=slot, time_base_version=1)
            self.adapter.append_frame(sid, fh.pack(), slot * FRAME_BYTES, FRAME_BYTES)
        pid = self.adapter.seal_segment(sid, "sim_fill")
        if pid is not None:
            self._mark(pid, FRAMES_PER_SEG * FRAME_BYTES)
        return pid

    def write_staged(self, type_: str, level: str, size: int) -> int:
        handle, fd = self.pipe.begin_product(type_, level, self.acq, component="oe-sim-fill")
        h = hashlib.sha256()
        block = os.urandom(1 << 20)
        with os.fdopen(fd, "wb") as f:
            left = size
            while left > 0:
                b = block[: min(left, len(block))]
                f.write(b)
                h.update(b)
                left -= len(b)
        pid = self.pipe.commit(handle, h.digest(), {"extra": {"sim_fill": True}})
        self._mark(pid, size)
        return pid

    def _mark(self, pid: int, size: int) -> None:
        self.products += 1
        self.bytes += size
        try:
            self.pipe.set_priority(pid, 0.0, "sim_fill: lowest priority")
        except StoreError:
            pass  # already evicted: fine

    def run(self, target: str, max_bytes: int, deadline_s: float) -> dict[str, Any]:
        want = _rank(target)
        self.peak = str(self.usage()["pressure"])
        phases = ["l0", "cal", "l1"] + (["r0"] if target == "black" else [])
        t_end = time.monotonic() + deadline_s
        result = "plateau"
        cls = {"l0": "R2", "cal": "R3", "l1": "R1", "r0": "R0"}
        for phase in phases:
            # Progress is the phase's own class: Red evicts R2 while R0 junk is written,
            # so the total fill can fall while the phase is doing its job.
            stalls, best = 0, self._class_used(cls[phase])
            while time.monotonic() < t_end and self.bytes < max_bytes:
                if self._reached(want):
                    return self._result("reached", target)
                try:
                    if phase == "l0":
                        self.write_l0(ids.OE_STREAM_MSI0)
                    elif phase == "cal":
                        self.write_l0(ids.OE_STREAM_SAR0_NOISE)
                    elif phase == "l1":
                        self.write_staged("sim.fill.l1", "L1", STAGED_BYTES)
                    else:
                        self.write_staged("sim.fill.derived", "DERIVED", R0_BYTES)
                except StoreError as e:
                    if e.code == "E_NOSPACE":
                        break   # this class is full: next phase
                    raise
                now = self._class_used(cls[phase])
                if now <= best:
                    stalls += 1     # the policy evicts as fast as we write
                    if stalls >= 5:
                        break
                else:
                    stalls, best = 0, now
        if self._await_level(want, 2.0):   # the 1 Hz lifecycle tick may not have run yet
            result = "reached"
        elif time.monotonic() >= t_end:
            result = "timeout"
        return self._result(result, target)

    def clear(self) -> dict[str, Any]:
        with StoreClient(self.run_dir, "ground_cmd", timeout=60.0) as gc:
            done = gc.delete(acq_id=self.acq,
                             reason="sim_fill clear (sim shortcut for ground DELETE)")
        self.products = len(done)
        return self._result("cleared", "clear")

    def _result(self, result: str, level: str) -> dict[str, Any]:
        u = self.usage()
        self._drain()
        return {"result": result, "level": level, "pressure": u["pressure"], "peak": self.peak,
                "transitions": self.transitions,
                "fill": round(float(u["fill"]), 4), "products": self.products,
                "bytes": self.bytes, "acq_id": self.acq}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="oe-sim-fill", description=__doc__.splitlines()[0])
    ap.add_argument("--level", required=True, choices=["amber", "red", "black", "clear"])
    ap.add_argument("--run-dir", default=None)
    ap.add_argument("--max-gib", type=float, default=64.0, help="stop after writing this much")
    ap.add_argument("--deadline-s", type=float, default=600.0)
    a = ap.parse_args(argv)
    cfg = get_service_config("oe-sim-fill")
    f = Filler(a.run_dir or str(cfg["run_dir"]), int(cfg["sat_id"]))
    try:
        out = f.clear() if a.level == "clear" else f.run(a.level, int(a.max_gib * (1 << 30)),
                                                         a.deadline_s)
    except (StoreError, OSError) as e:
        out = {"result": "error", "level": a.level, "error": str(e)}
    finally:
        f.close()
    sys.stdout.write(json.dumps({"event": "sim_fill_done", **out}) + "\n")
    sys.stdout.flush()
    return 0 if out["result"] in ("reached", "cleared") else 1


if __name__ == "__main__":
    raise SystemExit(main())
