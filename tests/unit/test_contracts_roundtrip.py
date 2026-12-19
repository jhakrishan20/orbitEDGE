"""Cross-language contract round-trip: Python mirrors vs the C++ `oe-contracts` tool.

Skipped when the C++ tool isn't built (e.g. a host without the toolchain); it runs for
real in the dev container and in CI, where `make build` builds it first.
"""
import json
import os
import subprocess

import cbor2
import pytest

from orbitedge.common.config import repo_root
from orbitedge.contracts import block, frame, ring

BIN = os.environ.get("OE_BIN_DIR", str(repo_root() / "build" / "bin"))
TOOL = os.path.join(BIN, "oe-contracts")

pytestmark = pytest.mark.skipif(
    not os.path.exists(TOOL), reason=f"oe-contracts not built at {TOOL} (run `make build`)"
)


def _run(args: list[str], data: bytes | None = None) -> bytes:
    p = subprocess.run([TOOL, *args], input=data, capture_output=True)
    assert p.returncode == 0, p.stderr.decode(errors="replace")
    return p.stdout


# Canonical values — duplicated from cpp/contracts_tool/main.cpp.
CANON_BLOCK = block.BlockHeader(
    stream_id=1, seq=42, fpga_time_ns=123456789, payload_len=4096, drops_since_last=3,
    kind=1, flags=1, lines=256, samples_or_px=4096, bands=1, first_line_index=512,
    crc32c=0xDEADBEEF, reserved=bytes(range(16)),
)
CANON_FRAME = frame.FrameHeader(
    stream_id=2, kind=4, sample_fmt=2, t_start_ns=1000, t_end_ns=2000, seq_first=10,
    seq_last=20, dims=(2048, 128, 7), acq_id=0xAABBCCDD, quality_flags=2,
    payload_bytes=65536, ring_slot=7, time_base_version=1,
)


def test_layout_agreement():
    layout = json.loads(_run(["layout"]))
    assert layout["block"]["size"] == block.SIZE
    assert layout["block"]["offsets"] == block.OFFSETS
    assert layout["frame"]["size"] == frame.SIZE
    assert layout["frame"]["offsets"] == frame.OFFSETS
    assert layout["block_magic"] == block.OE_BLOCK_MAGIC
    assert layout["ring_magic"] == ring.OE_RING_MAGIC
    assert layout["ring"]["max_slots"] == ring.OE_MAX_SLOTS
    assert layout["ring"]["cq_entry_size"] == ring.CQ_ENTRY_SIZE
    for k, v in ring.OFFSETS.items():
        assert layout["ring"]["offsets"][k] == v, k


def test_block_roundtrip_both_directions():
    cpp_bytes = _run(["emit-block"])
    assert block.BlockHeader.unpack(cpp_bytes) == CANON_BLOCK  # C++ -> Python
    py_bytes = CANON_BLOCK.pack()
    assert py_bytes == cpp_bytes                               # byte-identical layout
    assert _run(["echo-block"], py_bytes) == py_bytes          # Python -> C++ -> Python


def test_frame_roundtrip_both_directions():
    cpp_bytes = _run(["emit-frame"])
    assert frame.FrameHeader.unpack(cpp_bytes) == CANON_FRAME
    py_bytes = CANON_FRAME.pack()
    assert py_bytes == cpp_bytes
    assert _run(["echo-frame"], py_bytes) == py_bytes


def test_cbor_time_message():
    expected = {
        "t": "TIME", "mission_time_ns": 1735689600000000000, "time_base_version": 1,
        "fpga_offset_ns": -500, "fpga_drift_ppm": 12.5, "rate": 20.0,
    }
    assert cbor2.loads(_run(["emit-time"])) == expected               # C++ -> Python
    assert cbor2.loads(_run(["echo-cbor"], cbor2.dumps(expected))) == expected


def test_cbor_chunk_message_with_bytes():
    expected = {
        "t": "CHUNK", "product_id": 0x1122334455667788, "pass_id": 7, "idx": 3,
        "total": 10, "len": 4, "crc32c": 0xABCD, "data": b"\x01\x02\x03\x04",
    }
    assert cbor2.loads(_run(["emit-chunk"])) == expected
    assert cbor2.loads(_run(["echo-cbor"], cbor2.dumps(expected))) == expected


def test_cbor_hk_message():
    expected = {
        "component": "oe-contracts", "pid": 1234, "mode": "IMAGING", "heartbeat": 99,
        "ts_wall_ns": 777, "ts_mission_ns": 555, "fields": {"k": 1},
    }
    assert cbor2.loads(_run(["emit-hk"])) == expected
    assert cbor2.loads(_run(["echo-cbor"], cbor2.dumps(expected))) == expected
