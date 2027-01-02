"""Shared-memory ring faults (docs/memory_utilization.md §8): a crash on either side of a
C1 ring must not cost the ring capacity, stall the data path, or store the wrong bytes.

  * kill -9 an adapter while it holds every slot: the restarted adapter reclaims them and
    the next acquisition arrives complete (before the fix the ring stayed full: every block
    of every later acquisition was dropped);
  * kill -9 the sim FPGA mid-acquisition and start it again (it re-creates the ring): the
    adapter delivers and seals what the old ring held, switches to the new ring, and the
    next acquisition arrives complete (before the fix the adapter kept reading the dead
    ring and nothing more ever arrived);
  * an append_frame still queued from an adapter that has hung up is not read by the store
    (its slot may already hold another block).

Real processes over real shm / UDS (Linux, `make build` + `make scenes`).
"""
from __future__ import annotations

import os
import signal
import time
from pathlib import Path

import cbor2
import pytest
from chain import Chain, missing_prereqs, scene_blocks
from store_harness import FakeRing, StoreProc, open_segment, store_prereq

from orbitedge.contracts import ids
from orbitedge.tools.frame_sink import FrameSink

SAR = "sar_maritime_12ships"
RATE = 0.25
N_BLOCKS = 40  # blocks in the SAR scene


def _frames(sink: FrameSink, acq_id: int) -> list[dict]:
    frames, _ = sink.snapshot()
    return sorted((f for f in frames if f["acq_id"] == acq_id), key=lambda f: f["seq_first"])


def _sealed(sink: FrameSink, acq_id: int) -> list[dict]:
    return [s for s in sink.snapshot()[1] if s["acq_id"] == acq_id]


def _assert_complete_and_clean(sink: FrameSink, acq_id: int) -> None:
    frames = _frames(sink, acq_id)
    blocks = scene_blocks(SAR)
    seqs = [f["seq_first"] for f in frames]  # the FPGA's counter runs across acquisitions
    assert seqs and seqs == list(range(seqs[0], seqs[0] + N_BLOCKS)), "blocks missing"
    for i, f in enumerate(frames):
        assert f["sha256"] == blocks[i]["sha256"], f"seq {f['seq_first']} differs"
        assert f["quality_flags"] == 0, f"seq {f['seq_first']}: flags {f['quality_flags']:#x}"


@pytest.mark.skipif(bool(missing_prereqs((SAR,))), reason=missing_prereqs((SAR,)) or "")
def test_adapter_crash_while_holding_slots_then_ring_is_reclaimed(tmp_path: Path) -> None:
    slots = 6
    chain = Chain(tmp_path, {"rate_scale": RATE, "rings": {"sar0": {"slot_count": slots}}})
    sink = FrameSink(str(chain.run_dir / "stored-adapter.sock")).start()
    try:
        chain.start()
        sink.stall()  # the adapter ends up holding every slot, waiting for the store
        acq1 = chain.acquire(SAR)
        def fpga() -> dict:
            return chain.hk.fields("oe-sim-fpga").get("rings", {}).get("sar0", {})

        chain.wait_for(lambda: chain.hk.fields("oe-adapter-sar").get("held_slots") == slots
                       and fpga().get("blocks_dropped", 0) >= 2, 20,
                       "ring full: every slot held by the adapter, the FPGA dropping")

        chain.kill9("oe-adapter-sar")  # dies holding all of them
        sink.unstall()
        chain.respawn("oe-adapter-sar")

        def sar() -> dict:
            return chain.hk.fields("oe-adapter-sar")

        chain.wait_for(lambda: sar().get("slots_reclaimed") == slots, 20,
                       "the restarted adapter reclaims the leaked slots")
        ev = chain.events("oe-adapter-sar", "ring_slots_reclaimed")
        assert len(ev) == 1 and ev[0]["slots"] == slots and ev[0]["code"] == "OE-ADPT-RECLAIM"

        chain.wait_for(lambda: fpga().get("blocks_generated") == N_BLOCKS
                       and not fpga().get("active"), 30, "first replay finished")
        chain.wait_for(lambda: sar().get("time_valid") and sar().get("held_slots") == 0
                       and fpga().get("outstanding") == 0, 10, "ring idle and empty")
        dropped_before = fpga()["blocks_dropped"]
        assert dropped_before >= 2, "drops while the ring was full are counted"

        acq2 = chain.acquire(SAR)
        chain.wait_for(lambda: _sealed(sink, acq2["acq_id"]) and len(_frames(
            sink, acq2["acq_id"])) == N_BLOCKS, 30, "second acquisition delivered in full")
        _assert_complete_and_clean(sink, acq2["acq_id"])
        assert fpga()["blocks_dropped"] == dropped_before, "full ring capacity: no new drops"
        assert acq1["acq_id"] != acq2["acq_id"]
    finally:
        codes = chain.stop()
        sink.close()
    assert codes == dict.fromkeys(codes, 0), f"something hung or crashed: {codes}"


