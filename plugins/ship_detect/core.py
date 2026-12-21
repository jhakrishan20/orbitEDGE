"""Ship detection on the SAR quick-look (BRIEF §8): 2-D cell-averaging CFAR, connected
components, intensity-weighted centroids, 64x64 chips. NumPy only (no SciPy onboard).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np


@dataclass
class Detection:
    az: float            # centroid, quick-look azimuth bins (multilooked grid)
    rg: float            # centroid, quick-look range bins
    peak_az: int
    peak_rg: int
    n_px: int            # pixels in the component
    snr_db: float        # peak intensity over the local clutter mean

    def to_dict(self) -> dict[str, Any]:
        return {"az": round(self.az, 3), "rg": round(self.rg, 3), "peak_az": self.peak_az,
                "peak_rg": self.peak_rg, "n_px": self.n_px, "snr_db": round(self.snr_db, 2)}


def intensity_from_log8(img: np.ndarray, db_lo: float, db_per_count: float) -> np.ndarray:
    """uint8 log-magnitude counts -> linear intensity (|x|^2 scale)."""
    db = db_lo + img.astype(np.float64) * db_per_count
    return np.power(10.0, db / 10.0)


def _box_sum(ii: np.ndarray, half: int, shape: tuple[int, int], pad: int) -> np.ndarray:
    """Sum over a (2*half+1)^2 box centred on every pixel, from an integral image of an
    array padded by `pad` on each side (ii has a leading row/column of zeros)."""
    h, w = shape
    y0, y1 = pad - half, pad + half + 1
    x0, x1 = pad - half, pad + half + 1
    return (ii[y1:y1 + h, x1:x1 + w] - ii[y0:y0 + h, x1:x1 + w]
            - ii[y1:y1 + h, x0:x0 + w] + ii[y0:y0 + h, x0:x0 + w])


def ca_cfar(power: np.ndarray, guard: int, train: int, pfa: float
            ) -> tuple[np.ndarray, np.ndarray, float]:
    """Square-window CA-CFAR. Returns (detection mask, clutter mean, alpha)."""
    outer = guard + train
    padded = np.pad(power, outer, mode="reflect")
    ii = np.zeros((padded.shape[0] + 1, padded.shape[1] + 1), dtype=np.float64)
    np.cumsum(np.cumsum(padded, axis=0), axis=1, out=ii[1:, 1:])
    s_out = _box_sum(ii, outer, power.shape, outer)
    s_in = _box_sum(ii, guard, power.shape, outer)
    n_train = (2 * outer + 1) ** 2 - (2 * guard + 1) ** 2
    mean = (s_out - s_in) / n_train
    alpha = n_train * (pfa ** (-1.0 / n_train) - 1.0)   # exponential-clutter CA-CFAR
    return power > alpha * mean, mean, float(alpha)


def components(mask: np.ndarray) -> list[np.ndarray]:
    """8-connected components of a sparse boolean mask -> list of (k, 2) index arrays."""
    pts = np.argwhere(mask)
    if len(pts) == 0:
        return []
    index = {(int(a), int(r)): i for i, (a, r) in enumerate(pts)}
    seen = np.zeros(len(pts), dtype=bool)
    out = []
    for i in range(len(pts)):
        if seen[i]:
            continue
        stack, comp = [i], []
        seen[i] = True
        while stack:
            j = stack.pop()
            comp.append(j)
            a, r = int(pts[j, 0]), int(pts[j, 1])
            for da in (-1, 0, 1):
                for dr in (-1, 0, 1):
                    k = index.get((a + da, r + dr))
                    if k is not None and not seen[k]:
                        seen[k] = True
                        stack.append(k)
        out.append(pts[comp])
    return out


def detect(power: np.ndarray, guard: int, train: int, pfa: float, min_px: int = 1
           ) -> tuple[list[Detection], dict[str, Any]]:
    mask, mean, alpha = ca_cfar(power, guard, train, pfa)
    dets = []
    for comp in components(mask):
        if len(comp) < min_px:
            continue
        w = power[comp[:, 0], comp[:, 1]]
        k = int(np.argmax(w))
        pa, pr = int(comp[k, 0]), int(comp[k, 1])
        dets.append(Detection(
            az=float((comp[:, 0] * w).sum() / w.sum()), rg=float((comp[:, 1] * w).sum() / w.sum()),
            peak_az=pa, peak_rg=pr, n_px=len(comp),
            snr_db=float(10.0 * np.log10(power[pa, pr] / max(mean[pa, pr], 1e-30)))))
    dets.sort(key=lambda d: -d.snr_db)
    return dets, {"alpha": alpha, "cfar_cells": int(mask.sum())}


def chip(img: np.ndarray, az: int, rg: int, size: int) -> np.ndarray:
    """size x size crop centred on (az, rg), zero-filled past the image edge."""
    out = np.zeros((size, size), dtype=img.dtype)
    h, w = img.shape
    a0, r0 = az - size // 2, rg - size // 2
    sa0, sr0 = max(0, a0), max(0, r0)
    sa1, sr1 = min(h, a0 + size), min(w, r0 + size)
    if sa1 > sa0 and sr1 > sr0:
        out[sa0 - a0:sa1 - a0, sr0 - r0:sr1 - r0] = img[sa0:sa1, sr0:sr1]
    return out
