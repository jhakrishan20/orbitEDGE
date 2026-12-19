"""Python mirror of the C1 block header (contracts/include/oe/block.h, BRIEF §6.2).

Little-endian, naturally aligned to match the C++ struct byte-for-byte (72 bytes).
"""
from __future__ import annotations

import struct
from dataclasses import dataclass

OE_BLOCK_MAGIC = 0x4F45424B  # "OEBK"
OE_BLOCK_VERSION = 1

# magic I, version H, stream_id H, seq Q, fpga_time_ns Q, payload_len I,
# drops_since_last I, kind H, flags H, lines I, samples_or_px I, bands I,
# first_line_index I, crc32c I, reserved[16]
_FMT = "<IHHQQIIHHIIIII16s"
SIZE = struct.calcsize(_FMT)
assert SIZE == 72, SIZE

# Field offsets (validated against the C++ `oe-contracts layout` output in tests).
OFFSETS = {
    "magic": 0, "version": 4, "stream_id": 6, "seq": 8, "fpga_time_ns": 16,
    "payload_len": 24, "drops_since_last": 28, "kind": 32, "flags": 34, "lines": 36,
    "samples_or_px": 40, "bands": 44, "first_line_index": 48, "crc32c": 52, "reserved": 56,
}


@dataclass
class BlockHeader:
    magic: int = OE_BLOCK_MAGIC
    version: int = OE_BLOCK_VERSION
    stream_id: int = 0
    seq: int = 0
    fpga_time_ns: int = 0
    payload_len: int = 0
    drops_since_last: int = 0
    kind: int = 0
    flags: int = 0
    lines: int = 0
    samples_or_px: int = 0
    bands: int = 0
    first_line_index: int = 0
    crc32c: int = 0
    reserved: bytes = b"\x00" * 16

    def pack(self) -> bytes:
        return struct.pack(
            _FMT, self.magic, self.version, self.stream_id, self.seq, self.fpga_time_ns,
            self.payload_len, self.drops_since_last, self.kind, self.flags, self.lines,
            self.samples_or_px, self.bands, self.first_line_index, self.crc32c,
            self.reserved,
        )

    @classmethod
    def unpack(cls, data: bytes) -> BlockHeader:
        return cls(*struct.unpack(_FMT, data[:SIZE]))