@pytest.mark.skipif(bool(missing_prereqs((SAR,))), reason=missing_prereqs((SAR,)) or "")
def test_fpga_restart_recreates_ring_and_adapter_switches_to_it(tmp_path: Path) -> None:
    chain = Chain(tmp_path, {"rate_scale": RATE})
    sink = FrameSink(str(chain.run_dir / "stored-adapter.sock")).start()
    try:
        chain.start()
        acq1 = chain.acquire(SAR)
        chain.wait_for(lambda: len(_frames(sink, acq1["acq_id"])) >= 10, 20,
                       "part of the first acquisition delivered")

        chain.kill9("oe-sim-fpga")  # mid-acquisition
        chain.respawn("oe-sim-fpga")  # creates a new ring under the same name

        def sar() -> dict:
            return chain.hk.fields("oe-adapter-sar")

        chain.wait_for(lambda: sar().get("rings_replaced") == 1 and sar().get("ring_attached")
                       and not sar().get("retiring"), 20, "adapter switched to the new ring")
        ev = chain.events("oe-adapter-sar", "ring_replaced")
        assert len(ev) == 1 and ev[0]["reason"] in ("recreated", "removed"), ev
        assert sar()["frames_discarded"] == 0

        # What the old ring delivered is intact, in order, and its segment was sealed.
        chain.wait_for(lambda: bool(_sealed(sink, acq1["acq_id"])), 10, "old segment sealed")
        # SAR writes echo, cal and noise segments: every one the old ring fed is sealed so.
        assert {s["reason"] for s in _sealed(sink, acq1["acq_id"])} == {"ring_replaced"}
        old = _frames(sink, acq1["acq_id"])
        blocks = scene_blocks(SAR)
        assert [f["seq_first"] for f in old] == list(range(len(old)))
        assert all(f["sha256"] == blocks[f["seq_first"]]["sha256"] for f in old)
        assert all(f["quality_flags"] == 0 for f in old)

        def fpga() -> dict:
            return chain.hk.fields("oe-sim-fpga")

        chain.wait_for(lambda: fpga().get("time_valid") and sar().get("producer_alive"), 20,
                       "new FPGA running")
        acq2 = chain.acquire(SAR)
        chain.wait_for(lambda: _sealed(sink, acq2["acq_id"]) and len(_frames(
            sink, acq2["acq_id"])) == N_BLOCKS, 30, "acquisition on the new ring delivered")
        _assert_complete_and_clean(sink, acq2["acq_id"])  # seq restarts at 0: no false gap
        assert fpga()["rings"]["sar0"]["blocks_dropped"] == 0
    finally:
        codes = chain.stop()
        sink.close()
    assert codes == dict.fromkeys(codes, 0), f"something hung or crashed: {codes}"


@pytest.mark.skipif(bool(store_prereq()), reason=store_prereq() or "")
def test_store_does_not_read_appends_from_an_adapter_that_hung_up(tmp_path: Path) -> None:
    store = StoreProc(tmp_path)
    store.start()
    try:
        ring = FakeRing(tmp_path / "ring.bin")
        a = store.client("adapter")
        sid = open_segment(a, ring, ids.OE_STREAM_SAR0, 7)
        hdr, off, payload = ring.frame(ids.OE_STREAM_SAR0, 7, 1, 1000)
        assert a.append_frame(sid, hdr, off, len(payload))  # a live adapter: stored

        assert store.proc is not None
        os.kill(store.proc.pid, signal.SIGSTOP)  # the store is busy...
        try:
            hdr2, off2, _ = ring.frame(ids.OE_STREAM_SAR0, 7, 2, 1000)
            a.sock.sendall(cbor2.dumps({"op": "append_frame", "req_id": 99, "segment_id": sid,
                                        "frame": hdr2, "offset": off2, "len": 1000}))
            a.close()  # ...when the adapter dies with that append still queued
        finally:
            os.kill(store.proc.pid, signal.SIGCONT)

        end = time.monotonic() + 10
        while time.monotonic() < end:
            if [e for e in store.events_this_start() if e.get("event") == "stale_append_dropped"]:
                break
            time.sleep(0.05)
        ev = [e for e in store.events_this_start() if e.get("event") == "stale_append_dropped"]
        assert len(ev) == 1 and ev[0]["code"] == "OE-STORE-STALE" and ev[0]["offset"] == off2
    finally:
        store.stop()
