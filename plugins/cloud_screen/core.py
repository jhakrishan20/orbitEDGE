"""Cloud screening on MSI L1 reflectance (BRIEF §8): per-pixel spectral threshold tests.

A pixel is cloud if either test fires (thresholds from config):
  * bright:  blue reflectance above `blue_min` and coastal-blue above `coastal_min`
             (clear land and water stay below; cloud is bright in the blue bands);
  * flat:    NIR above `nir_min` with a flat red->NIR spectrum (NIR/red below
             `nir_red_max`, i.e. low NDVI): haze or cloud over water, or thick cloud
             over vegetation, which is otherwise NIR-bright with NIR/red >> 1.
"""
from __future__ import annotations

from typing import Any

import numpy as np

# Band order of the 7-band imager (BRIEF §7.2).
PAN, COASTAL, BLUE, GREEN, RED, RED_EDGE, NIR = range(7)


def cloud_mask(toa: np.ndarray, th: dict[str, Any], scale: float = 1.0,
               rows: int = 512) -> np.ndarray:
    """(bands, lines, px) reflectance (stored value x scale) -> (lines, px) bool, computed
    in row chunks so a uint16 L1 product is never expanded whole."""
    _, n, px = toa.shape
    out = np.empty((n, px), dtype=bool)
    f = np.float32(scale)
    for r0 in range(0, n, rows):
        sl = slice(r0, r0 + rows)
        blue, coastal = toa[BLUE, sl] * f, toa[COASTAL, sl] * f
        red, nir = toa[RED, sl] * f, toa[NIR, sl] * f
        bright = (blue > th["blue_min"]) & (coastal > th["coastal_min"])
        flat = (nir > th["nir_min"]) & (nir < th["nir_red_max"] * np.maximum(red, 1e-6))
        out[sl] = bright | flat
    return out
