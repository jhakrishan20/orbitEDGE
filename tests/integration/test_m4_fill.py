"""M4 gate: scripted fill Green -> Amber -> Red -> Black with exactly the §6.7 actions;
R0 still writable at Black; an unsigned or wrongly signed policy is rejected; a pin survives
Amber and Red. Every eviction is journaled with its reason (fsck I6/I7 at the end).

The store runs with a signed test policy: capacity 16 MiB, reserve 1 MiB (usable 15 MiB),
the default thresholds (70/85/95 %) and quotas R0 5 %, R1 30 %, R2 50 %, R3 10 %, R4 5 %.
A UDP socket stands in for the FC's rx endpoint and records REQ_NO_L0_ACQ / REFUSE_ACQ.
"""
from __future__ import annotations

import os
import socket
import threading
import time
from pathlib import Path
from typing import Any

import cbor2
import pytest
from store_harness import FakeRing, StoreProc, open_segment, signed, store_prereq

from orbitedge.contracts import ids
from orbitedge.sdk.store_client import StoreError
from orbitedge.tools.fsck import fsck

pytestmark = pytest.mark.skipif(bool(store_prereq()), reason=store_prereq() or "")

MiB = 1 << 20
FRAME = 60_000            # L0 payload per frame -> 61,440 B record (4 KiB aligned)
FRAMES_PER_SEG = 17       # ~1.0 MiB per L0 product


class FakeFc:
    def __init__(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.settimeout(0.1)
        self.addr = f"127.0.0.1:{self.sock.getsockname()[1]}"
        self.msgs: list[dict[str, Any]] = []
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._loop, daemon=True)
        self._t.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.msgs.append(cbor2.loads(self.sock.recvfrom(65535)[0]))
            except (TimeoutError, OSError):
                continue

    def saw(self, t: str, active: bool) -> bool:
        return any(m.get("t") == t and m.get("active") is active for m in list(self.msgs))

    def close(self) -> None:
        self._stop.set()
        self._t.join(timeout=2)
        self.sock.close()


