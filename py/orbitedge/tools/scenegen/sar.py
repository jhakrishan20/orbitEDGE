"""Synthetic X-band stripmap SAR scene generator (BRIEF §7.1).

Generates raw echo blocks (complex, BAQ4-encoded) with a self-consistent geometry so
the companion quick-look (range-Doppler) focuses point targets to their truth pixels.
Deterministic from a seed. Generated block-by-block to keep memory small.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, BinaryIO

import numpy as np

from orbitedge.contracts import ids
from orbitedge.contracts.block import OE_BLOCK_VERSION, BlockHeader

from .baq import encode_block
from .oescene import SceneWriter

C = 299_792_458.0

# --- Fixed SAR parameters (BRIEF §7.1) ---
LAMBDA = 0.0311          # m (9.65 GHz)
V = 7600.0               # m/s platform speed
LA = 3.5                 # m antenna length
PRF = 5000.0             # Hz
R_NEAR = 575_000.0       # m near slant range
BW = 50e6                # Hz chirp bandwidth
TP = 10e-6               # s chirp duration (up-chirp)
FS = 60e6               # Hz range sampling (complex)
KR = BW / TP             # Hz/s chirp rate
N_RANGE = 4096           # range samples per echo line
N_PULSES = 8192          # pulses per scene
ECHO_LINES_PER_BLOCK = 256
SEG_LINES = 2048         # CAL + NOISE inserted every 2048 lines

DR = C / (2 * FS)        # slant-range sample spacing (m)
DX_AZ = V / PRF          # azimuth sample spacing (m)
TP_SAMPLES = int(round(TP * FS))  # 600

# --- Background and target levels (raw-data amplitudes) ---
# Homogeneous sea clutter and receiver noise are both modelled as white complex Gaussian
# in the raw domain (after the linear focusing chain this yields speckle with the system's
# resolution-cell correlation). CLUTTER_SIGMA sets the clutter; CNR_DB sets the noise.
CLUTTER_SIGMA = 1.0
CNR_DB = 10.0                                   # sea-clutter-to-noise ratio
NOISE_SIGMA = CLUTTER_SIGMA / (10.0 ** (CNR_DB / 20.0))
# Point-target raw amplitude per sqrt(RCS unit). Chosen so the RCS range used by the
# maritime scene (0.5..3.0) places ships ~25-35 dB above the sea background in the
# 4-look quick-look, a realistic span for small-to-medium vessels on open sea at X-band.
# Targets are therefore buried in the raw data and emerge only after focusing.
TARGET_AMP = 0.05

# Scene reference point (maritime, off a coast) for truth lat/lon.
LAT0 = 13.0
LON0 = 80.0
# Nominal ground-range spacing for the lat/lon map (incidence ~ 30 deg stand-in).
DX_GROUND_RANGE = DR / np.sin(np.deg2rad(30.0))


@dataclass(frozen=True)
class Target:
    range_bin: int   # closest-approach range bin (0..N_RANGE)
    az_bin: int      # zero-Doppler azimuth pulse index (0..N_PULSES)
    rcs: float       # relative radar cross section


def pixel_to_latlon(range_bin: int, az_bin_full: int) -> tuple[float, float]:
    """Map a (range_bin, full azimuth bin) to lat/lon via a local tangent plane."""
    y = (az_bin_full - N_PULSES / 2) * DX_AZ          # along-track metres
    x = (range_bin - N_RANGE / 2) * DX_GROUND_RANGE   # cross-track metres
    lat = LAT0 + y / 111_320.0
    lon = LON0 + x / (111_320.0 * np.cos(np.deg2rad(LAT0)))
    return float(lat), float(lon)


def maritime_targets(seed: int, n: int = 12) -> list[Target]:
    """Deterministic point targets in the central 50% of range and azimuth."""
    rng = np.random.default_rng(np.random.SeedSequence([seed, 0xA17]))
    targets = []
    for _ in range(n):
        rb = int(rng.integers(N_RANGE // 4, 3 * N_RANGE // 4))
        ab = int(rng.integers(N_PULSES // 4, 3 * N_PULSES // 4))
        rcs = float(np.round(rng.uniform(0.5, 3.0), 4))
        targets.append(Target(rb, ab, rcs))
    return targets


def _chirp(u: np.ndarray) -> np.ndarray:
    """Baseband-centred up-chirp: instantaneous frequency KR*(u - TP/2), i.e. -BW/2..+BW/2.

    Centring at baseband (as after I/Q demodulation at the carrier centre) keeps the
    50 MHz band inside the +-FS/2 = +-30 MHz complex-sampled spectrum, so it does not
    wrap across Nyquist (which would corrupt FFT-domain fractional delays such as RCMC).
    Zero outside the pulse 0 <= u <= TP.
    """
    uc = u - TP / 2.0
    return np.where((u >= 0.0) & (u <= TP), np.exp(1j * np.pi * KR * uc * uc), 0.0)


def _replica() -> np.ndarray:
    """Transmitted up-chirp replica, length N_RANGE (starts at sample 0)."""
    u = np.arange(N_RANGE) / FS
    return _chirp(u).astype(np.complex64)


def _cgauss(rng: np.random.Generator, shape: tuple[int, ...], sigma: float) -> np.ndarray:
    """Circular complex Gaussian with total std `sigma`."""
    z = rng.standard_normal(shape) + 1j * rng.standard_normal(shape)
    return z * (sigma / np.sqrt(2.0))


def _echo_block(block_idx: int, targets: list[Target], seed: int,
                clutter_sigma: float = CLUTTER_SIGMA,
                noise_sigma: float = NOISE_SIGMA) -> np.ndarray:
    """One echo block: (ECHO_LINES_PER_BLOCK, N_RANGE) complex64."""
    m0 = block_idx * ECHO_LINES_PER_BLOCK
    m = np.arange(m0, m0 + ECHO_LINES_PER_BLOCK)
    x_m = (m - N_PULSES / 2) * DX_AZ  # along-track position of each pulse (m)

    shape = (ECHO_LINES_PER_BLOCK, N_RANGE)
    clutter = _cgauss(np.random.default_rng(np.random.SeedSequence([seed, 1, block_idx])),
                      shape, clutter_sigma)
    noise = _cgauss(np.random.default_rng(np.random.SeedSequence([seed, 4, block_idx])),
                    shape, noise_sigma)
    blk = (clutter + noise).astype(np.complex64)

    win = np.arange(TP_SAMPLES + 8)

    for t in targets:
        r_t = R_NEAR + t.range_bin * DR
        x_t = (t.az_bin - N_PULSES / 2) * DX_AZ
        d = x_m - x_t
        # Full two-way main lobe: illuminated out to the first null (theta = lambda/La).
        half_beam = (LAMBDA / LA) * r_t
        lit = np.abs(d) <= half_beam
        if not np.any(lit):
            continue
        rows = np.nonzero(lit)[0]
        dd = d[lit]
        rng_slant = np.sqrt(r_t * r_t + dd * dd)                 # R(eta), float64
        n_center = (rng_slant - R_NEAR) * (2.0 / C) * FS          # fast-time sample
        amp = np.sqrt(t.rcs) * TARGET_AMP
        # Two-way amplitude pattern of a uniform aperture: sinc^2(La*theta/lambda).
        theta = dd / r_t
        taper = np.sinc(theta * LA / LAMBDA) ** 2
        phase = np.exp(-1j * 4.0 * np.pi * rng_slant / LAMBDA)

        n0 = np.floor(n_center).astype(np.int64) - 4             # (P,)
        col = n0[:, None] + win[None, :]                         # (P, W)
        u = (col - n_center[:, None]) / FS                        # fast-time offset
        chirp = _chirp(u)
        val = (amp * (taper * phase)[:, None] * chirp).astype(np.complex64)

        valid = (col >= 0) & (col < N_RANGE)
        row_idx = np.repeat(rows, win.size)[valid.ravel()]
        col_idx = col.ravel()[valid.ravel()]
        np.add.at(blk, (row_idx, col_idx), val.ravel()[valid.ravel()])

    return blk


def _noise_line(seg_idx: int, seed: int) -> np.ndarray:
    """NOISE calibration capture: receiver noise only (no transmit, so no clutter)."""
    rng = np.random.default_rng(np.random.SeedSequence([seed, 2, seg_idx]))
    return _cgauss(rng, (1, N_RANGE), NOISE_SIGMA).astype(np.complex64)


def scene_params() -> dict[str, Any]:
    return {
        "lambda_m": LAMBDA, "v_mps": V, "la_m": LA, "prf_hz": PRF, "r_near_m": R_NEAR,
        "bw_hz": BW, "tp_s": TP, "fs_hz": FS, "kr_hz_per_s": KR, "n_range": N_RANGE,
        "n_pulses": N_PULSES, "dr_m": DR, "dx_az_m": DX_AZ, "ml_azimuth": 4,
        "chirp": "baseband-centred up-chirp, -BW/2..+BW/2",
        "clutter_sigma": CLUTTER_SIGMA, "noise_sigma": round(NOISE_SIGMA, 6),
        "cnr_db": CNR_DB, "target_amp_per_sqrt_rcs": TARGET_AMP,
        "antenna": "two-way sinc^2, full main lobe",
    }


def generate(fh: BinaryIO, scene_name: str, targets: list[Target], seed: int) -> dict[str, Any]:
    """Write the .oescene to fh; return the truth dict."""
    n_echo_blocks = N_PULSES // ECHO_LINES_PER_BLOCK
    n_segs = N_PULSES // SEG_LINES
    echo_per_seg = SEG_LINES // ECHO_LINES_PER_BLOCK
    n_blocks = n_echo_blocks + 2 * n_segs  # + CAL + NOISE per segment

    header = {
        "format": "oescene",
        "scene": scene_name,
        "sensor": "sar",
        "stream_id": ids.OE_STREAM_SAR0,
        "sample_fmt": ids.OE_SF_BAQ4,
        "n_blocks": n_blocks,
        "params": scene_params(),
    }
    writer = SceneWriter(fh, header)

    replica = _replica().reshape(1, N_RANGE)
    seq = 0
    line_counter = 0
    t_ns = 0
    dt_echo_ns = int(ECHO_LINES_PER_BLOCK / PRF * 1e9)

    def common_hdr(kind: int, lines: int, first_line: int, eoa: bool) -> BlockHeader:
        nonlocal seq, t_ns
        h = BlockHeader(
            stream_id=ids.OE_STREAM_SAR0, seq=seq, fpga_time_ns=t_ns, kind=kind,
            flags=(ids.OE_BF_END_OF_ACQUISITION if eoa else 0), lines=lines,
            samples_or_px=N_RANGE, bands=1, first_line_index=first_line,
        )
        h.version = OE_BLOCK_VERSION
        seq += 1
        return h

    echo_idx = 0
    for seg in range(n_segs):
        # CAL (replica) then NOISE at the start of each 2048-line segment.
        writer.add_block(common_hdr(ids.OE_BK_SAR_CAL, 1, line_counter, False),
                         encode_block(replica))
        writer.add_block(common_hdr(ids.OE_BK_SAR_NOISE, 1, line_counter, False),
                         encode_block(_noise_line(seg, seed)))
        for _ in range(echo_per_seg):
            last = (echo_idx == n_echo_blocks - 1)
            blk = _echo_block(echo_idx, targets, seed)
            writer.add_block(
                common_hdr(ids.OE_BK_SAR_ECHO, ECHO_LINES_PER_BLOCK, line_counter, last),
                encode_block(blk),
            )
            line_counter += ECHO_LINES_PER_BLOCK
            t_ns += dt_echo_ns
            echo_idx += 1

    truth_targets = []
    for i, t in enumerate(targets):
        lat, lon = pixel_to_latlon(t.range_bin, t.az_bin)
        truth_targets.append({
            "id": i,
            "ql_range_bin": t.range_bin,
            # 4x azimuth multilook: full-res pulse a falls in multilook bin a // 4.
            "ql_azimuth_bin": t.az_bin // 4,
            "range_bin_full": t.range_bin,
            "az_bin_full": t.az_bin,
            "rcs": t.rcs,
            "lat": round(lat, 6),
            "lon": round(lon, 6),
        })
    return {
        "scene": scene_name,
        "sensor": "sar",
        "n_targets": len(targets),
        "targets": truth_targets,
        "params": scene_params(),
        "ql_range_bins": N_RANGE,
        "ql_azimuth_bins": N_PULSES // 4,
    }
