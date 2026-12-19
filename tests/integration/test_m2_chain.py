"""M2 gate: sim FPGA -> C1 rings -> C2 adapters -> L0 writer (FrameSink test double).

BRIEF §11 M2 gate:
  * at rate_scale 1.0 (dev may use 0.25) zero drops over a full acquisition;
  * with the consumer deliberately stalled, drops are counted at the FPGA, seq gaps are
    flagged by the adapter, and nothing hangs;
  * CRC-corruption injection is flagged, not dropped.
Plus live-subscriber deadline revocation (BRIEF §6.3).

Rate: OE_GATE_RATE_SCALE (default 0.25 — the dev rate; the gate report records 1.0 too).
"""
from __future__ import annotations

import math
import os
import time

import pytest
from chain import Chain, missing_prereqs, scene_blocks  # tests/integration/chain.py

from orbitedge.contracts import ids
from orbitedge.tools.frame_sink import FrameSink, FrameSubscriber

SAR = "sar_maritime_12ships"
MSI = "msi_coast_clear"
RATE = float(os.environ.get("OE_GATE_RATE_SCALE", "0.25"))

pytestmark = pytest.mark.skipif(bool(missing_prereqs((SAR, MSI))),
                                reason=missing_prereqs((SAR, MSI)) or "")

_FRAME_KIND = {ids.OE_BK_SAR_ECHO: 1, ids.OE_BK_SAR_CAL: 2, ids.OE_BK_SAR_NOISE: 3,
               ids.OE_BK_MSI_LINES: 4}
_SAR_STREAM = {ids.OE_BK_SAR_ECHO: ids.OE_STREAM_SAR0, ids.OE_BK_SAR_CAL: ids.OE_STREAM_SAR0_CAL,
               ids.OE_BK_SAR_NOISE: ids.OE_STREAM_SAR0_NOISE}
_LINE_RATE = {"SAR": 5000.0, "MSI": 1960.0}


def _rings_for(rate: float) -> dict:
    """Ring sizing rule (>= 8 s of peak block rate at `rate`)."""
    sar = min(256, math.ceil(8 * 5000 / 256 * rate) + 1)
    msi = min(256, math.ceil(8 * 1960 / 128 * rate) + 1)
    return {"sar0": {"slot_count": sar}, "msi0": {"slot_count": msi}}


def _acq_frames(sink: FrameSink, acq_id: int) -> list[dict]:
    frames, _ = sink.snapshot()
    return sorted((f for f in frames if f["acq_id"] == acq_id), key=lambda f: f["seq_first"])


def _sealed(sink: FrameSink, acq_id: int) -> list[dict]:
    _, sealed = sink.snapshot()
    return [s for s in sealed if s["acq_id"] == acq_id]


def _check_against_scene(frames: list[dict], scene: str, acq: dict, rate: float) -> None:
    blocks = scene_blocks(scene)
    assert len(frames) == len(blocks), f"{scene}: got {len(frames)} frames, want {len(blocks)}"
    line_ns = 1e9 / (_LINE_RATE[acq["mode"]] * rate)
    for i, (f, b) in enumerate(zip(frames, blocks, strict=True)):
        where = f"{scene} block {i}"
        assert f["sha256"] == b["sha256"], f"{where}: payload differs from the scene"
        assert f["quality_flags"] == 0, f"{where}: flags {f['quality_flags']:#x}"
        assert f["kind"] == _FRAME_KIND[b["kind"]], where
        want_stream = _SAR_STREAM[b["kind"]] if acq["mode"] == "SAR" else ids.OE_STREAM_MSI0
        assert f["stream_id"] == want_stream == f["segment_stream_id"], where
        assert f["acq_id"] == acq["acq_id"] == f["segment_acq_id"], where
        want_t = acq["start_ns"] + int(b["t_rel_ns"] / rate)
        off = f["t_start_ns"] - want_t
        assert abs(off) <= 3, f"{where}: t_start off by {off} ns"
        assert abs((f["t_end_ns"] - f["t_start_ns"]) - b["lines"] * line_ns) <= 1, where
        assert acq["start_ns"] <= f["t_start_ns"] < acq["end_ns"], where
        assert f["time_base_version"] == 1, where
        dims = [b["samples_or_px"], b["lines"], b["bands"] if acq["mode"] == "MSI" else 1]
        assert f["dims"] == dims, where
        assert f["payload_bytes"] == b["payload_len"], where
    seqs = [f["seq_first"] for f in frames]
    assert seqs == list(range(seqs[0], seqs[0] + len(seqs))), "seq not contiguous"


