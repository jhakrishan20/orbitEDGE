"""Python mirror of the C2 frame header (contracts/include/oe/frame.h, BRIEF §6.3).

Reproduces the natural-alignment padding (4 bytes before acq_id, 4 before
time_base_version) so bytes round-trip exactly with the C++ struct (88 bytes).
"""
from __future__ import annotations

import struct
from dataclasses import dataclass

# stream_id I, kind B, sample_fmt B, reserved H, t_start Q, t_end Q, seq_first Q,
# seq_last Q, dims 3I, <pad 4>, acq_id Q, quality_flags I, payload_bytes I,
# ring_slot I, <pad 4>, time_base_version Q
_FMT = "<IBBHQQQQ3IxxxxQIIIxxxxQ"
SIZE = struct.calcsize(_FMT)
assert SIZE == 88, SIZE

OFFSETS = {
    "stream_id": 0, "kind": 4, "sample_fmt": 5, "reserved": 6, "t_start_ns": 8,
    "t_end_ns": 16, "seq_first": 24, "seq_last": 32, "dims": 40, "acq_id": 56,
    "quality_flags": 64, "payload_bytes": 68, "ring_slot": 72, "time_base_version": 80,
}


@dataclass
class FrameHeader:
    stream_id: int = 0
    kind: int = 0
    sample_fmt: int = 0
    reserved: int = 0
    t_start_ns: int = 0
    t_end_ns: int = 0
    seq_first: int = 0
    seq_last: int = 0
    dims: tuple[int, int, int] = (0, 0, 0)
    acq_id: int = 0
    quality_flags: int = 0
    payload_bytes: int = 0
    ring_slot: int = 0
    time_base_version: int = 0

    def pack(self) -> bytes:
        return struct.pack(
            _FMT, self.stream_id, self.kind, self.sample_fmt, self.reserved,
            self.t_start_ns, self.t_end_ns, self.seq_first, self.seq_last,
            self.dims[0], self.dims[1], self.dims[2], self.acq_id, self.quality_flags,
            self.payload_bytes, self.ring_slot, self.time_base_version,
        )

    @classmethod
    def unpack(cls, data: bytes) -> FrameHeader:
        v = struct.unpack(_FMT, data[:SIZE])
        return cls(
            stream_id=v[0], kind=v[1], sample_fmt=v[2], reserved=v[3], t_start_ns=v[4],
            t_end_ns=v[5], seq_first=v[6], seq_last=v[7], dims=(v[8], v[9], v[10]),
            acq_id=v[11], quality_flags=v[12], payload_bytes=v[13], ring_slot=v[14],
            time_base_version=v[15],
        )
