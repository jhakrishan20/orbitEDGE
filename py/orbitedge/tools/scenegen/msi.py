"""Synthetic 7-band pushbroom MSI scene generator (BRIEF §7.2).

Procedural land/water + fractal clouds, with sensor effects (per-band line delays,
PRNU column stripes, dark offset, shot-like noise), encoded as 12-bit DN in uint16.
Deterministic from a seed. Truth holds the exact cloud fraction and a (downsampled) mask.
"""
from __future__ import annotations

from typing import Any, BinaryIO

import numpy as np

from orbitedge.contracts import ids
from orbitedge.contracts.block import OE_BLOCK_VERSION, BlockHeader

from .oescene import SceneWriter

# --- Fixed MSI parameters (BRIEF §7.2) ---
BANDS = ("PAN", "coastal_blue", "blue", "green", "red", "red_edge", "NIR")
N_BANDS = 7
N_PX = 2048              # pixels per line
N_LINES = 4096           # lines per scene
LINE_RATE = 1960.0       # lines/s
LINES_PER_BLOCK = 128
DN_MAX = 4095            # 12-bit

# Per-band line delays: band k delayed by 12*k lines (focal-plane offsets).
LINE_DELAY_PER_BAND = tuple(12 * k for k in range(N_BANDS))

# Reflectance-proxy DN for land (vegetation) and water, per band.
LAND_DN = np.array([1200, 500, 600, 900, 700, 1800, 2600], dtype=np.float32)
WATER_DN = np.array([300, 350, 320, 280, 180, 120, 80], dtype=np.float32)
CLOUD_DN = 3600.0        # bright and flat across all bands
DARK_DN = np.array([20, 18, 16, 15, 14, 13, 12], dtype=np.float32)


def _cloud_field(seed: int) -> np.ndarray:
    """Fractal field in [0,1] via a 1/f spectral filter (numpy FFT only)."""
    rng = np.random.default_rng(np.random.SeedSequence([seed, 0xC10D]))
    white = rng.standard_normal((N_LINES, N_PX)).astype(np.float32)
    fr = np.fft.rfft2(white)
    fy = np.fft.fftfreq(N_LINES)[:, None]
    fx = np.fft.rfftfreq(N_PX)[None, :]
    radial = np.sqrt(fy * fy + fx * fx)
    radial[0, 0] = 1.0
    fr *= 1.0 / (radial ** 1.8)  # pink-ish; larger exponent = smoother/bigger clouds
    field = np.fft.irfft2(fr, s=(N_LINES, N_PX)).astype(np.float32)
    field -= np.min(field)
    field /= np.max(field)
    return field


def _land_water_mask() -> np.ndarray:
    """Deterministic coastline: a wavy diagonal boundary (True = land)."""
    yy, xx = np.meshgrid(
        np.linspace(0, 1, N_LINES, dtype=np.float32),
        np.linspace(0, 1, N_PX, dtype=np.float32),
        indexing="ij",
    )
    boundary = 0.5 + 0.15 * np.sin(2 * np.pi * yy * 2.0) + 0.05 * np.sin(2 * np.pi * yy * 7.0)
    return xx > boundary


def _prnu(seed: int) -> np.ndarray:
    """Per-column gain, ~2% stripes."""
    rng = np.random.default_rng(np.random.SeedSequence([seed, 0x9A1]))
    return (1.0 + 0.02 * rng.standard_normal(N_PX)).astype(np.float32)


def generate(fh: BinaryIO, scene_name: str, cloud_target: float, seed: int) -> dict[str, Any]:
    field = _cloud_field(seed)
    mask_land = _land_water_mask()
    prnu = _prnu(seed)

    threshold = float(np.quantile(field, 1.0 - cloud_target))
    cloud_mask = field > threshold
    opacity = np.clip((field - threshold) / max(1e-6, 1.0 - threshold), 0.0, 1.0)
    cloud_fraction = float(cloud_mask.mean())

    n_blocks = N_LINES // LINES_PER_BLOCK
    header = {
        "format": "oescene",
        "scene": scene_name,
        "sensor": "msi",
        "stream_id": ids.OE_STREAM_MSI0,
        "sample_fmt": ids.OE_SF_U12_IN_U16,
        "n_blocks": n_blocks,
        "params": {
            "n_bands": N_BANDS, "n_px": N_PX, "n_lines": N_LINES,
            "line_rate_hz": LINE_RATE, "bands": list(BANDS),
            "line_delay_per_band": list(LINE_DELAY_PER_BAND), "dn_max": DN_MAX,
            "payload_order": "lines,bands,px",
        },
    }
    writer = SceneWriter(fh, header)
    dt_ns = int(LINES_PER_BLOCK / LINE_RATE * 1e9)

    for b in range(n_blocks):
        l0 = b * LINES_PER_BLOCK
        lines = np.arange(l0, l0 + LINES_PER_BLOCK)
        out = np.empty((LINES_PER_BLOCK, N_BANDS, N_PX), dtype=np.uint16)
        rng = np.random.default_rng(np.random.SeedSequence([seed, 3, b]))
        for k in range(N_BANDS):
            src = np.clip(lines - LINE_DELAY_PER_BAND[k], 0, N_LINES - 1)
            m = mask_land[src]              # (128, 2048)
            op = opacity[src]
            base = np.where(m, LAND_DN[k], WATER_DN[k]).astype(np.float32)
            clean = base * (1.0 - op) + CLOUD_DN * op
            clean = clean * prnu[None, :] + DARK_DN[k]
            noise = rng.standard_normal(clean.shape).astype(np.float32) * np.sqrt(
                np.maximum(clean, 1.0)
            ) * 0.5
            dn = np.clip(np.round(clean + noise), 0, DN_MAX).astype(np.uint16)
            out[:, k, :] = dn

        hdr = BlockHeader(
            stream_id=ids.OE_STREAM_MSI0, seq=b, fpga_time_ns=b * dt_ns,
            kind=ids.OE_BK_MSI_LINES,
            flags=(ids.OE_BF_END_OF_ACQUISITION if b == n_blocks - 1 else 0),
            lines=LINES_PER_BLOCK, samples_or_px=N_PX, bands=N_BANDS, first_line_index=l0,
        )
        hdr.version = OE_BLOCK_VERSION
        writer.add_block(hdr, out.tobytes())

    # Downsampled mask for the console/truth (full mask is 8M entries).
    ds = cloud_mask[::64, ::64].astype(np.uint8)
    return {
        "scene": scene_name,
        "sensor": "msi",
        "cloud_fraction": round(cloud_fraction, 6),
        "cloud_threshold": round(threshold, 6),
        "cloud_mask_downsampled": ds.tolist(),
        "cloud_mask_shape": list(ds.shape),
        "params": header["params"],
    }
