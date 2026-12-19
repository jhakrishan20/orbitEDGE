"""CRC32C (Castagnoli) — Python mirror of cpp/common/include/oe/crc32c.hpp.

Must agree byte-for-byte with the C++ implementation (verified by shared test vectors).
"""
from __future__ import annotations

_POLY = 0x82F63B78  # reflected Castagnoli polynomial

_TABLE = []
for _i in range(256):
    _c = _i
    for _ in range(8):
        _c = (_POLY ^ (_c >> 1)) if (_c & 1) else (_c >> 1)
    _TABLE.append(_c)


def crc32c(data: bytes, crc: int = 0) -> int:
    """CRC32C over data, continuable via crc (pass 0 to start)."""
    crc = (~crc) & 0xFFFFFFFF
    for b in data:
        crc = (crc >> 8) ^ _TABLE[(crc ^ b) & 0xFF]
    return (~crc) & 0xFFFFFFFF
