"""Vectorised CRC32C (Castagnoli) for bulk data: the downlink chunk CRC (BRIEF §6.10).

`orbitedge.contracts.crc32c` is the byte-at-a-time reference; it costs ~10 ms per 60 KiB in
CPython, too slow for a downlink. This version gives identical results (unit-tested against
the reference) at ~1 ms per 60 KiB using NumPy, with no extra dependency:

* r(data) = the CRC register after `data`, starting from 0, with no final xor. It is linear
  over GF(2): r(A || B) = Z_|B|(r(A)) ^ r(B), where Z_n advances a register over n zero
  bytes. Leading zero bytes leave r unchanged, so data is front-padded to whole blocks.
* r of every 64-byte block is computed at once (one table step per column), then pairs of
  neighbours are combined level by level (block length doubling) with precomputed Z tables.
* crc32c(data) = ~(Z_len(0xFFFFFFFF) ^ r(data)).
"""
from __future__ import annotations

from functools import lru_cache

import numpy as np

_POLY = 0x82F63B78
_BLOCK = 64
_MASK = 0xFFFFFFFF


def _byte_table() -> np.ndarray:
    t = np.zeros(256, dtype=np.uint32)
    for i in range(256):
        c = i
        for _ in range(8):
            c = (_POLY ^ (c >> 1)) if (c & 1) else (c >> 1)
        t[i] = c
    return t


_T = _byte_table()
_TL = [int(x) for x in _T]


def _zero_bytes_scalar(x: int, n: int) -> int:
    for _ in range(n):
        x = _TL[x & 0xFF] ^ (x >> 8)
    return x


def _apply_basis(basis: list[int], x: int) -> int:
    out = 0
    k = 0
    while x:
        if x & 1:
            out ^= basis[k]
        x >>= 1
        k += 1
    return out


@lru_cache(maxsize=64)
def _basis_pow2(k: int) -> tuple[int, ...]:
    """Images of the 32 unit vectors under Z_(2^k)."""
    if k == 0:
        return tuple(_zero_bytes_scalar(1 << b, 1) for b in range(32))
    prev = list(_basis_pow2(k - 1))
    return tuple(_apply_basis(prev, _apply_basis(prev, 1 << b)) for b in range(32))


@lru_cache(maxsize=64)
def _tables(n: int) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Z_n as four 256-entry lookup tables (one per register byte)."""
    basis = [1 << b for b in range(32)]
    k = 0
    m = n
    while m:  # compose the power-of-two operators for the bits of n
        if m & 1:
            p = list(_basis_pow2(k))
            basis = [_apply_basis(p, v) for v in basis]
        m >>= 1
        k += 1
    tabs = []
    for byte in range(4):
        t = np.zeros(256, dtype=np.uint32)
        for v in range(256):
            t[v] = _apply_basis(basis, v << (8 * byte))
        tabs.append(t)
    return tabs[0], tabs[1], tabs[2], tabs[3]


def _z(x: np.ndarray, n: int) -> np.ndarray:
    t0, t1, t2, t3 = _tables(n)
    return t0[x & 0xFF] ^ t1[(x >> 8) & 0xFF] ^ t2[(x >> 16) & 0xFF] ^ t3[x >> 24]


def _z_scalar(x: int, n: int) -> int:
    return int(_z(np.array([x], dtype=np.uint32), n)[0])


def crc32c(data: bytes | bytearray | memoryview) -> int:
    n = len(data)
    if n == 0:
        return 0
    if n < 256:  # small: the plain loop is cheaper than the setup
        return (~_zero_bytes_scalar_data(_MASK, bytes(data))) & _MASK
    buf = np.frombuffer(data, dtype=np.uint8)
    nb = -(-n // _BLOCK)
    pad = nb * _BLOCK - n
    if pad:
        buf = np.concatenate([np.zeros(pad, dtype=np.uint8), buf])
    blocks = buf.reshape(nb, _BLOCK)
    r: np.ndarray = np.zeros(nb, dtype=np.uint32)
    for j in range(_BLOCK):
        r = _T[(r ^ blocks[:, j]) & 0xFF] ^ (r >> 8)
    length = _BLOCK
    while r.size > 1:
        if r.size & 1:  # a leading zero block (r = 0) keeps the pairs aligned
            r = np.concatenate([np.zeros(1, dtype=np.uint32), r])
        r = _z(r[0::2], length) ^ r[1::2]
        length *= 2
    return (~(_z_scalar(_MASK, n) ^ int(r[0]))) & _MASK


def _zero_bytes_scalar_data(x: int, data: bytes) -> int:
    for b in data:
        x = _TL[(x ^ b) & 0xFF] ^ (x >> 8)
    return x