def wait_for(pred: Any, what: str, timeout: float = 10.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


class Rig:
    def __init__(self, tmp: Path) -> None:
        self.fc = FakeFc()
        self.s = StoreProc(tmp, {"fc": {"rx_addr": self.fc.addr}},
                           policy={"capacity_bytes": 16 * MiB, "reserve_bytes": 1 * MiB,
                                   "quotas": {"R0": 0.05, "R1": 0.30, "R2": 0.50,
                                              "R3": 0.10, "R4": 0.05}})
        self.s.start()
        self.ring = FakeRing(tmp / "ring", slots=16, slot_size=65536)
        self.plugin = self.s.client("plugin")
        self.adapter = self.s.client("adapter")
        self.dl = self.s.client("downlink")
        self.gc = self.s.client("ground_cmd")
        self.ro = self.s.client("console_ro")
        self.ro.subscribe(["pressure", "state_changed"])
        self.events: list[dict[str, Any]] = []
        self.next_acq = 100
        self.closed = False

    def drain(self) -> list[dict[str, Any]]:
        while (e := self.ro.next_event(0.01)) is not None:
            self.events.append(e)
        return self.events

    def levels_seen(self) -> list[str]:
        return [e["level"] for e in self.drain() if e.get("event") == "pressure"]

    def usage(self) -> dict[str, Any]:
        return self.ro.usage()

    def staged(self, level: str, size: int, acq: int = 1, requires: list[int] | None = None
               ) -> tuple[int, bytes]:
        import hashlib
        data = os.urandom(size)
        h, fd = self.plugin.begin_product(f"test.{level.lower()}", level, acq, requires=requires)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        sha = hashlib.sha256(data).digest()
        return self.plugin.commit(h, sha), sha

    def l0(self, frames: int = FRAMES_PER_SEG) -> tuple[int, int]:
        self.next_acq += 1
        acq = self.next_acq
        sid = open_segment(self.adapter, self.ring, ids.OE_STREAM_SAR0, acq)
        for seq in range(1, frames + 1):
            hdr, off, payload = self.ring.frame(ids.OE_STREAM_SAR0, acq, seq, FRAME)
            self.adapter.append_frame(sid, hdr, off, len(payload))
        pid = self.adapter.seal_segment(sid, "eoa")
        assert pid is not None
        return pid, acq

    def state(self, pid: int) -> str:
        m = {r["product_id"]: r for r in self.ro.query(limit=500)}
        return str(m[pid]["state"])

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        for c in (self.plugin, self.adapter, self.dl, self.gc, self.ro):
            c.close()
        self.fc.close()


@pytest.fixture
def rig(tmp_path: Path):
    r = Rig(tmp_path)
    yield r
    r.close()
    r.s.stop()


def test_fill_green_amber_red_black(rig: Rig) -> None:
    u = rig.usage()
    usable = u["usable"]
    assert usable == 15 * MiB and u["pressure"] == "green" and u["policy_version"] == 1
    assert (rig.s.root / "reserve" / "reserve.bin").stat().st_size == 1 * MiB

    # ---------------- Green: GC deletes EVICTABLE (an ACKed product), nothing else moves.
    r4 = [rig.staged("SCRATCH", 200_000)[0] for _ in range(3)]
    pinned_r4 = r4[0]
    rig.gc.pin(product_id=pinned_r4, reason="keep scratch")
    rejected, rejected_acq = rig.l0()
    r2 = [rig.l0()[0] for _ in range(5)]
    pinned_r2 = r2[0]
    with rig.s.client("pipeline") as pipe:
        for i, pid in enumerate(r2):
            pipe.set_priority(pid, 20 + 10 * i, "test ordering")
        pipe.set_priority(pinned_r2, 1, "lowest, but pinned")
        pipe.tag_acquisition(rejected_acq, ["rejected_scene"])
    rig.gc.pin(product_id=pinned_r2, reason="keep raw")
    acked, acked_sha = rig.staged("L1", 500_000)
    for to in ("QUEUED", "TRANSMITTING", "TRANSMITTED"):
        rig.dl.set_state(acked, to, "pass 1")
    with pytest.raises(StoreError) as e:
        rig.gc.set_state(acked, "ACKED", "ack", sha256=b"\0" * 32)
    assert e.value.code == "E_HASH"
    rig.gc.set_state(acked, "ACKED", "ack", sha256=acked_sha)
    wait_for(lambda: rig.state(acked) == "DELETED", "ACKED -> EVICTABLE -> DELETED (GC)")
    assert rig.state(rejected) == "STORED"  # grace period (mission time) not over at Green
    assert rig.usage()["pressure"] == "green"

    # ---------------- Amber (>= 70%): drop R4, evict rejected_scene R2 immediately.
    r1 = []

    def below_amber() -> bool:
        # Amber eviction runs as soon as fill crosses 70% and can pull it back under before
        # we re-read it, so also stop on the (sticky) Amber eviction counter.
        u = rig.usage()
        return u["fill"] < 0.70 and "pressure_amber_r4" not in u["evictions_by_reason"]

    while below_amber():
        r1.append(rig.staged("L1", 450_000)[0])
    wait_for(lambda: "amber" in rig.levels_seen(), "pressure amber")
    wait_for(lambda: rig.state(rejected) == "DELETED", "rejected_scene R2 evicted at Amber")
    assert all(rig.state(p) == "DELETED" for p in r4[1:]), "unpinned R4 dropped at Amber"
    assert rig.state(pinned_r4) == "STORED", "pin survives Amber"
    assert rig.state(pinned_r2) == "STORED"
    ev = rig.usage()["evictions_by_reason"]
    assert ev.get("pressure_amber_r4") == 2 and ev.get("rejected_scene") == 1
    assert not rig.fc.saw("REQ_NO_L0_ACQ", True), "no FC signal below Red"
    assert all(rig.state(p) == "STORED" for p in r1), "R1 untouched at Amber"

    # ---------------- Red (>= 85%): evict unacked R2 by lowest priority; REQ_NO_L0_ACQ to FC.
    more_r2 = []
    while rig.usage()["fill"] < 0.80:
        more_r2.append(rig.l0()[0])
    anc = None
    while rig.usage()["fill"] < 0.85:
        anc = rig.staged("ANC", 300_000)[0]
    wait_for(lambda: "red" in rig.levels_seen(), "pressure red")
    wait_for(lambda: rig.fc.saw("REQ_NO_L0_ACQ", True), "REQ_NO_L0_ACQ sent to the FC")
    wait_for(lambda: rig.usage()["fill"] < 0.85, "Red eviction brings the fill under Red")
    evicted = [p for p in r2 + more_r2 if rig.state(p) == "DELETED"]
    assert evicted, "Red evicts unacked R2"
    survivors = [p for p in r2 + more_r2 if rig.state(p) != "DELETED"]
    assert pinned_r2 in survivors, "pin survives Red (despite the lowest priority)"
    # lowest priority first: every evicted R2 ranks below every unpinned survivor.
    prio = {r["product_id"]: r["priority"] for r in rig.ro.query(limit=500)}
    unpinned = [p for p in survivors if p != pinned_r2]
    assert max(prio[p] for p in evicted) <= min(prio[p] for p in unpinned)
    assert all(rig.state(p) == "STORED" for p in r1), "R1 kept: allow_unacked_r1_eviction false"
    assert rig.usage()["evictions_by_reason"].get("pressure_red_r2") == len(evicted)
    assert rig.state(pinned_r4) == "STORED", "pin survives Red"
    wait_for(lambda: rig.fc.saw("REQ_NO_L0_ACQ", False), "REQ_NO_L0_ACQ cleared after Red")

    # ---------------- Black (> 95% or reserve touched): only R0 + journal; reserve released;
    # open_segment E_NOSPACE; FC told to refuse acquisitions.
    for p in survivors:
        rig.gc.pin(product_id=p, reason="hold all raw")
    # R0 quota = 5 % of 15 MiB = 786,432 B; four 250 kB alerts go past it into the reserve
    # (still admitted: the R0 limit is quota + reserve), which is Black by definition.
    r0 = [rig.staged("DERIVED", 250_000)[0] for _ in range(4)]
    wait_for(lambda: "black" in rig.levels_seen(), "pressure black event")
    wait_for(lambda: rig.fc.saw("REFUSE_ACQ", True), "REFUSE_ACQ sent to the FC")
    assert not (rig.s.root / "reserve" / "reserve.bin").exists(), "reserve released at Black"
    with pytest.raises(StoreError) as e:
        open_segment(rig.adapter, rig.ring, ids.OE_STREAM_MSI0, 999)
    assert e.value.code == "E_NOSPACE"
    with pytest.raises(StoreError) as e:
        rig.plugin.begin_product("x.l1", "L1", 1)
    assert e.value.code == "E_NOSPACE"
    with pytest.raises(StoreError) as e:
        rig.plugin.begin_product("x.anc", "ANC", 1)
    assert e.value.code == "E_NOSPACE"
    alert, _ = rig.staged("DERIVED", 50_000)  # R0 still writable at Black
    assert rig.state(alert) == "STORED"
    assert all(rig.state(p) != "DELETED" for p in survivors), "pins hold at Black too"
    assert rig.usage()["pressure"] == "black"

    # ---------------- Leaving Black: an authenticated ground DELETE frees R0; reserve back.
    for p in r0:
        rig.gc.delete(product_id=p, reason="operator frees space")
    wait_for(lambda: rig.usage()["pressure"] != "black", "pressure leaves Black")
    wait_for(lambda: (rig.s.root / "reserve" / "reserve.bin").exists(), "reserve re-allocated")
    wait_for(lambda: rig.fc.saw("REFUSE_ACQ", False), "REFUSE_ACQ cleared")
    level_before = rig.usage()["pressure"]

    # Everything above is journaled: a restart rebuilds the same state, and fsck (I1-I7)
    # accepts every eviction and deletion on the stopped store.
    rig.close()
    rig.s.stop()
    rep = rig.s.start()
    assert rep.get("index_rows_fixed") == 0, rep
    with rig.s.client("console_ro") as ro:
        u2 = ro.usage()
        assert u2["pressure"] == level_before and u2["policy_version"] == 1
        states = {r["product_id"]: r["state"] for r in ro.query(limit=500)}
    assert states[pinned_r2] == "STORED" and states[pinned_r4] == "STORED"
    assert states[rejected] == "DELETED" and states[acked] == "DELETED"
    rig.s.stop()
    r = fsck(rig.s.root, rig.s.pubkey, deep=True)
    assert r.ok, r.errors[:10]
    assert r.stats["deleted"] >= len(evicted) + len(r0) + 4
    del anc


def test_policy_signature_and_version_checks(rig: Rig, tmp_path: Path) -> None:
    from orbitedge.tools import sign_policy
    good_v2 = signed(rig.s, {"policy_version": 2, "pressure": {"amber": 0.6}})
    body = cbor2.loads(good_v2)["policy"]
    with rig.s.client("ground_cmd") as g:
        with pytest.raises(StoreError) as e:   # unsigned
            g.apply_policy(policy_cbor=body)
        assert e.value.code == "E_POLICY"
        other = sign_policy.load_key(tmp_path / "other_key")   # signed by the wrong key
        with pytest.raises(StoreError) as e:
            g.apply_policy(sign_policy.sign(cbor2.loads(body), other))
        assert e.value.code == "E_POLICY"
        tampered = bytearray(body)
        tampered[-3] ^= 0x01                    # one bit flipped after signing
        with pytest.raises(StoreError) as e:
            g.apply_policy(policy_cbor=bytes(tampered), signature=cbor2.loads(good_v2)["signature"])
        assert e.value.code == "E_POLICY"
        with pytest.raises(StoreError) as e:   # replay of an older/equal version
            g.apply_policy(signed(rig.s, {"policy_version": 1, "max_retries": 9}))
        assert e.value.code == "E_POLICY"
        assert g.apply_policy(good_v2) == 2
        assert g.apply_policy(good_v2) == 2     # idempotent re-send
    with rig.s.client("plugin") as p:
        with pytest.raises(StoreError) as e:
            p.apply_policy(good_v2)
        assert e.value.code == "E_PERM"
    assert rig.usage()["policy_version"] == 2
    # The applied policy persists across a restart (state/policy.cbor, verified again).
    rig.close()
    rig.s.stop()
    rig.s.start()
    with rig.s.client("console_ro") as ro:
        u = ro.usage()
        assert u["policy_version"] == 2 and u["pressure"] == "green"
    rig.s.stop()
    rep = fsck(rig.s.root, rig.s.pubkey)
    assert rep.ok, rep.errors[:10]
    assert rep.stats["policy_versions"] == [1, 2]
