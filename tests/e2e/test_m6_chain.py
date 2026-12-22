"""M6 end to end on real products (BRIEF §2 steps 2-5 and 7, §11 M6 gate).

The full chain (FC, FPGA, adapters, store, pipeline with the real plugins) records the three
demo acquisitions; then oe-downlink, oe-sim-link (1% loss) and oe-ground-gw run one pass
sized for "the R0 products, the clear MSI L1 + preview and the SAR quick-look". Checks:
the ship alert is the first product on the ground, seconds after AOS; R0 goes before
everything else; data follows priority; the cloudy L1 does not fit; every product that
went down is verified; ACKs flow back and the acked L1 is evicted (I6 holds).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "integration"))

from m5_harness import M5Chain, m5_prereq  # noqa: E402

from orbitedge.downlink.protocol import CHUNK_OVERHEAD, n_chunks  # noqa: E402

DEMO = ("msi_coast_cloudy", "msi_coast_clear", "sar_maritime_12ships")
_why = m5_prereq(DEMO)
pytestmark = pytest.mark.skipif(_why is not None, reason=str(_why))

RATE = 768 * 1024.0      # bytes per mission second (x20 time_accel = 15 MiB/s wall)
CHUNK = 61440


def _cost(size: int) -> int:
    return size + n_chunks(size, CHUNK) * CHUNK_OVERHEAD + 1024


def _events(m: M5Chain, name: str, event: str) -> list[dict[str, Any]]:
    return m.ch.events(name, event)


def test_demo_pass_alert_first_priority_order_and_ack_loop(tmp_path: Path) -> None:
    key_pub = tmp_path / "keys" / "onboard_ed25519.pub"
    m = M5Chain(tmp_path, overrides={"ground": {"onboard_pubkey": str(key_pub)}}).start()
    try:
        acq = {s: m.acquire(s) for s in DEMO}
        m.wait_runs(len(DEMO), timeout=600)
        for name, mod in (("oe-sim-link", "orbitedge.sim.link"),
                          ("oe-ground-gw", "orbitedge.ground.gateway"),
                          ("oe-downlink", "orbitedge.downlink")):
            m.ch._spawn(name, [sys.executable, "-m", mod])
        m.ch.wait_for(lambda: m.ch.hk.fields("oe-downlink").get("store_connected") is True
                      and m.ch.hk.fields("oe-sim-link").get("time_valid") is True, 30,
                      "downlink stack up")

        with m.client() as c:
            rows = {int(r["product_id"]): r for r in c.query(limit=500)}

        def one(scene: str, ptype: str) -> int:
            hit = [p for p, r in rows.items() if r["acq_id"] == acq[scene] and r["type"] == ptype]
            assert len(hit) == 1, (scene, ptype, hit)
            return hit[0]

        alert = one("sar_maritime_12ships", "alert.ship")
        ql = one("sar_maritime_12ships", "sar.l1.quicklook")
        clear_toa = one("msi_coast_clear", "msi.l1.toa")
        clear_rgb = one("msi_coast_clear", "msi.l1.rgb_preview")
        cloudy_toa = one("msi_coast_cloudy", "msi.l1.toa")
        r0 = [p for p, r in rows.items() if r["retention_class"] == "R0"]
        prio = {p: float(r["priority"]) for p, r in rows.items()}
        assert prio[clear_toa] > prio[ql] > prio[cloudy_toa], prio

        # Pass sized for R0 + clear L1 + preview + quick-look, 3 MiB to spare.
        need = sum(_cost(int(rows[p]["size"])) for p in r0 + [clear_toa, clear_rgb, ql])
        duration = (need + (3 << 20)) / (0.9 * RATE)
        assert _cost(int(rows[cloudy_toa]["size"])) > 3 << 20
        m.ch.ctrl(m.ch.link_ctrl, {"t": "SIM_LINK_SET", "loss_pct": 1.0})
        p = m.ch.ctrl(m.ch.fc_ctrl, {"t": "SIM_ADD_PASS", "in_s": 10.0, "duration_s": duration,
                                     "rate_bytes_per_s": RATE, "uplink_latency_ms": 20.0})
        assert p["t"] == "SIM_ADD_PASS_OK", p
        m.ch.wait_for(lambda: m.ch.hk.fields("oe-downlink").get("passes_completed", 0) >= 1,
                      duration / 20 + 120, "the pass to end")
        sent = [int(e["product_id"]) for e in _events(m, "oe-downlink", "product_transmitted")]
        m.ch.wait_for(lambda: set(sent) <= {int(e["product_id"]) for e in _events(
            m, "oe-ground-gw", "gw_product_verified")}, 60, "everything sent verified")

        verified = _events(m, "oe-ground-gw", "gw_product_verified")
        vids = [int(e["product_id"]) for e in verified]
        # The alert is the first product on the ground, seconds after AOS.
        assert vids[0] == alert, (vids[:5], alert)
        aos = [e for e in _events(m, "oe-sim-link", "link_up") if e.get("pass_id")][0]
        latency_s = (verified[0]["ts_wall"] - aos["ts_wall"]) / 1e9
        print(f"\nalert on the ground {latency_s:.2f} s after AOS "
              f"(pass {duration:.0f} s mission, {len(sent)} products)")
        assert latency_s < 5.0
        # R0 first, then by priority; the cloudy L1 did not fit.
        order = list(dict.fromkeys(sent))
        n_r0 = sum(1 for x in order if x in r0)
        assert set(order[:n_r0]) == set(r0) & set(order), order
        assert order.index(clear_toa) < order.index(ql)
        assert cloudy_toa not in order
        plan = _events(m, "oe-downlink", "pass_plan")[0]
        assert cloudy_toa in plan["waiting"]
        dl = m.ch.hk.fields("oe-downlink")
        link = m.ch.hk.fields("oe-sim-link")
        print(f"link drops (loss) {link['down_drop_loss']}, ground NAKs "
              f"{m.ch.hk.fields('oe-ground-gw')['naks_sent']}, chunks {dl['chunks_sent']}")

        # ACK loop: the clear L1 goes ACKED -> EVICTABLE -> DELETED; the alert stays ACKED.
        def state(pid: int) -> str:
            with m.client() as c:
                return str(next(r["state"] for r in c.query(limit=500)
                                if int(r["product_id"]) == pid))
        m.ch.wait_for(lambda: state(clear_toa) == "DELETED", 30, "acked clear L1 evicted")
        assert state(alert) == "ACKED" and state(cloudy_toa) == "STORED"

        cat = Path(m.ch.overrides["ground"]["catalogue_dir"])
        index = [json.loads(x) for x in (cat / "index.jsonl").read_text().splitlines()]
        previews = {r["product_id"]: r["preview"] for r in index}
        assert previews[alert] and previews[clear_toa] and previews[ql]
    finally:
        codes = m.stop()
    assert all(c == 0 for c in codes.values()), codes
    rep = m.fsck()
    assert rep.ok, rep.errors
