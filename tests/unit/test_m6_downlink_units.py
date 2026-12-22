"""M6 unit tests: chunk protocol helpers, fast CRC32C, TC authentication, the pass planner,
the downlink state file and ground reassembly."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

import cbor2
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from orbitedge.common import cmdauth
from orbitedge.common.crc32c_np import crc32c as crc_fast
from orbitedge.contracts.crc32c import crc32c as crc_ref
from orbitedge.downlink import protocol as P
from orbitedge.downlink.planner import Candidate, pass_budget, plan_pass
from orbitedge.downlink.state import DownlinkState, Tx

C = 61440


# ---------------------------------------------------------------- CRC32C
def test_crc_known_vector() -> None:
    assert crc_fast(b"123456789") == 0xE3069283


@settings(max_examples=60, deadline=None)
@given(st.binary(min_size=0, max_size=9000))
def test_crc_fast_matches_reference(data: bytes) -> None:
    assert crc_fast(data) == crc_ref(data)


@pytest.mark.parametrize("n", [255, 256, 257, 4096, C - 1, C, C + 1, 3 * C + 17])
def test_crc_fast_matches_reference_at_edges(n: int) -> None:
    data = os.urandom(n)
    assert crc_fast(data) == crc_ref(data)


# ---------------------------------------------------------------- ranges / bitmap
@given(st.sets(st.integers(0, 499)))
def test_ranges_round_trip(idx: set[int]) -> None:
    r = P.to_ranges(sorted(idx))
    assert P.from_ranges(r, 500) == sorted(idx)
    assert all(a <= b for a, b in r)


def test_from_ranges_clamps_and_ignores_junk() -> None:
    assert P.from_ranges([[-5, 2], [8, 1 << 31], "x", [3], [4, "y"]], 10) == [0, 1, 2, 8, 9]


def test_bitmap() -> None:
    b = P.Bitmap(10)
    for i in (0, 3, 9):
        b.set(i)
    assert b.missing() == [1, 2, 4, 5, 6, 7, 8] and b.count() == 3
    b.clear(3)
    assert 3 not in b and P.Bitmap(10, b.raw()).raw() == b.raw()


def test_chunk_geometry_and_datagram_limit() -> None:
    assert P.n_chunks(0, C) == 1 and P.n_chunks(C, C) == 1 and P.n_chunks(C + 1, C) == 2
    assert P.chunk_span(1, C + 5, C) == (C, 5)
    pkt = P.chunk_pkt(1 << 60, 7, 3, 9, os.urandom(C))
    assert len(pkt) <= P.MAX_DATAGRAM
    m = cbor2.loads(pkt)
    assert m["crc32c"] == crc_ref(m["data"]) and m["len"] == C
    with pytest.raises(ValueError):
        P.check_chunk_bytes(65536)


# ---------------------------------------------------------------- TC auth
def test_cmdauth_sign_verify_and_tamper(tmp_path: Path) -> None:
    key = cmdauth.load_key(tmp_path / "k", create=True)
    assert cmdauth.load_key(tmp_path / "k") == key and len(key) == 32
    msg = cmdauth.sign(key, {"t": "ACK", "product_id": 5, "sha256": b"\1" * 32})
    assert cmdauth.verify(key, msg)
    assert not cmdauth.verify(key, {**msg, "product_id": 6})
    assert not cmdauth.verify(os.urandom(32), msg)
    assert not cmdauth.verify(key, {k: v for k, v in msg.items() if k != "hmac"})


# ---------------------------------------------------------------- planner
def cand(pid: int, rc: str, prio: float, size: int, type: str = "x.y",
         resend: bool = False, unsent: int | None = None) -> Candidate:
    n = P.n_chunks(size, C)
    return Candidate(pid, rc, prio, type, C, size, n if unsent is None else unsent, 512,
                     resend)


def test_plan_order_r0_alerts_manifests_then_data() -> None:
    cs = [cand(1, "R1", 150, 8 << 20), cand(2, "R0", 1050, 20_000, "det.ships"),
          cand(3, "R0", 1050, 60_000, "alert.ship"), cand(4, "R1", 120, 6 << 20),
          cand(5, "R2", 500, 1 << 20)]
    plan = plan_pass(cs, 100 << 20, 100 << 20, ("alert.",))
    kinds = [(i.kind, i.product_id) for i in plan.items]
    assert kinds == [("full", 3), ("full", 2), ("manifest", 5), ("manifest", 1),
                     ("manifest", 4), ("data", 5), ("data", 1), ("data", 4)]


def test_plan_skips_what_does_not_fit_and_packs_smaller() -> None:
    cs = [cand(1, "R1", 150, 8 << 20), cand(2, "R1", 140, 12 << 20), cand(3, "R1", 130, 1 << 20)]
    budget = 10 << 20
    plan = plan_pass(cs, budget, budget * 3)
    assert plan.products == [1, 3] and plan.waiting == [2] and plan.planned_bytes <= budget


def test_plan_partial_only_for_products_larger_than_a_pass() -> None:
    big = cand(1, "R1", 150, 50 << 20)
    plan = plan_pass([big, cand(2, "R1", 100, 1 << 20)], 10 << 20, 10 << 20)
    assert plan.partial == [1] and plan.items[-1].max_chunks is not None
    assert plan.planned_bytes <= 10 << 20


def test_plan_resend_is_a_full_item_with_its_missing_chunks_only() -> None:
    c = cand(1, "R1", 100, 8 << 20, resend=True, unsent=3)
    plan = plan_pass([c], 1 << 20, 1 << 20)
    assert [(i.kind, i.product_id) for i in plan.items] == [("full", 1)]


def test_pass_budget() -> None:
    assert pass_budget(1000.0, 0, 10_000_000_000, 0.9) == 9000


# ---------------------------------------------------------------- state file
def test_state_round_trip(tmp_path: Path) -> None:
    s = DownlinkState(passes_completed=4, last_closed_pass=7)
    t = Tx.new(11, 3 * C + 1, C, b"\2" * 32)
    t.sent.set(1)
    t.retries, t.transmitted_pass, t.flagged = 2, 3, True
    s.tx[11] = t
    path = tmp_path / "dl" / "state.cbor"
    s.save(path)
    r = DownlinkState.load(path)
    assert r.passes_completed == 4 and r.last_closed_pass == 7
    u = r.tx[11]
    assert u.total == 4 and u.unsent() == [0, 2, 3] and u.retries == 2 and u.flagged
    assert u.transmitted_pass == 3 and u.sha256 == b"\2" * 32


# ---------------------------------------------------------------- reassembly
def _signed_manifest(data: bytes, pid: int = 9) -> tuple[bytes, bytes]:
    from nacl.signing import SigningKey
    sk = SigningKey.generate()
    body = {"product_id": pid, "acq_id": 1, "type": "msi.l1.toa", "level": "L1",
            "parents": {"requires": [], "derived_from": []}, "size": len(data),
            "sha256": hashlib.sha256(data).digest(), "retention_class": "R1"}
    sig = sk.sign(cbor2.dumps(body, canonical=True)).signature
    return cbor2.dumps({**body, "signature": sig}, canonical=True), bytes(sk.verify_key)


def test_reassembly_nak_then_verify(tmp_path: Path) -> None:
    from orbitedge.ground.gateway.reassembly import Receiver, VerifyError
    data = os.urandom(3 * C + 100)
    man, pub = _signed_manifest(data)
    rx = Receiver(tmp_path, C, max_ranges=8)
    total = P.n_chunks(len(data), C)

    def chunk(i: int, corrupt: bool = False) -> dict:
        off, ln = P.chunk_span(i, len(data), C)
        m = cbor2.loads(P.chunk_pkt(9, 1, i, total, data[off: off + ln]))
        if corrupt:
            m["data"] = b"\0" + m["data"][1:]
        return m

    eof = cbor2.loads(P.eof_pkt(9, hashlib.sha256(data).digest()))
    assert rx.on_packet(eof) == [("nak", 9, [[0, 1 << 31]])]   # knows nothing yet
    rx.on_packet(cbor2.loads(P.manifest_pkt(9, man)))
    for i in (0, 2):
        rx.on_packet(chunk(i))
    rx.on_packet(chunk(3, corrupt=True))
    assert rx.c["crc_errors"] == 1
    assert rx.on_packet(eof) == [("nak", 9, [[1, 1], [3, 3]])]
    rx.on_packet(chunk(1))
    rx.on_packet(chunk(1))
    rx.on_packet(chunk(3))
    assert rx.c["dup_chunks"] == 1
    act = rx.on_packet(eof)
    assert act[0][0] == "verify"
    with pytest.raises(VerifyError):
        rx.verify(act[0][1], act[0][2], os.urandom(32))   # wrong key -> signature
    assert rx.failed(act[0][1], "signature") == [("nak", 9, [])]
    rx.on_packet(cbor2.loads(P.manifest_pkt(9, man)))
    act = rx.on_packet(eof)
    v = rx.verify(act[0][1], act[0][2], pub)
    assert v.data_path.read_bytes() == data
    rx.verified(v)
    assert rx.on_packet(eof) == [("ack", 9, hashlib.sha256(data).digest())]
