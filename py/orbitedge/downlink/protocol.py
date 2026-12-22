"""Downlink chunk protocol (BRIEF §6.10), shared by oe-downlink and oe-ground-gw.

Onboard -> ground (CBOR over UDP, through the FC and the link):
    {t: MANIFEST, product_id, manifest_cbor}
    {t: CHUNK, product_id, pass_id, idx, total, len, crc32c, data}
    {t: EOF, product_id, sha256}
Ground -> onboard (telecommands, HMAC-authenticated; see common/cmdauth.py):
    {t: ACK, product_id, sha256, hmac}
    {t: NAK, product_id, missing: [[from, to], ...], hmac}   (inclusive chunk ranges)

A NAK with `missing: []` asks only for the manifest and EOF again (the ground lacks or
rejected the manifest). Chunk i covers bytes [i*C, min((i+1)*C, size)) with C =
`downlink_protocol.chunk_bytes` (common config, the same on both ends).
"""
from __future__ import annotations

from typing import Any

import cbor2

from orbitedge.common.crc32c_np import crc32c
from orbitedge.contracts import ids

# Bytes of CBOR framing around a CHUNK's data (keys + ints); used for pass budgeting.
CHUNK_OVERHEAD = 128
EOF_BYTES = 80
# Largest UDP payload; a CHUNK must fit in one datagram.
MAX_DATAGRAM = 65507


def n_chunks(size: int, chunk_bytes: int) -> int:
    return max(1, -(-size // chunk_bytes))


def chunk_span(idx: int, size: int, chunk_bytes: int) -> tuple[int, int]:
    off = idx * chunk_bytes
    return off, max(0, min(chunk_bytes, size - off))


def check_chunk_bytes(chunk_bytes: int) -> None:
    if chunk_bytes <= 0 or chunk_bytes + CHUNK_OVERHEAD > MAX_DATAGRAM:
        raise ValueError(f"chunk_bytes {chunk_bytes} must be in 1..{MAX_DATAGRAM - CHUNK_OVERHEAD} "
                         "(one CHUNK per UDP datagram)")


def manifest_pkt(product_id: int, manifest_cbor: bytes) -> bytes:
    return cbor2.dumps({"t": ids.PKT_MANIFEST, "product_id": product_id,
                        "manifest_cbor": manifest_cbor})


def chunk_pkt(product_id: int, pass_id: int, idx: int, total: int, data: bytes) -> bytes:
    return cbor2.dumps({"t": ids.PKT_CHUNK, "product_id": product_id, "pass_id": pass_id,
                        "idx": idx, "total": total, "len": len(data), "crc32c": crc32c(data),
                        "data": data})


def eof_pkt(product_id: int, sha256: bytes) -> bytes:
    return cbor2.dumps({"t": ids.PKT_EOF, "product_id": product_id, "sha256": sha256})


# ---------------------------------------------------------------- ranges and bitmaps

class Bitmap:
    """A fixed-size bit set over chunk indices (persisted as bytes)."""

    def __init__(self, n: int, raw: bytes | None = None) -> None:
        self.n = n
        self.bits = bytearray(raw) if raw is not None else bytearray((n + 7) // 8)
        if len(self.bits) != (n + 7) // 8:
            raise ValueError("bitmap size mismatch")

    def __contains__(self, i: int) -> bool:
        return bool(self.bits[i >> 3] & (1 << (i & 7)))

    def set(self, i: int) -> None:
        self.bits[i >> 3] |= 1 << (i & 7)

    def clear(self, i: int) -> None:
        self.bits[i >> 3] &= ~(1 << (i & 7)) & 0xFF

    def count(self) -> int:
        return sum(bin(b).count("1") for b in self.bits)

    def full(self) -> bool:
        return self.count() == self.n

    def missing(self) -> list[int]:
        return [i for i in range(self.n) if i not in self]

    def raw(self) -> bytes:
        return bytes(self.bits)


def to_ranges(indices: list[int]) -> list[list[int]]:
    """Sorted indices -> inclusive [from, to] ranges."""
    out: list[list[int]] = []
    for i in sorted(indices):
        if out and i == out[-1][1] + 1:
            out[-1][1] = i
        else:
            out.append([i, i])
    return out


def from_ranges(ranges: Any, total: int) -> list[int]:
    """Inclusive ranges -> indices, clamped to [0, total); malformed entries are ignored."""
    out: set[int] = set()
    if not isinstance(ranges, list):
        return []
    for r in ranges:
        if not (isinstance(r, (list, tuple)) and len(r) == 2):
            continue
        try:
            a, b = int(r[0]), int(r[1])
        except (TypeError, ValueError):
            continue
        a, b = max(0, a), min(total - 1, b)
        if a <= b:
            out.update(range(a, b + 1))
    return sorted(out)