def test_full_acquisition_zero_drops(tmp_path):
    chain = Chain(tmp_path, {"rate_scale": RATE, "rings": _rings_for(RATE)})
    sink = FrameSink(str(chain.run_dir / "stored-adapter.sock")).start()
    try:
        chain.start()
        sar = chain.acquire(SAR)
        msi = chain.acquire(MSI)  # concurrent: both sensors at once (76 MB/s at 1.0)
        timeout = (max(sar["end_ns"], msi["end_ns"]) - sar["start_ns"]) / 1e9 + 20
        chain.wait_for(lambda: _sealed(sink, sar["acq_id"]) and _sealed(sink, msi["acq_id"])
                       and len(_sealed(sink, sar["acq_id"])) == 3, timeout, "segments sealed")

        _check_against_scene(_acq_frames(sink, sar["acq_id"]), SAR, sar, RATE)
        _check_against_scene(_acq_frames(sink, msi["acq_id"]), MSI, msi, RATE)
        assert {s["stream_id"] for s in _sealed(sink, sar["acq_id"])} == {1, 10, 11}
        assert all(s["reason"] == "end_of_acquisition"
                   for s in _sealed(sink, sar["acq_id"]) + _sealed(sink, msi["acq_id"]))

        chain.wait_for(lambda: chain.hk.fields("oe-sim-fpga").get("rings", {})
                       .get("msi0", {}).get("blocks_produced") == 32, 5, "FPGA HK")
        rings = chain.hk.fields("oe-sim-fpga")["rings"]
        for name, n in (("sar0", 40), ("msi0", 32)):
            r = rings[name]
            assert r["blocks_generated"] == r["blocks_produced"] == n, (name, r)
            assert r["blocks_dropped"] == 0, (name, r)  # the gate: zero drops
        for a in ("oe-adapter-sar", "oe-adapter-msi"):
            h = chain.hk.fields(a)
            assert (h["gaps"], h["crc_errors"], h["orphans"], h["truncated"]) == (0, 0, 0, 0), h
        assert not chain.events("oe-sim-fpga", "ring_drop")
    finally:
        codes = chain.stop()
        sink.close()
    assert codes == dict.fromkeys(codes, 0), f"unclean exit: {codes}"


