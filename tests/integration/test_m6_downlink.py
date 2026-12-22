"""M6 gate (BRIEF §11): downlink, link, ground and the ACK loop, end to end on real processes.

* R0 first (alerts before other R0), then the manifests of every planned product, then data
  by priority; a product that does not fit the pass budget waits.
* With 1% link loss every product still arrives verified (NAK -> re-send).
* ACK -> ACKED -> EVICTABLE -> DELETED; R0 stays ACKED; nothing unacked is deleted (I6).
* A link cut mid-pass resumes at the next pass from the bitmap (no full resend); so does a
  downlink killed mid-transfer.
* Ack timeout: probe (MANIFEST + EOF) -> the ground re-ACKs; after max_retries the product
  is kept and flagged.
* Telecommands are HMAC-authenticated.
"""
from __future__ import annotations

import os
import socket
import time
from pathlib import Path

import cbor2
import pytest
from m6_harness import M6Rig, MiB, m6_prereq, wait

from orbitedge.common import cmdauth
from orbitedge.common.hk import parse_endpoint
from orbitedge.downlink.protocol import n_chunks

pytestmark = pytest.mark.skipif(m6_prereq() is not None, reason=str(m6_prereq()))

CHUNK = 61440
RATE = 1.0 * MiB          # pass rate, bytes per mission second


@pytest.fixture
def rig(tmp_path: Path):
    r = M6Rig(tmp_path).start()
    yield r
    r.stop()


def _fsck_clean(rig: M6Rig) -> None:
    """Stop every process (cleanly), then check the store offline (I1-I7)."""
    codes = rig.stop()
    assert all(c == 0 for c in codes.values()), codes
    rep = rig.fsck()
    assert rep.ok, rep.errors


def test_r0_first_priority_order_loss_and_ack_loop(rig: M6Rig) -> None:
    rig.link(t="SIM_LINK_SET", loss_pct=1.0)
    det = rig.commit("det.ships", "DERIVED", os.urandom(20_000), priority=1050)
    alert = rig.commit("alert.ship", "DERIVED", rig.alert(), priority=1050)
    a = rig.commit("msi.l1.toa", "L1", os.urandom(8 * MiB), priority=150)
    b = rig.commit("msi.l1.toa", "L1", os.urandom(6 * MiB), priority=120)
    c = rig.commit("sar.l1.quicklook", "L1", os.urandom(4 * MiB), priority=130)
    d = rig.commit("msi.l1.toa", "L1", os.urandom(12 * MiB), priority=110)  # does not fit
    used_before = rig.client("console_ro").usage()["used"]

    # 30 s at 1 MiB/s x 0.9 = 27 MiB: a + b + c + R0 (18 MiB) fit, then d (12 MiB) cannot.
    p = rig.add_pass(in_s=5.0, duration_s=30.0, rate=RATE)
    rig.wait_passes(1, timeout=60)
    want = [alert, det, a, c, b]
    wait(lambda: set(want) <= set(rig.verified_ids()), 20, "every planned product verified")

    # Send order: the alert, then the other R0, then data by priority. (Completion order on
    # the ground can differ under loss: a NAK'd product finishes after its repair.)
    order = rig.events("oe-downlink", "pass_end")[0]["order"]
    assert order == want, (order, want)
    sent = [int(e["product_id"]) for e in rig.events("oe-downlink", "product_transmitted")]
    assert list(dict.fromkeys(sent)) == want, sent
    assert rig.verified_ids()[0] == alert, "the alert is the first product on the ground"
    # Manifests of every planned non-R0 product arrive before any non-R0 data completes.
    man_seq = {int(e["product_id"]): int(e["seq"]) for e in rig.events("oe-ground-gw",
                                                                       "gw_manifest")}
    first_l1 = min(int(e["seq"]) for e in rig.verified() if int(e["product_id"]) in (a, b, c))
    assert all(man_seq[x] < first_l1 for x in (a, b, c)), (man_seq, first_l1)
    assert d not in man_seq, "d was not planned (did not fit the budget)"
    plans = rig.events("oe-downlink", "pass_plan")
    assert d in plans[0]["waiting"]

    # Every product verified bit-for-bit, despite the loss.
    for x in want:
        assert rig.ground_sha(x) == rig.written[x], x
    link = rig.hk("oe-sim-link")
    gw = rig.hk("oe-ground-gw")
    assert link["down_drop_loss"] > 0, link
    assert gw["naks_sent"] > 0 and gw["rx_crc_errors"] == 0, gw
    assert link["down_drop_rate"] == 0, "the downlink paces itself under the link's rate cap"
    assert link["down_drop_closed"] == 0 and link["down_send_errors"] == 0, link
    assert rig.hk("oe-sim-fc")["relay"]["dl_send_errors"] == 0

    # ACK loop: R1 goes ACKED -> EVICTABLE -> DELETED; R0 stays ACKED; d is untouched.
    wait(lambda: all(rig.states().get(x) == "DELETED" for x in (a, b, c)), 15, "L1 evicted")
    st = rig.states()
    assert st[alert] == "ACKED" and st[det] == "ACKED", st
    assert st[d] == "STORED", st
    for x in (a, b, c):
        h = rig.history(x)
        for s in ("QUEUED", "TRANSMITTING", "TRANSMITTED", "ACKED", "EVICTABLE", "DELETED"):
            assert s in h, (x, h)
        assert h.index("ACKED") < h.index("EVICTABLE") < h.index("DELETED")
    assert rig.client("console_ro").usage()["used"] < used_before
    item, _d = rig.item(alert)
    assert item["properties"]["pass_ids"] == [p["pass_id"]] and "preview" in item["assets"]
    _fsck_clean(rig)


