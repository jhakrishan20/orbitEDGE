"""M7 regression: after kill -9 mid-segment and recovery, every live product of the
acquisition (recovered segment, continuation segment, ancillary) can be opened."""
from __future__ import annotations

import os
from pathlib import Path

import pytest
from tests.integration.store_harness import FakeRing, StoreProc, open_segment, store_prereq

pytestmark = pytest.mark.skipif(store_prereq() is not None, reason=str(store_prereq()))

ACQ = (1 << 48) | (1 << 24) | 7


def _append(a, sid: int, ring: FakeRing, stream: int, seqs: range) -> None:
    for s in seqs:
        hdr, off, _ = ring.frame(stream, ACQ, s, 4096)
        assert a.append_frame(sid, hdr, off, 4096)


def test_products_openable_after_kill_mid_segment(tmp_path: Path) -> None:
    st = StoreProc(tmp_path)
    st.start()
    ring = FakeRing(tmp_path / "ring.bin")
    a = st.client("adapter")
    sid = open_segment(a, ring, 1, ACQ)
    _append(a, sid, ring, 1, range(0, 8))
    sup = st.client("supervisor")
    sup.put_ancillary(ACQ, "anc.orbit", [{"mission_time_ns": 5, "lat_deg": 1.0}])
    st.kill9()
    st.start()
    a = st.client("adapter")
    sid = open_segment(a, ring, 1, ACQ)
    _append(a, sid, ring, 1, range(8, 16))
    c = st.client("pipeline")
    for sealed in (False, True):   # while the continuation is still open, then after
        if sealed:
            a.seal_segment(sid, "eoa")
        rows = c.query(acq_id=ACQ)
        assert len(rows) >= 2 + sealed, rows
        for r in rows:
            try:
                _m, _raw, fd = c.open(int(r["product_id"]))
            except Exception as e:
                raise AssertionError(f"open {r}: {e}") from e
            os.close(fd)
    assert st.stop() == 0
