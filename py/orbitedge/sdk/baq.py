"""BAQ4 decoder (SAR sample_fmt = BAQ4, BRIEF §7.1) for onboard processing.

Per 128-sample sub-block: one float16 scale, then one byte per sample packing a signed
4-bit I (high nibble) and 4-bit Q (low nibble). The encoder lives with the scene
generator (orbitedge.tools.scenegen.baq), which re-exports this decoder.
"""
from __future__ import annotations

import numpy as np

SUBBLOCK = 128
BYTES_PER_SUBBLOCK = 2 + SUBBLOCK

# Signed value of each 4-bit nibble 0..15.
_NIB = np.array([0, 1, 2, 3, 4, 5, 6, 7, -8, -7, -6, -5, -4, -3, -2, -1], dtype=np.float32)


def bytes_per_line(samples: int) -> int:
    return samples // SUBBLOCK * BYTES_PER_SUBBLOCK


def decode_block(data: bytes | memoryview, lines: int, samples: int,
                 out: np.ndarray | None = None) -> np.ndarray:
    """BAQ4 bytes -> complex64 (lines, samples). Writes into `out` when given."""
    if samples % SUBBLOCK != 0:
        raise ValueError(f"samples ({samples}) must be a multiple of {SUBBLOCK}")
    nsb = samples // SUBBLOCK
    raw = np.frombuffer(data, dtype=np.uint8, count=lines * nsb * BYTES_PER_SUBBLOCK)
    raw = raw.reshape(lines, nsb, BYTES_PER_SUBBLOCK)
    scale = raw[:, :, 0:2].copy().view(np.float16).astype(np.float32)  # (lines, nsb, 1)
    packed = raw[:, :, 2:]
    re = _NIB[packed >> 4] * scale
    im = _NIB[packed & 0x0F] * scale
    if out is None:
        out = np.empty((lines, samples), dtype=np.complex64)
    out.real = re.reshape(lines, samples)
    out.imag = im.reshape(lines, samples)
    return out
