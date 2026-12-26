"""M8: oe-sim-fpga queues an ACQ_CMD for a busy stream when its window starts after the
running one ends (back-to-back acquisitions, used by oe-bench), and still rejects overlap."""
from __future__ import annotations

import pytest
from chain import Chain, missing_prereqs, scene_blocks  # tests/integration/chain.py
from test_m2_chain import _rings_for, _sealed

from orbitedge.tools.frame_sink import FrameSink

SAR = "sar_maritime_12ships"
RATE = 1.0

pytestmark = pytest.mark.skipif(bool(missing_prereqs((SAR,))),
                                reason=missing_prereqs((SAR,)) or "")


def test_back_to_back_windows_are_queued_and_replayed_in_order(tmp_path):
    chain = Chain(tmp_path, {"rate_scale": RATE, "rings": _rings_for(RATE)})
    sink = FrameSink(str(chain.run_dir / "stored-adapter.sock")).start()
    try:
        chain.start()
        a = chain.acquire(SAR)
        b = chain.ctrl(chain.fc_ctrl, {"t": "SIM_ACQUIRE", "scene": SAR,
                                       "after_ns": a["end_ns"] + 1})
        c = chain.ctrl(chain.fc_ctrl, {"t": "SIM_ACQUIRE", "scene": SAR,
                                       "after_ns": b["end_ns"] + 1})
        assert b["start_ns"] > a["end_ns"] and c["start_ns"] > b["end_ns"]
        timeout = (c["end_ns"] - a["start_ns"]) / 1e9 + 20
        chain.wait_for(lambda: all(len(_sealed(sink, x["acq_id"])) == 3 for x in (a, b, c)),
                       timeout, "three acquisitions sealed")
        n = len([blk for blk in scene_blocks(SAR) if blk["kind"] == 1])  # SAR echo blocks
        frames, _ = sink.snapshot()
        for x in (a, b, c):
            echo = [f for f in frames if f["acq_id"] == x["acq_id"] and f["stream_id"] == 1]
            assert len(echo) == n, (x["acq_id"], len(echo), n)
            # inside its own window, not the neighbour's
            assert all(x["start_ns"] - 1_000_000 <= f["t_start_ns"] <= x["end_ns"] for f in echo)
        assert len(chain.events("oe-sim-fpga", "acq_queued")) >= 2
        assert chain.hk.fields("oe-sim-fpga")["rings"]["sar0"]["blocks_dropped"] == 0
        for adp in ("oe-adapter-sar",):
            h = chain.hk.fields(adp)
            assert (h["gaps"], h["orphans"]) == (0, 0), h
    finally:
        codes = chain.stop()
        sink.close()
    assert codes == dict.fromkeys(codes, 0), f"unclean exit: {codes}"
