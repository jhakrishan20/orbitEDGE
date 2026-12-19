"""SAR quick-look preview (dev/sanity tool, BRIEF §11 M1 gate).

Reads a SAR `.oescene`, focuses the raw echoes with a range-Doppler processor, and (when
given the truth) checks every point target focuses within 2 px of its truth pixel. This is
a dev-only sanity check before the real `sar_quicklook` plugin (M5). Being a dev/test tool,
it may read ground truth; onboard code never does.

Usage:
    python -m orbitedge.tools.ql_preview scenes/sar_maritime_12ships.oescene \
        [--truth scenes/sar_maritime_12ships.truth.json] [--png out.png]
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np

from orbitedge.contracts import ids
from orbitedge.tools.scenegen import sar
from orbitedge.tools.scenegen.baq import decode_block
from orbitedge.tools.scenegen.oescene import iter_blocks, read_header


def load_echoes(path: Path) -> tuple[np.ndarray, np.ndarray]:
    """Return (echo cube [N_PULSES, N_RANGE] complex64, replica [N_RANGE] complex64)."""
    with open(path, "rb") as fh:
        read_header(fh)
        echo_lines: list[np.ndarray] = []
        replica = None
        for hdr, payload in iter_blocks(fh):
            if hdr.kind == ids.OE_BK_SAR_ECHO:
                echo_lines.append(decode_block(payload, hdr.lines, hdr.samples_or_px))
            elif hdr.kind == ids.OE_BK_SAR_CAL and replica is None:
                replica = decode_block(payload, hdr.lines, hdr.samples_or_px)[0]
    if replica is None:
        raise ValueError("no CAL block (replica) in scene")
    cube = np.concatenate(echo_lines, axis=0)
    return cube, replica


def focus(cube: np.ndarray, replica: np.ndarray, ml_az: int = 4,
          doppler_fraction: float = 0.7) -> np.ndarray:
    """Range-Doppler focusing -> magnitude image, multilooked ml_az in azimuth.

    Standard sidelobe/ambiguity control: the range reference is Hamming-weighted over the
    chirp support, and azimuth compression uses a Hamming-weighted processed Doppler band
    of `doppler_fraction * PRF` (energy aliased from beyond +-PRF/2 lands near the band
    edges and is excluded/attenuated).
    """
    n_az, n_rg = cube.shape

    # 1) Range compression: matched filter with the Hamming-weighted CAL replica.
    support = np.abs(replica) > 0
    ref = replica.copy()
    ref[support] *= np.hamming(int(support.sum())).astype(np.float32)
    rep_f = np.fft.fft(ref, n=n_rg)
    rc = np.fft.ifft(np.fft.fft(cube, axis=1) * np.conj(rep_f), axis=1)

    # 2) Azimuth FFT -> range-Doppler.
    saz = np.fft.fft(rc, axis=0)

    f_eta = np.fft.fftfreq(n_az, d=1.0 / sar.PRF)       # Hz
    r_n = sar.R_NEAR + np.arange(n_rg) * sar.DR
    r_ref = sar.R_NEAR + (n_rg / 2) * sar.DR

    # 3) Bulk RCMC at the reference range (migration varies <2% across the swath).
    dn_ref = (sar.LAMBDA ** 2 * r_ref * f_eta ** 2) / (8.0 * sar.V ** 2) / sar.DR  # samples
    kfreq = np.fft.fftfreq(n_rg)                        # cycles/sample
    shift = np.exp(2j * np.pi * np.outer(dn_ref, kfreq))  # (az, rg_freq)
    saz = np.fft.ifft(np.fft.fft(saz, axis=1) * shift, axis=1)

    # 4) Azimuth compression (range-dependent FM rate Ka = 2 v^2 / (lambda r)) over a
    #    Hamming-weighted processed Doppler band |f| < doppler_fraction * PRF / 2.
    ka = 2.0 * sar.V ** 2 / (sar.LAMBDA * r_n)          # (n_rg,)
    haz = np.exp(-1j * np.pi * np.outer(f_eta ** 2, 1.0 / ka))  # (az, rg)
    half_band = doppler_fraction * sar.PRF / 2.0
    w_az = np.where(np.abs(f_eta) < half_band,
                    0.54 + 0.46 * np.cos(np.pi * f_eta / half_band), 0.0)
    saz *= haz * w_az[:, None]

    # 5) Back to azimuth time; magnitude.
    focused = np.fft.ifft(saz, axis=0)
    mag = np.abs(focused).astype(np.float32)

    # 6) Multilook in azimuth.
    n_ml = (n_az // ml_az) * ml_az
    mag = mag[:n_ml].reshape(n_ml // ml_az, ml_az, n_rg).mean(axis=1)
    return mag  # (azimuth_ml, range)


def check_targets(mag: np.ndarray, truth: dict, win: int = 6) -> tuple[bool, list[dict]]:
    results = []
    ok = True
    med = float(np.median(mag))
    for t in truth["targets"]:
        az, rg = t["ql_azimuth_bin"], t["ql_range_bin"]
        a0, a1 = max(0, az - win), min(mag.shape[0], az + win + 1)
        r0, r1 = max(0, rg - win), min(mag.shape[1], rg + win + 1)
        sub = mag[a0:a1, r0:r1]
        da, dr = np.unravel_index(int(np.argmax(sub)), sub.shape)
        peak_az, peak_rg = int(a0 + da), int(r0 + dr)
        off = max(abs(peak_az - az), abs(peak_rg - rg))
        peak_val = float(mag[peak_az, peak_rg])
        snr = peak_val / med if med > 0 else float("inf")
        passed = off <= 2 and snr > 10.0
        ok = ok and passed
        results.append({
            "id": t["id"], "truth": [az, rg], "peak": [peak_az, peak_rg],
            "offset_px": int(off), "snr": round(snr, 1),
            "peak_over_median_db": round(float(20 * np.log10(snr)), 1), "pass": passed,
        })
    return ok, results


def save_png(mag: np.ndarray, path: Path) -> None:
    from PIL import Image
    img = np.log1p(mag)
    img = (255 * (img - img.min()) / max(1e-9, img.max() - img.min())).astype(np.uint8)
    Image.fromarray(img).save(path)


def main() -> int:
    ap = argparse.ArgumentParser(prog="ql_preview")
    ap.add_argument("oescene")
    ap.add_argument("--truth", default=None)
    ap.add_argument("--png", default=None)
    args = ap.parse_args()

    cube, replica = load_echoes(Path(args.oescene))
    mag = focus(cube, replica)
    print(json.dumps({"image_shape": list(mag.shape)}))

    if args.png:
        save_png(mag, Path(args.png))

    truth_path = args.truth
    if truth_path is None:
        cand = Path(str(args.oescene).replace(".oescene", ".truth.json"))
        if cand.exists():
            truth_path = str(cand)
    if truth_path:
        with open(truth_path, encoding="utf-8") as fh:
            truth = json.load(fh)
        ok, results = check_targets(mag, truth)
        for r in results:
            print(json.dumps(r, sort_keys=True))
        print(json.dumps({"all_focus_within_2px": ok, "n_targets": len(results)}))
        return 0 if ok else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
