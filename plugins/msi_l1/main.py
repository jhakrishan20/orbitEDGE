"""msi_l1: msi.l0.lines -> msi.l1.toa (R1, uint16 reflectance proxy x 10^4) +
msi.l1.rgb_preview (R1, PNG). See core.py for the processing chain."""
from __future__ import annotations

import io

import numpy as np

from orbitedge.sdk.l0 import summarize_quality
from orbitedge.sdk.plugin import Context, PluginError

from .core import assemble, process, rgb_preview


def run(ctx: Context) -> None:
    cfg = ctx.config
    src = ctx.input("msi.l0.lines")
    frames = sorted(src.frames(), key=lambda f: f.header.seq_first)
    if not frames:
        raise PluginError("L0 product has no frames")
    px, lpb, bands = frames[0].header.dims
    if bands != len(cfg["bands"]):
        raise PluginError(f"L0 has {bands} bands, config describes {len(cfg['bands'])}")
    seq0 = frames[0].header.seq_first
    blocks = []
    for f in frames:
        p, lines, b = f.header.dims
        if (p, b) != (px, bands):
            raise PluginError(f"frame seq {f.header.seq_first}: dims {f.header.dims}")
        arr = np.frombuffer(f.payload, dtype="<u2").reshape(lines, bands, px)
        blocks.append(((f.header.seq_first - seq0) * lpb, arr))
    n_lines = (frames[-1].header.seq_last - seq0 + 1) * lpb
    t = {"start_ns": frames[0].header.t_start_ns, "end_ns": frames[-1].header.t_end_ns,
         "time_base_version": frames[-1].header.time_base_version}
    qflags = summarize_quality(frames)
    cube = assemble(blocks, n_lines)
    del blocks, frames

    toa, gain = process(cube, cfg["dark_dn"], cfg["line_delays"], float(cfg["dn_full_scale"]),
                        int(cfg["gain_half_window"]))
    del cube
    q = float(cfg["toa_quantum"])
    toa_u16 = np.clip(np.rint(toa / q), 0, 65535).astype(np.uint16)
    rgb = rgb_preview(toa, tuple(cfg["rgb_bands"]), int(cfg["preview_step"]))
    del toa

    gain_std = round(float(np.std(gain)), 6)

    w = ctx.new_product("msi.l1.toa", "L1", derived_from=[src.product_id])
    w.write_array(toa_u16, {"axes": ["band", "line", "px"], "bands": list(cfg["bands"]),
                            "scale": q, "units": "TOA reflectance proxy",
                            "registered": True, "first_scene_line": 0})
    toa_id = w.commit(time=t, quality_flags=qflags, cal_version=str(cfg["cal_version"]),
                      extra={"lines": int(toa_u16.shape[1]), "px": int(toa_u16.shape[2]),
                             "flat_field_gain_std": gain_std})

    png = io.BytesIO()
    from PIL import Image
    Image.fromarray(rgb, "RGB").save(png, format="PNG", optimize=True)
    r = ctx.new_product("msi.l1.rgb_preview", "L1", derived_from=[toa_id])
    r.write(png.getvalue())
    r.commit(time=t, quality_flags=qflags, cal_version=str(cfg["cal_version"]),
             extra={"format": "png", "width": int(rgb.shape[1]), "height": int(rgb.shape[0])})
    ctx.metrics.update({"lines": int(toa_u16.shape[1]), "flat_field_gain_std": gain_std})
    ctx.log.info("msi_l1_done", acq_id=ctx.acq_id, lines=int(toa_u16.shape[1]),
                 gain_std=gain_std)
