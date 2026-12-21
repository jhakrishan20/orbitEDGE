"""SAR quick-look processor (BRIEF §8): BAQ decode -> range compression (matched filter with
the CAL replica) -> azimuth FFT -> RCMC in range-Doppler -> azimuth compression -> magnitude
-> azimuth multilook -> 8-bit log scale.

Written once against an array namespace `xp` (NumPy or CuPy, see orbitedge.sdk.gpu) and
processed in row/column chunks so peak memory stays near one complex64 echo cube.
The instrument values (wavelength, PRF, speed, near range, sampling) come from config.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np

C = 299_792_458.0


@dataclass(frozen=True)
class Instrument:
    lambda_m: float
    v_mps: float
    prf_hz: float
    r_near_m: float
    fs_hz: float

    @property
    def dr_m(self) -> float:
        return C / (2.0 * self.fs_hz)

    @classmethod
    def from_config(cls, cfg: dict[str, Any]) -> Instrument:
        return cls(float(cfg["lambda_m"]), float(cfg["v_mps"]), float(cfg["prf_hz"]),
                   float(cfg["r_near_m"]), float(cfg["fs_hz"]))


def _hamming(xp: Any, n: int) -> Any:
    k = xp.arange(n, dtype=xp.float32)
    return (0.54 - 0.46 * xp.cos(2.0 * np.pi * k / max(1, n - 1))).astype(xp.float32)


def focus(xp: Any, cube: Any, replica: Any, ins: Instrument, ml_az: int = 4,
          doppler_fraction: float = 0.7, chunk: int = 512) -> Any:
    """Focus a raw echo cube (n_az, n_rg) complex64 in place -> (n_az // ml_az, n_rg) float32
    magnitude. `replica` is the transmitted chirp (n_rg,) complex64 from the CAL product."""
    n_az, n_rg = cube.shape
    c64, f32 = xp.complex64, xp.float32

    # 1) Range compression with the Hamming-weighted replica over its support.
    support = xp.abs(replica) > 0
    n_sup = int(support.sum())
    ref = replica.astype(c64).copy()
    w = xp.zeros(n_rg, dtype=f32)
    w[support] = _hamming(xp, n_sup)
    ref *= w
    h_rg = xp.conj(xp.fft.fft(ref)).astype(c64)
    for a0 in range(0, n_az, chunk):
        blk = cube[a0:a0 + chunk]
        cube[a0:a0 + chunk] = xp.fft.ifft(xp.fft.fft(blk, axis=1) * h_rg, axis=1)

    # 2) Azimuth FFT (column chunks) -> range-Doppler.
    for r0 in range(0, n_rg, chunk):
        cube[:, r0:r0 + chunk] = xp.fft.fft(cube[:, r0:r0 + chunk], axis=0)

    f_eta = (xp.fft.fftfreq(n_az, d=1.0 / ins.prf_hz)).astype(xp.float64)
    r_n = ins.r_near_m + xp.arange(n_rg, dtype=xp.float64) * ins.dr_m
    r_ref = ins.r_near_m + (n_rg / 2) * ins.dr_m
    kfreq = xp.fft.fftfreq(n_rg).astype(xp.float64)
    ka_inv = (ins.lambda_m * r_n) / (2.0 * ins.v_mps ** 2)            # 1 / Ka(r)
    half_band = doppler_fraction * ins.prf_hz / 2.0

    # 3) RCMC at the reference range (bulk shift in range per Doppler row) and
    # 4) azimuth compression over a Hamming-weighted processed band |f| < half_band.
    for a0 in range(0, n_az, chunk):
        f = f_eta[a0:a0 + chunk]
        dn = (ins.lambda_m ** 2 * r_ref * f ** 2) / (8.0 * ins.v_mps ** 2) / ins.dr_m
        shift = xp.exp(2j * np.pi * xp.outer(dn, kfreq)).astype(c64)
        blk = xp.fft.ifft(xp.fft.fft(cube[a0:a0 + chunk], axis=1) * shift, axis=1)
        haz = xp.exp(-1j * np.pi * xp.outer(f ** 2, ka_inv)).astype(c64)
        w_az = xp.where(xp.abs(f) < half_band,
                        0.54 + 0.46 * xp.cos(np.pi * f / half_band), 0.0).astype(f32)
        cube[a0:a0 + chunk] = blk * haz * w_az[:, None]

    # 5) Back to azimuth time (column chunks), magnitude, 6) multilook in azimuth.
    n_ml = n_az // ml_az
    out = xp.empty((n_ml, n_rg), dtype=f32)
    for r0 in range(0, n_rg, chunk):
        col = xp.abs(xp.fft.ifft(cube[:, r0:r0 + chunk], axis=0)).astype(f32)
        out[:, r0:r0 + chunk] = col[:n_ml * ml_az].reshape(n_ml, ml_az, -1).mean(axis=1)
    return out


def to_log8(xp: Any, mag: Any, dynamic_range_db: float = 60.0,
            floor_percentile: float = 1.0) -> tuple[Any, dict[str, float]]:
    """Magnitude -> uint8 counts of 20*log10(mag). Returns (image, scale) where
    dB = db_lo + count * db_per_count (count 0 also holds everything below db_lo)."""
    db = 20.0 * xp.log10(xp.maximum(mag, xp.float32(1e-12)))
    db_lo = float(xp.percentile(db, floor_percentile))
    db_per_count = dynamic_range_db / 255.0
    counts = xp.clip(xp.rint((db - db_lo) / db_per_count), 0, 255).astype(xp.uint8)
    return counts, {"db_lo": round(db_lo, 6), "db_per_count": db_per_count,
                    "dynamic_range_db": dynamic_range_db}
