"""M5 gate: frame-deadline revocation demonstrated with the real live_stats plugin.

live_stats runs inside oe-pipeline in its deliberately slow mode (holds each frame longer
than the adapters' frame_deadline_ms). The adapters must revoke the references (logged
OE-ADPT-REVOKE, seen by live_stats as REVOKED) and keep going: the FPGA drops nothing and
every block still reaches the store, and the pipeline still processes the acquisition.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest
from chain import scene_blocks
from m5_harness import M5Chain, m5_prereq

SAR = "sar_maritime_12ships"
_why = m5_prereq((SAR,))
pytestmark = pytest.mark.skipif(bool(_why), reason=_why or "")


def test_slow_live_plugin_is_revoked_and_adapter_never_stalls(tmp_path: Path) -> None:
    m = M5Chain(tmp_path, overrides={
        "adapter": {"frame_deadline_ms": 300},
        "pipeline": {"plugin_config": {"live_stats": {"slow_ms": 1000}}}}).start()
    try:
        m.ch.wait_for(lambda: m.pipe_hk().get("live", {}).get("live_stats", {})
                      .get("sar0", {}).get("connected") is True, 30, "live_stats subscribed")
        acq = m.acquire(SAR)
        m.wait_runs(1, timeout=300)
        live = m.pipe_hk()["live"]["live_stats"]["sar0"]
        revokes = m.ch.events("oe-adapter-sar", "subscriber_revoked")
        fpga = m.ch.hk.fields("oe-sim-fpga")
        with m.client() as c:
            raw = [r for r in c.query(acq_id=acq) if r["level"] in ("L0", "CAL")]
            frames = len(raw)
            stored_frames = 0
            for r in raw:
                manifest, _raw, fd = c.open(int(r["product_id"]))
                os.close(fd)
                stored_frames += int(manifest["extra"]["frames"])
        hk = m.pipe_hk()
    finally:
        codes = m.stop()
    print(f"live_stats sar0: {live}; adapter revocations logged: {len(revokes)}")
    assert len(revokes) > 0 and all(e.get("code") == "OE-ADPT-REVOKE" for e in revokes)
    assert live["revoked"] > 0 and live["frames"] > 0, live
    ring = fpga["rings"]["sar0"]                               # the adapter never stalled:
    assert ring["blocks_dropped"] == 0, ring                   # no drops at the FPGA (I8)
    assert ring["blocks_produced"] == ring["blocks_generated"] == len(scene_blocks(SAR))
    assert frames == 3                                         # echo + CAL + NOISE products
    assert stored_frames == len(scene_blocks(SAR))             # every block stored
    assert hk["runs_completed"] == 1 and hk["steps_failed"] == 0, hk
    assert all(c == 0 for c in codes.values()), codes
    assert m.fsck().ok