def test_stalled_consumer_drops_at_fpga_and_gaps_are_flagged(tmp_path):
    # A deliberately small ring (sizing rule broken on purpose -> ring_undersized warning).
    chain = Chain(tmp_path, {"rate_scale": 0.25, "rings": {"sar0": {"slot_count": 6}}})
    sink = FrameSink(str(chain.run_dir / "stored-adapter.sock")).start()
    try:
        chain.start()
        sink.stall()
        acq = chain.acquire(SAR)

        def fpga_sar() -> dict:
            return chain.hk.fields("oe-sim-fpga").get("rings", {}).get("sar0", {})

        chain.wait_for(lambda: fpga_sar().get("blocks_dropped", 0) >= 6, 20, "FPGA drops")
        # Nothing hangs while stalled: every process keeps heartbeating.
        hb0 = {n: chain.hk.latest[n]["heartbeat"] for n in ("oe-sim-fpga", "oe-adapter-sar")}
        time.sleep(1.0)
        for n, hb in hb0.items():
            assert chain.hk.latest[n]["heartbeat"] > hb, f"{n} stopped heartbeating"
        chain.wait_for(lambda: chain.hk.fields("oe-adapter-sar").get("held_slots") == 6, 3,
                       "all 6 slots held by the stalled L0 writer")
        sink.unstall()

        chain.wait_for(lambda: fpga_sar().get("blocks_generated") == 40 and not fpga_sar()
                       .get("active") and _sealed(sink, acq["acq_id"]), 30, "replay + seal")
        r = fpga_sar()
        frames = _acq_frames(sink, acq["acq_id"])
        dropped = r["blocks_dropped"]
        assert dropped > 0
        assert r["blocks_produced"] + dropped == r["blocks_generated"] == 40  # I8
        assert len(frames) == r["blocks_produced"], "an accepted block was lost downstream"

        blocks = scene_blocks(SAR)
        got = {f["seq_first"] for f in frames}
        missing = sorted(set(range(40)) - got)
        assert len(missing) == dropped  # every gap is a counted FPGA drop (I4)
        for f in frames:  # delivered blocks are intact
            assert f["sha256"] == blocks[f["seq_first"]]["sha256"]
            assert not f["quality_flags"] & ids.OE_QF_CRC_ERROR
        # gap_before on exactly the first frame after each run of drops
        gap = ids.OE_QF_GAP_BEFORE
        flagged = sorted(f["seq_first"] for f in frames if f["quality_flags"] & gap)
        assert flagged == sorted(s for s in got if s - 1 in missing)
        h = chain.hk.fields("oe-adapter-sar")
        assert h["missing_blocks"] == dropped and h["gaps"] == len(flagged)
        gaps = chain.events("oe-adapter-sar", "adapter_gap")
        assert gaps and all(g["consistent"] for g in gaps), gaps
        assert len(chain.events("oe-sim-fpga", "ring_drop")) == dropped
        assert chain.events("oe-sim-fpga", "ring_undersized")
    finally:
        codes = chain.stop()
        sink.close()
    assert codes == dict.fromkeys(codes, 0), f"something hung or crashed: {codes}"


def test_crc_corruption_is_flagged_not_dropped_and_subscriber_revoked(tmp_path):
    chain = Chain(tmp_path, {"rate_scale": 0.25, "adapter": {"frame_deadline_ms": 300}})
    sink = FrameSink(str(chain.run_dir / "stored-adapter.sock")).start()
    sub = None
    try:
        chain.start()
        sub = FrameSubscriber(str(chain.run_dir / "adapter-sar0.sock"), hold=True)
        r = chain.ctrl(chain.fpga_ctrl, {"cmd": "corrupt_next", "stream": "sar0", "count": 2})
        assert r.get("ok"), r
        acq = chain.acquire(SAR)
        chain.wait_for(lambda: _sealed(sink, acq["acq_id"]) and len(_acq_frames(
            sink, acq["acq_id"])) == 40, 30, "acquisition delivered")

        frames = _acq_frames(sink, acq["acq_id"])
        blocks = scene_blocks(SAR)
        bad = [f for f in frames if f["quality_flags"] & ids.OE_QF_CRC_ERROR]
        assert len(bad) == 2, "both corrupted blocks must be kept and flagged"
        for f in frames:
            same = f["sha256"] == blocks[f["seq_first"]]["sha256"]
            assert same != (f in bad), f"seq {f['seq_first']}: flag/payload mismatch"
            assert not f["quality_flags"] & ids.OE_QF_GAP_BEFORE
        fp = chain.hk.fields("oe-sim-fpga")["rings"]["sar0"]
        assert fp["blocks_dropped"] == 0 and fp["crc_injected"] == 2

        # The holding subscriber saw every frame and had every reference revoked.
        chain.wait_for(lambda: len(sub.revoked) == 40, 10, "revocations")
        assert len(sub.frames) == 40
        chain.wait_for(lambda: chain.hk.fields("oe-adapter-sar").get("sub_revoked") == 40, 3,
                       "adapter HK sub_revoked == 40")
        assert len(chain.events("oe-adapter-sar", "subscriber_revoked")) == 40
        assert chain.hk.fields("oe-adapter-sar")["crc_errors"] == 2
        assert len(chain.events("oe-adapter-sar", "adapter_crc_error")) == 2
    finally:
        if sub is not None:
            sub.close()
        codes = chain.stop()
        sink.close()
    assert codes == dict.fromkeys(codes, 0), f"unclean exit: {codes}"
