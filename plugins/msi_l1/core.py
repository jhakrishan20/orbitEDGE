"""MSI L1 processing (BRIEF §8): unpack, dark subtract, flat-field, undo the per-band line
delays, scale to a top-of-atmosphere reflectance proxy, and an RGB preview.

Flat-field: the simulated imager has no MSI CAL stream, and its column gains (PRNU) are
drawn per scene, so a fixed ground-measured table cannot be right. The gains are instead
estimated from the scene itself (on-orbit relative calibration): along a pushbroom
column every pixel sees the same detector, so the ratio of each column's mean to a
running median of neighbouring column means is that detector's relative gain. All bands
share the detector line, so the estimate pools every band. See docs/adr/0002.
Dark offsets and line delays are sensor characterisation values from config.
"""
from __future__ import annotations

import numpy as np


def running_median(x: np.ndarray, width: int) -> np.ndarray:
    """Median over a centred window of `width` (odd) samples; edges reflect."""
    half = width // 2
    padded = np.pad(x, half, mode="reflect")
    win = np.lib.stride_tricks.sliding_window_view(padded, width)
    return np.median(win, axis=-1)


def assemble(blocks: list[tuple[int, np.ndarray]], n_lines: int) -> np.ndarray:
    """[(first_line, (lines, bands, px) uint16)] -> (bands, n_lines, px) uint16; lines that
    never arrived stay 0 (callers flag gaps)."""
    _, first = blocks[0]
    bands, px = first.shape[1], first.shape[2]
    cube = np.zeros((bands, n_lines, px), dtype=np.uint16)
    for l0, blk in blocks:
        n = min(blk.shape[0], n_lines - l0)
        if n > 0:
            cube[:, l0:l0 + n, :] = blk[:n].transpose(1, 0, 2)
    return cube


def _neighbour_mean(x: np.ndarray, half: int) -> np.ndarray:
    """Mean of the `half` samples either side along the last axis (centre excluded)."""
    pad = [(0, 0)] * (x.ndim - 1) + [(half, half)]
    p = np.pad(x, pad, mode="reflect")
    cs = np.zeros(p.shape[:-1] + (p.shape[-1] + 1,), dtype=np.float64)
    np.cumsum(p, axis=-1, out=cs[..., 1:])
    box = cs[..., 2 * half + 1:] - cs[..., :-2 * half - 1]
    return (box - x) / (2 * half)


def estimate_gain(dark_sub: np.ndarray, half: int = 4, iterations: int = 12,
                  rows: int = 512) -> np.ndarray:
    """Per-column relative gain (px,) from (bands, lines, px) dark-subtracted DN.

    Within one line, pixel c over the mean of its neighbours is g[c] / mean(g[nbrs]) times
    a scene ratio that is ~1 wherever the scene is smooth across those few pixels. The
    median of that ratio over every line rejects the lines where an edge (coastline,
    cloud border) crosses the window. Writing g = 1 + e, the column ratios rho satisfy
    e - A(e) = rho - 1 with A the neighbour mean, solved by fixed-point iteration (it
    recovers the stripe frequencies; the slowly varying part of the gain, which cannot be
    told apart from the scene, stays ~1)."""
    bands, lines, px = dark_sub.shape
    ratio = np.empty((lines, px), dtype=np.float32)
    for r0 in range(0, lines, rows):
        s = dark_sub[:, r0:r0 + rows].sum(axis=0, dtype=np.float64)   # pool the bands
        ratio[r0:r0 + rows] = s / np.maximum(_neighbour_mean(s, half), 1e-6)
    rho = np.median(ratio, axis=0).astype(np.float64) - 1.0
    rho -= rho.mean()
    e = rho.copy()
    for _ in range(iterations):
        e = rho + _neighbour_mean(e, half)
        e -= e.mean()
    gain = 1.0 + e
    return (gain / gain.mean()).astype(np.float32)


def register(cube: np.ndarray, delays: list[int]) -> np.ndarray:
    """Undo focal-plane line delays: band k line l was imaged at scene line l - delay[k].
    Output line l is scene line l for every band; lines past n - max(delay) are cropped."""
    n = cube.shape[1] - max(delays)
    return np.stack([cube[k, d:d + n] for k, d in enumerate(delays)])


def process(cube: np.ndarray, dark_dn: list[float], delays: list[int], dn_full_scale: float,
            gain_window: int) -> tuple[np.ndarray, np.ndarray]:
    """(bands, lines, px) uint16 DN -> (reflectance proxy (bands, lines', px) float32,
    column gain (px,) float32)."""
    dark = np.asarray(dark_dn, dtype=np.float32)[:, None, None]
    dark_sub = cube.astype(np.float32) - dark
    gain = estimate_gain(dark_sub, gain_window)
    dark_sub /= gain[None, None, :]
    toa = register(dark_sub, delays) / np.float32(dn_full_scale)
    return np.clip(toa, 0.0, None).astype(np.float32), gain


def rgb_preview(toa: np.ndarray, rgb_bands: tuple[int, int, int], step: int,
                stretch_percentiles: tuple[float, float] = (1.0, 99.0)) -> np.ndarray:
    """(lines/step, px/step, 3) uint8 with a common linear stretch."""
    rgb = np.stack([toa[b, ::step, ::step] for b in rgb_bands], axis=-1)
    lo, hi = np.percentile(rgb, stretch_percentiles)
    out = (rgb - lo) / max(float(hi - lo), 1e-9)
    return (np.clip(out, 0.0, 1.0) * 255.0 + 0.5).astype(np.uint8)
