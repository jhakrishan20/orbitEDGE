"""sar_quicklook: sar.l0.echo + sar.l0.cal -> sar.l1.quicklook (R1, 8-bit log magnitude,
4x azimuth multilook). CuPy when OE_GPU allows, else NumPy, same code (see core.py)."""
from __future__ import annotations

import time
from typing import Any

import numpy as np

from orbitedge.sdk.baq import decode_block
from orbitedge.sdk.l0 import summarize_quality
from orbitedge.sdk.plugin import Context, PluginError

from .core import Instrument, focus, to_log8


def load_echoes(ctx: Context) -> tuple[np.ndarray, np.ndarray, dict[str, Any], list[str]]:
    echo, cal = ctx.input("sar.l0.echo"), ctx.input("sar.l0.cal")
    frames = sorted(echo.frames(), key=lambda f: f.header.seq_first)
    if not frames:
        raise PluginError("echo product has no frames")
    n_rg = frames[0].header.dims[0]
    n_lines = sum(f.header.dims[1] for f in frames)
    cube = np.empty((n_lines, n_rg), dtype=np.complex64)
    row = 0
    for f in frames:
        samples, lines, _ = f.header.dims
        if samples != n_rg:
            raise PluginError(f"echo frame seq {f.header.seq_first}: {samples} range samples, "
                              f"expected {n_rg}")
        decode_block(f.payload, lines, samples, out=cube[row:row + lines])
        row += lines
    cal_frames = sorted(cal.frames(), key=lambda f: f.header.seq_first)
    if not cal_frames:
        raise PluginError("CAL product has no replica frame")
    c0 = cal_frames[0]
    replica = decode_block(c0.payload, c0.header.dims[1], c0.header.dims[0])[0]
    t = {"start_ns": min(f.header.t_start_ns for f in frames),
         "end_ns": max(f.header.t_end_ns for f in frames),
         "time_base_version": frames[-1].header.time_base_version}
    return cube, replica, t, summarize_quality(frames)


def run(ctx: Context) -> None:
    cfg = ctx.config
    ins = Instrument.from_config(cfg["instrument"])
    ml = int(cfg["ml_azimuth"])
    echo, cal = ctx.input("sar.l0.echo"), ctx.input("sar.l0.cal")
    cube, replica, t, qflags = load_echoes(ctx)
    n_lines = cube.shape[0] // ml * ml
    cube = cube[:n_lines]

    be = ctx.backend
    t0 = time.perf_counter()
    cube_d = be.to_device(cube)
    del cube
    mag = focus(be.xp, cube_d, be.to_device(replica), ins, ml_az=ml,
                doppler_fraction=float(cfg["doppler_fraction"]), chunk=int(cfg["chunk"]))
    del cube_d
    img_d, scale = to_log8(be.xp, mag, float(cfg["dynamic_range_db"]),
                           float(cfg["floor_percentile"]))
    img = be.to_host(img_d)
    be.synchronize()
    runtime_s = round(time.perf_counter() - t0, 3)

    meta = {"axes": ["azimuth_ml", "range"], "ml_azimuth": ml, "n_pulses": n_lines,
            "instrument": cfg["instrument"], **scale}
    w = ctx.new_product("sar.l1.quicklook", "L1", derived_from=[echo.product_id,
                                                                 cal.product_id])
    w.write_array(img, meta)
    w.commit(time=t, quality_flags=qflags,
             extra={"backend": be.name, "runtime_s": runtime_s, "score": float(cfg["score"]),
                    "shape": list(img.shape), **scale})
    ctx.metrics.update({"backend": be.name, "focus_s": runtime_s, "lines": n_lines})
    ctx.log.info("quicklook_done", backend=be.name, runtime_s=runtime_s, shape=list(img.shape),
                 acq_id=ctx.acq_id)