def test_link_cut_resumes_next_pass_without_full_resend(rig: M6Rig) -> None:
    big = rig.commit("msi.l1.toa", "L1", os.urandom(20 * MiB), priority=150)
    total = n_chunks(20 * MiB, CHUNK)
    rig.add_pass(in_s=5.0, duration_s=40.0, rate=RATE)
    wait(lambda: rig.hk("oe-ground-gw").get("rx_chunks", 0) >= total * 0.3, 60,
         "30% of the product on the ground")
    rig.link(t="SIM_LINK_CUT", cut=True)
    rig.wait_passes(1, timeout=60)
    assert big not in rig.verified_ids()
    assert rig.states()[big] == "QUEUED", "TRANSMITTING -> QUEUED at LOS"
    sent_pass1 = rig.hk("oe-downlink")["chunks_sent"]
    assert 0.3 * total <= sent_pass1 < total

    rig.link(t="SIM_LINK_CUT", cut=False)
    p2 = rig.add_pass(in_s=2.0, duration_s=40.0, rate=RATE)
    wait(lambda: big in rig.verified_ids(), 60, "product verified after pass 2")
    assert rig.ground_sha(big) == rig.written[big]
    dl = rig.hk("oe-downlink")
    tx = [e for e in rig.events("oe-downlink", "product_transmitted")
          if int(e["product_id"]) == big]
    # Pass 2 sent the remainder plus what the cut swallowed in flight, never the whole thing.
    assert dl["chunks_sent"] - sent_pass1 < total - 0.3 * total + 0.05 * total + 8, dl
    assert tx[-1]["chunks_sent"] < total * 1.1, tx
    item, _ = rig.item(big)
    assert p2["pass_id"] in item["properties"]["pass_ids"]
    assert len(item["properties"]["pass_ids"]) == 2
    _fsck_clean(rig)


def test_downlink_killed_mid_transfer_resumes_from_bitmap(rig: M6Rig) -> None:
    big = rig.commit("msi.l1.toa", "L1", os.urandom(20 * MiB), priority=150)
    total = n_chunks(20 * MiB, CHUNK)
    rig.add_pass(in_s=5.0, duration_s=60.0, rate=RATE)
    wait(lambda: rig.hk("oe-ground-gw").get("rx_chunks", 0) >= total * 0.4, 60,
         "40% of the product on the ground")
    rig.kill9_downlink()
    rig.start_downlink()
    wait(lambda: big in rig.verified_ids(), 60, "product verified after the restart")
    assert rig.ground_sha(big) == rig.written[big]
    gw = rig.hk("oe-ground-gw")
    # Only chunks since the last checkpoint (250 ms at the pass rate) may come twice.
    assert gw["rx_dup_chunks"] < 0.1 * total, gw
    assert "TRANSMITTING" in rig.history(big)
    _fsck_clean(rig)


