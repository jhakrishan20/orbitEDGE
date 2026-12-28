"""Reader for L0 segment products (the object oe-stored writes for sar.l0.* / msi.l0.lines).

An L0 object is a run of 4 KiB-aligned records: [C2 frame header, 88 B][payload][zero pad]
(BRIEF §6.6; see cpp/stored/src/segment.cpp). Frames are in seq order. The sidecar .idx is not
part of the product, so this walks the records from the headers alone.
"""
from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from orbitedge.contracts import ids
from orbitedge.contracts.frame import SIZE as FRAME_HDR
from orbitedge.contracts.frame import FrameHeader

RECORD_ALIGN = 4096


def record_size(payload_len: int) -> int:
    return (FRAME_HDR + payload_len + RECORD_ALIGN - 1) // RECORD_ALIGN * RECORD_ALIGN


@dataclass
class Frame:
    header: FrameHeader
    payload: memoryview

    @property
    def gap_before(self) -> bool:
        return bool(self.header.quality_flags & ids.OE_QF_GAP_BEFORE)

    @property
    def crc_error(self) -> bool:
        return bool(self.header.quality_flags & ids.OE_QF_CRC_ERROR)


def iter_frames(buf: Any, record_align: int = RECORD_ALIGN) -> Iterator[Frame]:
    """Yield every frame of an L0 object held in `buf` (bytes or a read-only mmap)."""
    mv = memoryview(buf)
    off, n = 0, len(mv)
    while off + FRAME_HDR <= n:
        fh = FrameHeader.unpack(bytes(mv[off:off + FRAME_HDR]))
        end = off + FRAME_HDR + fh.payload_bytes
        if fh.payload_bytes == 0 or end > n:
            raise ValueError(f"L0 record at offset {off} is malformed or truncated")
        yield Frame(fh, mv[off + FRAME_HDR:end])
        off += (FRAME_HDR + fh.payload_bytes + record_align - 1) // record_align * record_align


def summarize_quality(frames: list[Frame]) -> list[str]:
    """Product-level quality flags carried forward from the frames used."""
    flags = []
    if any(f.gap_before for f in frames):
        flags.append("input_gaps")
    if any(f.crc_error for f in frames):
        flags.append("input_crc_errors")
    if any(f.header.quality_flags & ids.OE_QF_TRUNCATED for f in frames):
        flags.append("input_truncated")
    return flags
