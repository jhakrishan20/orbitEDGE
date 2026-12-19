"""`.oescene` container format (scenegen output, replayed by oe-sim-fpga in M2).

Layout:
    magic  "OESCENE1"            (8 bytes)
    uint32 header_len            (little-endian)
    header JSON                  (UTF-8, deterministic: sorted keys, compact)
    repeated:  BlockHeader (72 bytes, C1 §6.2) + payload (payload_len bytes)

Each block's crc32c covers its payload (set by the writer). The format is owned by
scenegen; it carries real C1 block headers so the FPGA sim just DMAs each payload.
"""
from __future__ import annotations

import json
import struct
from collections.abc import Iterator
from typing import Any, BinaryIO

from orbitedge.contracts.block import SIZE as BLOCK_SIZE
from orbitedge.contracts.block import BlockHeader
from orbitedge.contracts.crc32c import crc32c

MAGIC = b"OESCENE1"


def _dump_header(header: dict[str, Any]) -> bytes:
    return json.dumps(header, sort_keys=True, separators=(",", ":")).encode("utf-8")


class SceneWriter:
    """Streaming writer. `header` must include the final `n_blocks`."""

    def __init__(self, fh: BinaryIO, header: dict[str, Any]) -> None:
        self._fh = fh
        hdr = _dump_header(header)
        fh.write(MAGIC)
        fh.write(struct.pack("<I", len(hdr)))
        fh.write(hdr)
        self._count = 0

    def add_block(self, hdr: BlockHeader, payload: bytes) -> None:
        hdr.payload_len = len(payload)
        hdr.crc32c = crc32c(payload)
        self._fh.write(hdr.pack())
        self._fh.write(payload)
        self._count += 1

    @property
    def n_written(self) -> int:
        return self._count


def read_header(fh: BinaryIO) -> dict[str, Any]:
    magic = fh.read(len(MAGIC))
    if magic != MAGIC:
        raise ValueError(f"not an .oescene file (magic={magic!r})")
    (hlen,) = struct.unpack("<I", fh.read(4))
    return json.loads(fh.read(hlen).decode("utf-8"))


def read_header_file(path: str) -> dict[str, Any]:
    with open(path, "rb") as fh:
        return read_header(fh)


def scene_duration_ns(header: dict[str, Any]) -> int:
    """Real-time sensing duration of a scene (rate_scale 1.0), from its header params."""
    p = header["params"]
    if header["sensor"] == "sar":
        return round(p["n_pulses"] / p["prf_hz"] * 1e9)
    if header["sensor"] == "msi":
        return round(p["n_lines"] / p["line_rate_hz"] * 1e9)
    raise ValueError(f"unknown sensor {header.get('sensor')!r}")


def iter_blocks(fh: BinaryIO, verify_crc: bool = True) -> Iterator[tuple[BlockHeader, bytes]]:
    """Yield (BlockHeader, payload) after the header has been read.

    With verify_crc (default) a payload whose CRC32C doesn't match its header raises —
    a corrupt scene file must never be replayed silently.
    """
    while True:
        raw = fh.read(BLOCK_SIZE)
        if not raw:
            return
        if len(raw) != BLOCK_SIZE:
            raise ValueError("truncated .oescene (partial block header)")
        hdr = BlockHeader.unpack(raw)
        payload = fh.read(hdr.payload_len)
        if len(payload) != hdr.payload_len:
            raise ValueError("truncated .oescene (partial payload)")
        if verify_crc and crc32c(payload) != hdr.crc32c:
            raise ValueError(f"CRC32C mismatch in block seq={hdr.seq}")
        yield hdr, payload
