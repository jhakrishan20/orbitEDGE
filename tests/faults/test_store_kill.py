"""M3 gate: invariants I1–I5 across randomised kill -9 points during ingest and commit.

Each iteration: start oe-stored on the same store (half the time with a named crash point
armed: OE_FAULT_CRASH_POINT + a random OE_FAULT_CRASH_NTH, so the kill lands inside the
commit / seal / segment-open sequence; otherwise SIGKILL after a random delay), wait for
recovery, then
  * check everything acknowledged before the kill survived: every acked product (by
    SHA-256) and every acked L0 frame (by seq, stored exactly once),
  * run fsck (I1–I5, deep) on the recovered, idle store,
then drive a mixed workload (adapter appends/seals with reconnect + re-send like the real
adapter, staged commits, aborts, ancillary) until the kill.
Recovery time comes from each start's `store_recovered` event.

OE_FAULT_ITERATIONS (default 200), OE_FAULT_SEED, OE_FAULT_REPORT (JSON summary path).
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import statistics
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from store_harness import FakeRing, StoreProc, open_segment, product_idx_seqs, store_prereq

from orbitedge.contracts import ids
from orbitedge.sdk.store_client import StoreError
from orbitedge.tools.fsck import fsck

pytestmark = pytest.mark.skipif(bool(store_prereq()), reason=store_prereq() or "")

ITERATIONS = int(os.environ.get("OE_FAULT_ITERATIONS", "200"))
SEED = int(os.environ.get("OE_FAULT_SEED", "20261219"))
POINTS = ["seg.after_append_bin", "seg.open.after_journal", "seg.seal.after_fsync",
          "seg.seal.after_manifest", "seg.seal.after_rename", "commit.after_data_fsync",
          "commit.after_manifest", "commit.after_rename_object", "commit.after_rename",
          "commit.after_journal", "commit.after_index", "boot.after_count"]
STREAMS = (ids.OE_STREAM_SAR0, ids.OE_STREAM_MSI0)


@dataclass
class Stream:
    stream_id: int
    acq_id: int
    next_seq: int = 1
    sid: int | None = None          # segment id on the current connection
    needs_seal: bool = False


@dataclass
class Model:
    """What the store has acknowledged (must survive) and what is still unverified."""
    rng: random.Random
    products: dict[int, bytes] = field(default_factory=dict)      # pid -> sha256
    frames: dict[tuple[int, int], set[int]] = field(default_factory=dict)  # (stream,acq) -> seqs
    unverified_products: set[int] = field(default_factory=set)
    unverified_acqs: set[tuple[int, int]] = field(default_factory=set)
    streams: dict[int, Stream] = field(default_factory=dict)
    next_acq: int = 1000
    ops: dict[str, int] = field(default_factory=dict)

    def count(self, k: str) -> None:
        self.ops[k] = self.ops.get(k, 0) + 1

    def new_acq(self) -> int:
        self.next_acq += 1
        return self.next_acq


def workload(s: StoreProc, ring: FakeRing, m: Model, stop: threading.Event) -> None:
    rng = m.rng
    try:
        a = s.client("adapter", timeout=10)
        p = s.client("plugin", timeout=10)
        sup = s.client("supervisor", timeout=10)
    except OSError:
        return
    for st in m.streams.values():
        st.sid = None  # a new connection re-opens (the adapter does the same on reconnect)
    try:
        while not stop.is_set():
            r = rng.random()
            if r < 0.70:
                st = m.streams[rng.choice(STREAMS)]
                if st.sid is None:
                    st.sid = open_segment(a, ring, st.stream_id, st.acq_id)
                if st.needs_seal:
                    a.seal_segment(st.sid, "eoa")
                    st.needs_seal = False
                    st.acq_id, st.sid, st.next_seq = m.new_acq(), None, 1
                    continue
                for _ in range(rng.randint(1, 8)):
                    hdr, off, payload = ring.frame(st.stream_id, st.acq_id, st.next_seq,
                                                   rng.randint(1500, 30000))
                    a.append_frame(st.sid, hdr, off, len(payload))
                    key = (st.stream_id, st.acq_id)
                    m.frames.setdefault(key, set()).add(st.next_seq)
                    m.unverified_acqs.add(key)
                    st.next_seq += 1
                    m.count("append")
            elif r < 0.78:
                st = m.streams[rng.choice(STREAMS)]
                if st.sid is None:
                    st.sid = open_segment(a, ring, st.stream_id, st.acq_id)
                st.needs_seal = True
                a.seal_segment(st.sid, "eoa")
                st.needs_seal = False
                st.acq_id, st.sid, st.next_seq = m.new_acq(), None, 1
                m.count("seal")
            elif r < 0.92:
                data = rng.randbytes(rng.randint(0, 100_000))
                req = [rng.choice(list(m.products))] if m.products and rng.random() < 0.5 else []
                h, fd = p.begin_product("det.ships", "DERIVED", rng.randint(1, 50), requires=req)
                with os.fdopen(fd, "wb") as f:
                    f.write(data)
                sha = hashlib.sha256(data).digest()
                pid = p.commit(h, sha, {"extra": {"n": len(data)}})
                m.products[pid] = sha
                m.unverified_products.add(pid)
                m.count("commit")
            elif r < 0.96:
                h, fd = p.begin_product("mask.cloud", "L1", 1)
                os.write(fd, b"abandoned")
                os.close(fd)
                p.abort(h)
                m.count("abort")
            else:
                recs = [{"mission_time_ns": i * 1000, "q": [0.1, 0.2, 0.3, 0.9]}
                        for i in range(rng.randint(1, 60))]
                body_pid = sup.put_ancillary(rng.randint(1, 50), "anc.attitude", recs)
                m.products[body_pid] = b""  # sha not known client-side; existence checked
                m.unverified_products.add(body_pid)
                m.count("ancillary")
    except (OSError, ConnectionError, StoreError, ValueError):
        return  # the store died under us: whatever was not acknowledged may be lost
    finally:
        for c in (a, p, sup):
            c.close()


def verify(s: StoreProc, m: Model, full: bool) -> None:
    pids = set(m.products) if full else set(m.unverified_products)
    acqs = set(m.frames) if full else set(m.unverified_acqs)
    with s.client("console_ro") as ro:
        for pid in sorted(pids):
            manifest, _raw, fd = ro.open(pid)
            os.close(fd)
            if m.products[pid]:
                assert manifest["sha256"] == m.products[pid], f"acked product {pid:#x} changed"
        for stream_id, acq in sorted(acqs):
            stored: list[int] = []
            for row in ro.query(acq_id=acq):
                if row["level"] in ("L0", "CAL") and \
                        _stream_of(row["type"]) == stream_id:
                    stored += product_idx_seqs(s.root, ro, row["product_id"])
            assert len(stored) == len(set(stored)), f"acq {acq}: a frame stored twice"
            missing = m.frames[(stream_id, acq)] - set(stored)
            assert not missing, \
                f"acq {acq} stream {stream_id}: acked frames lost {sorted(missing)[:10]}"
    m.unverified_products.clear()
    m.unverified_acqs.clear()


def _stream_of(t: str) -> int:
    return {"sar.l0.echo": ids.OE_STREAM_SAR0, "msi.l0.lines": ids.OE_STREAM_MSI0}.get(t, -1)


def test_kill9_iterations(tmp_path: Path) -> None:
    rng = random.Random(SEED)
    s = StoreProc(tmp_path, {"store": {"segment_max_bytes": 1 << 20, "journal_max_bytes": 1 << 18}})
    ring = FakeRing(tmp_path / "ring", slots=16, slot_size=32768)
    m = Model(rng=rng, streams={sid: Stream(sid, 0) for sid in STREAMS})
    for st in m.streams.values():
        st.acq_id = m.new_acq()
    recovery: list[dict[str, Any]] = []
    fired: dict[str, int] = {}
    armed_not_fired = 0
    died_in_boot = 0

    for it in range(ITERATIONS):
        point = rng.choice(POINTS) if rng.random() < 0.5 else None
        env = {"OE_FAULT_CRASH_POINT": point, "OE_FAULT_CRASH_NTH": str(rng.randint(1, 4))} \
            if point else {}
        s.spawn(env)
        try:
            rep = s.wait_ready()
        except RuntimeError:
            # Killed during boot (boot.after_count, or a crash point inside recovery).
            died_in_boot += 1
            fired[point or "?"] = fired.get(point or "?", 0) + 1
            rep = s.start()
            point = None
        recovery.append({"it": it, **{k: rep.get(k) for k in (
            "duration_ms", "segments_recovered", "segments_dropped", "frames_dropped",
            "orphans_deleted", "index_rows_fixed", "journal_truncated", "quarantined",
            "boot_count")}})
        assert rep.get("quarantined") == 0, f"iteration {it}: recovery quarantined {rep}"
        verify(s, m, full=False)
        r = fsck(s.root, s.pubkey, deep=True)
        assert r.ok, f"iteration {it}: fsck failed after recovery: {r.errors[:5]}"

        stop = threading.Event()
        t = threading.Thread(target=workload, args=(s, ring, m, stop), daemon=True)
        t.start()
        assert s.proc is not None
        if point:
            try:
                s.proc.wait(timeout=3.0)
                fired[point] = fired.get(point, 0) + 1
            except Exception:
                armed_not_fired += 1
        else:
            time.sleep(rng.uniform(0.02, 0.4))
        s.kill9()
        stop.set()
        t.join(timeout=15)
        assert not t.is_alive(), "workload hung after the store died"

    # Final: recover, verify everything ever acked, stop cleanly, fsck the stopped store.
    rep = s.start()
    verify(s, m, full=True)
    assert s.stop() == 0
    final = fsck(s.root, s.pubkey, deep=True)
    assert final.ok, final.errors[:10]

    durs = [r["duration_ms"] for r in recovery]
    summary = {
        "iterations": ITERATIONS, "seed": SEED, "ops": m.ops,
        "acked_products": len(m.products), "acked_frames": sum(map(len, m.frames.values())),
        "crash_points_fired": fired, "armed_not_reached": armed_not_fired,
        "died_during_boot": died_in_boot,
        "recovery_ms": {"min": min(durs), "median": statistics.median(durs),
                        "p95": sorted(durs)[int(0.95 * len(durs)) - 1], "max": max(durs)},
        "segments_recovered": sum(r["segments_recovered"] or 0 for r in recovery),
        "frames_dropped_torn": sum(r["frames_dropped"] or 0 for r in recovery),
        "orphans_deleted": sum(r["orphans_deleted"] or 0 for r in recovery),
        "index_rows_fixed": sum(r["index_rows_fixed"] or 0 for r in recovery),
        "final_fsck": final.stats,
    }
    out = os.environ.get("OE_FAULT_REPORT")
    if out:
        Path(out).write_text(json.dumps({"summary": summary, "recoveries": recovery}, indent=1))
    print(json.dumps(summary, indent=1))
    assert m.ops.get("append", 0) > 0 and m.ops.get("commit", 0) > 0
