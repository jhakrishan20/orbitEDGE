"""BAQ (Block Adaptive Quantisation) 4-bit I / 4-bit Q codec (BRIEF §7.1).

Per 128-sample sub-block: one float16 scale, then one byte per sample packing a signed
4-bit I (high nibble) and 4-bit Q (low nibble). This is the SAR sample_fmt = BAQ4.
Both targets are little-endian, which float16.tobytes() relies on.
"""
from __future__ import annotations

import numpy as np

SUBBLOCK = 128
BYTES_PER_SUBBLOCK = 2 + SUBBLOCK  # float16 scale + 128 packed bytes
_EPS = 1e-12


def encode_block(arr: np.ndarray) -> bytes:
    """Encode a complex array of shape (lines, samples); samples % 128 == 0."""
    a = np.ascontiguousarray(arr, dtype=np.complex64)
    lines, samples = a.shape
    if samples % SUBBLOCK != 0:
        raise ValueError(f"samples ({samples}) must be a multiple of {SUBBLOCK}")
    nsb = samples // SUBBLOCK

    re = a.real.reshape(lines, nsb, SUBBLOCK)
    im = a.imag.reshape(lines, nsb, SUBBLOCK)
    peak = np.maximum(np.abs(re).max(axis=2), np.abs(im).max(axis=2))  # (lines, nsb)
    scale = (peak / 7.0).astype(np.float16)
    scale_f = scale.astype(np.float32)
    scale_f = np.where(scale_f < _EPS, np.float32(1.0), scale_f)[:, :, None]

    i4 = np.clip(np.round(re / scale_f), -7, 7).astype(np.int8)
    q4 = np.clip(np.round(im / scale_f), -7, 7).astype(np.int8)
    packed = (((i4 & 0x0F) << 4) | (q4 & 0x0F)).astype(np.uint8)  # (lines, nsb, 128)

    out = np.empty((lines, nsb, BYTES_PER_SUBBLOCK), dtype=np.uint8)
    out[:, :, 0:2] = scale.view(np.uint8).reshape(lines, nsb, 2)
    out[:, :, 2:] = packed
    return out.tobytes()


def decode_block(data: bytes, lines: int, samples: int) -> np.ndarray:
    """Inverse of encode_block -> complex64 array of shape (lines, samples)."""
    if samples % SUBBLOCK != 0:
        raise ValueError(f"samples ({samples}) must be a multiple of {SUBBLOCK}")
    nsb = samples // SUBBLOCK
    raw = np.frombuffer(data, dtype=np.uint8).reshape(lines, nsb, BYTES_PER_SUBBLOCK)
    scale = raw[:, :, 0:2].copy().view(np.float16).astype(np.float32)[:, :, 0]  # (lines, nsb)
    packed = raw[:, :, 2:]  # (lines, nsb, 128)

    hi = (packed >> 4).astype(np.int16)
    lo = (packed & 0x0F).astype(np.int16)
    hi = np.where(hi >= 8, hi - 16, hi)  # sign-extend nibble
    lo = np.where(lo >= 8, lo - 16, lo)

    s = scale[:, :, None]
    re = (hi.astype(np.float32) * s).reshape(lines, samples)
    im = (lo.astype(np.float32) * s).reshape(lines, samples)
    return (re + 1j * im).astype(np.complex64)