def test_ack_timeout_probe_then_flag_never_delete(tmp_path: Path) -> None:
    rig = M6Rig(tmp_path, policy={"ack_timeout_passes": 1, "max_retries": 1}).start()
    try:
        a = rig.commit("msi.l1.toa", "L1", os.urandom(2 * MiB), priority=150)
        total = n_chunks(2 * MiB, CHUNK)
        # Pass 1: the product goes down; nothing the ground says (ACK, or a NAK if a
        # datagram was lost) gets back up.
        rig.link(t="SIM_LINK_SET", uplink_loss_pct=100.0)
        rig.add_pass(in_s=3.0, duration_s=10.0, rate=RATE)
        rig.wait_passes(1, timeout=40)
        assert rig.states()[a] == "QUEUED", rig.states()
        assert rig.hk("oe-downlink")["ack_timeouts"] == 1
        assert rig.hk("oe-downlink")["chunks_sent"] == total
        had = rig.hk("oe-ground-gw")["rx_chunks"]
        # Pass 2: uplink back. The probe (MANIFEST + EOF) makes the ground answer: ACK, or a
        # NAK for exactly what it lacks. Only those chunks go down again.
        rig.link(t="SIM_LINK_SET", uplink_loss_pct=0.0)
        rig.add_pass(in_s=3.0, duration_s=10.0, rate=RATE)
        wait(lambda: rig.states().get(a) in ("ACKED", "EVICTABLE", "DELETED"), 40, "acked")
        assert rig.hk("oe-downlink")["chunks_sent"] <= total + (total - had) + 2
        probes = [e for e in rig.events("oe-downlink", "product_transmitted") if e["probe"]]
        assert probes and probes[0]["product_id"] == a
        rig.wait_passes(2, timeout=40)

        # B: ACKs lost for two passes -> retry 1, then flagged; kept, never deleted.
        b = rig.commit("msi.l1.toa", "L1", os.urandom(1 * MiB), priority=150)
        rig.link(t="SIM_LINK_SET", uplink_loss_pct=100.0)
        for n in (3, 4):
            rig.add_pass(in_s=3.0, duration_s=8.0, rate=RATE)
            rig.wait_passes(n, timeout=40)
        rig.link(t="SIM_LINK_SET", uplink_loss_pct=0.0)
        rig.add_pass(in_s=3.0, duration_s=8.0, rate=RATE)
        rig.wait_passes(5, timeout=40)
        dl = rig.hk("oe-downlink")
        assert dl["ack_overdue"] == [b], dl
        assert rig.states()[b] == "TRANSMITTED", "flagged, kept, never deleted"
        assert rig.events("oe-downlink", "ack_overdue")
        assert rig.ground_sha(a) == rig.written[a]
        _fsck_clean(rig)
    finally:
        rig.stop()


def test_telecommands_are_authenticated(rig: M6Rig) -> None:
    # SCRATCH is never downlinked, so only the TCs move these products.
    keep = rig.commit("test.scratch", "SCRATCH", os.urandom(100_000))
    gone = rig.commit("test.scratch", "SCRATCH", os.urandom(100_000))
    key = cmdauth.load_key(rig.ch.overrides["cmd_auth"]["hmac_key"])
    rig.add_pass(in_s=2.0, duration_s=60.0, rate=RATE)   # opens the uplink
    wait(lambda: rig.hk("oe-sim-link").get("up") is True, 20, "link up")
    up = parse_endpoint(rig.ch.overrides["link"]["ground_rx"])
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    def send(msg: dict, signed: bool = True) -> None:
        s.sendto(cbor2.dumps(cmdauth.sign(key, msg) if signed else
                             {**msg, "hmac": b"\0" * 32}), up)

    send({"t": "DELETE", "product_id": keep, "reason": "forged"}, signed=False)
    send({"t": "ACK", "product_id": keep, "sha256": rig.written[keep]}, signed=False)
    wait(lambda: rig.hk("oe-downlink").get("tc_rejected", 0) >= 2, 10, "forged TCs rejected")
    send({"t": "ACK", "product_id": keep, "sha256": b"\1" * 32})   # authentic, wrong hash
    wait(lambda: rig.hk("oe-downlink").get("tc_errors", 0) >= 1, 10, "E_HASH reported")
    send({"t": "PIN", "product_id": keep, "reason": "keep it"})
    send({"t": "DELETE", "product_id": gone, "reason": "operator"})
    wait(lambda: rig.hk("oe-downlink").get("tc_applied", 0) >= 2, 10, "authentic TCs applied")
    s.close()
    time.sleep(0.2)
    st = rig.states()
    assert st[gone] == "DELETED" and st[keep] != "DELETED", st
    with rig.client("console_ro") as ro:
        row = [r for r in ro.query(limit=500) if int(r["product_id"]) == keep][0]
    assert row["pinned"] is True
    _fsck_clean(rig)
