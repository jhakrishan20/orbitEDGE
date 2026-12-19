"""oe-stored over its real sockets (BRIEF §6.4): roles, L0 ops with ring fd passing, staged
commit (hash check, abort, producer death), ancillary, query/open/subscribe/usage, restart
after kill -9, and an fsck that is clean — and that catches tampering.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest
from store_harness import FakeRing, StoreProc, open_segment, product_idx_seqs, store_prereq

from orbitedge.contracts import ids
from orbitedge.sdk.store_client import StoreError
from orbitedge.tools.fsck import fsck

pytestmark = pytest.mark.skipif(bool(store_prereq()), reason=store_prereq() or "")


@pytest.fixture
def store(tmp_path: Path):
    s = StoreProc(tmp_path)
    s.start()
    yield s
    s.stop()


def _check_fsck(s: StoreProc, **kw) -> None:
    rep = fsck(s.root, s.pubkey, deep=True, **kw)
    assert rep.ok, rep.errors


def test_roles_are_enforced(store: StoreProc, tmp_path: Path) -> None:
    ring = FakeRing(tmp_path / "ring")
    with store.client("plugin") as c:
        with pytest.raises(StoreError) as e:
            open_segment(c, ring, ids.OE_STREAM_SAR0, 1)
        assert e.value.code == "E_PERM"
    with store.client("console_ro") as c:
        with pytest.raises(StoreError) as e:
            c.begin_product("x.y", "L1", 1)
        assert e.value.code == "E_PERM"
        assert c.query() == []
    with store.client("adapter") as c:
        with pytest.raises(StoreError) as e:
            c.put_ancillary(1, "anc.orbit", [{"mission_time_ns": 1}])
        assert e.value.code == "E_PERM"


def test_l0_segment_dedupe_and_read_back(store: StoreProc, tmp_path: Path) -> None:
    ring = FakeRing(tmp_path / "ring")
    sent: dict[int, bytes] = {}
    with store.client("adapter") as a, store.client("console_ro") as ro:
        ro.subscribe(["committed"])
        sid = open_segment(a, ring, ids.OE_STREAM_MSI0, 77)
        assert open_segment(a, ring, ids.OE_STREAM_MSI0, 77) == sid  # idempotent
        for seq in range(1, 21):
            hdr, off, payload = ring.frame(ids.OE_STREAM_MSI0, 77, seq, 1000 + 97 * seq)
            assert a.append_frame(sid, hdr, off, len(payload))
            sent[seq] = payload
        hdr, off, payload = ring.frame(ids.OE_STREAM_MSI0, 77, 5, 1000 + 97 * 5)
        assert a.append_frame(sid, hdr, off, len(payload)) is False  # duplicate re-send
        pid = a.seal_segment(sid, "eoa")
        assert pid is not None
        ev = ro.next_event(5.0)
        assert ev and ev["event"] == "committed" and ev["product"]["product_id"] == pid
        rows = ro.query(acq_id=77)
        assert [r["product_id"] for r in rows] == [pid]
        assert rows[0]["type"] == "msi.l0.lines" and rows[0]["level"] == "L0"
        manifest, data = ro.read_product(pid)
        assert manifest["extra"]["frames"] == 20 and manifest["extra"]["seal_reason"] == "eoa"
        assert hashlib.sha256(data).digest() == manifest["sha256"]
        # Every frame is stored byte-exact behind its 88-byte header, 4 KiB aligned.
        off = 0
        for seq in range(1, 21):
            n = len(sent[seq])
            assert data[off + 88: off + 88 + n] == sent[seq]
            off += (88 + n + 4095) // 4096 * 4096
        assert product_idx_seqs(store.root, ro, pid) == list(range(1, 21))
    store.stop()
    _check_fsck(store)


def test_staged_commit_hash_abort_and_producer_death(store: StoreProc) -> None:
    with store.client("plugin") as p:
        h, fd = p.begin_product("det.ships", "DERIVED", 5)
        os.write(fd, b"ships!")
        os.close(fd)
        with pytest.raises(StoreError) as e:
            p.commit(h, b"\0" * 32)
        assert e.value.code == "E_HASH"
        h, fd = p.begin_product("det.ships", "DERIVED", 5)
        os.write(fd, b"ships!")
        os.close(fd)
        pid = p.commit(h, hashlib.sha256(b"ships!").digest(),
                       {"priority": 3.5, "extra": {"n_detections": 2},
                        "time": {"start_ns": 10, "end_ns": 20, "time_base_version": 1}})
        m, data = p.read_product(pid)
        assert data == b"ships!" and m["priority_initial"] == 3.5 and m["level"] == "DERIVED"
        assert m["retention_class"] == "R0" and m["extra"] == {"n_detections": 2}
        with pytest.raises(StoreError) as e:
            p.begin_product("x.y", "L1", 5, requires=[123456])
        assert e.value.code == "E_NOENT"
        h, fd = p.begin_product("mask.cloud", "L1", 5, requires=[pid])
        os.close(fd)
        p.abort(h)
    # A producer that dies mid-write leaves no staging residue.
    p2 = store.client("pipeline")
    _h, fd = p2.begin_product("msi.l1.toa", "L1", 5)
    os.write(fd, b"x" * 10000)
    os.close(fd)
    p2.close()
    with store.client("console_ro") as ro:
        ro.usage()  # one round trip after the disconnect was processed
    assert list((store.root / "staging").iterdir()) == []
    with store.client("supervisor") as sup:
        anc = sup.put_ancillary(5, "anc.orbit", [{"mission_time_ns": 100, "x": 1.5},
                                                {"mission_time_ns": 200, "x": 2.5}])
        m, _ = sup.read_product(anc)
        assert m["level"] == "ANC" and m["time"]["start_ns"] == 100 and m["time"]["end_ns"] == 200
        u = sup.usage()
        assert u["products"] == 2 and u["pressure"] == "Green" and u["by_class"]["R3"] > 0
    store.stop()
    _check_fsck(store)


def test_kill9_mid_segment_then_recovery(tmp_path: Path) -> None:
    s = StoreProc(tmp_path)
    s.start()
    ring = FakeRing(tmp_path / "ring")
    with s.client("adapter") as a:
        sid = open_segment(a, ring, ids.OE_STREAM_SAR0, 9)
        for seq in range(1, 11):
            hdr, off, payload = ring.frame(ids.OE_STREAM_SAR0, 9, seq, 30000)
            a.append_frame(sid, hdr, off, len(payload))
    s.kill9()
    rep = s.start()
    assert rep["segments_recovered"] == 1 and rep["boot_count"] == 2
    with s.client("adapter") as a, s.client("console_ro") as ro:
        rows = ro.query(acq_id=9)
        assert len(rows) == 1 and "truncated" in rows[0]["quality_flags"]
        assert product_idx_seqs(s.root, ro, rows[0]["product_id"]) == list(range(1, 11))
        # The adapter reconnects and re-sends from seq 8: 8..10 are duplicates, 11.. new.
        sid = open_segment(a, ring, ids.OE_STREAM_SAR0, 9)
        written = []
        for seq in range(8, 15):
            hdr, off, payload = ring.frame(ids.OE_STREAM_SAR0, 9, seq, 30000)
            written.append(a.append_frame(sid, hdr, off, len(payload)))
        assert written == [False] * 3 + [True] * 4
        a.seal_segment(sid, "eoa")
        assert len(ro.query(acq_id=9)) == 2
    assert s.stop() == 0
    _check_fsck(s)


def test_fsck_detects_tampering(store: StoreProc) -> None:
    with store.client("plugin") as p:
        h, fd = p.begin_product("det.ships", "DERIVED", 6)
        os.write(fd, b"original")
        os.close(fd)
        pid = p.commit(h, hashlib.sha256(b"original").digest())
    store.stop()
    _check_fsck(store)
    obj = next((store.root / "objects").rglob(f"{pid:016x}.bin"))
    obj.write_bytes(b"tampered")  # same size, different bytes
    rep = fsck(store.root, store.pubkey)
    assert not rep.ok and any("SHA-256" in e for e in rep.errors)
    (store.root / "objects" / "DERIVED" / "stray.bin").write_bytes(b"?")
    rep = fsck(store.root, store.pubkey)
    assert any(e.startswith("I2") for e in rep.errors)
