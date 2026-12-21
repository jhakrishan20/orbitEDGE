"""cloud_screen: msi.l1.toa -> mask.cloud (R0, bit-packed) + scene score; above
`reject_threshold` it requests the acquisition tag `rejected_scene`."""
from __future__ import annotations

import numpy as np

from orbitedge.sdk.plugin import Context

from .core import cloud_mask


def run(ctx: Context) -> None:
    cfg = ctx.config
    src = ctx.input("msi.l1.toa")
    toa, meta = src.array()
    mask = cloud_mask(toa, cfg["thresholds"], float(meta.get("scale", 1.0)))
    cf = float(mask.mean())
    score = round(1.0 - cf, 6)
    rejected = cf > float(cfg["reject_threshold"])

    w = ctx.new_product("mask.cloud", "DERIVED", derived_from=[src.product_id])
    w.write_array(np.packbits(mask, axis=1),
                  {"packing": "np.packbits axis=1 (px), MSB first", "shape": list(mask.shape),
                   "first_scene_line": int(meta.get("first_scene_line", 0))})
    t = src.manifest["time"]
    w.commit(time={k: int(t[k]) for k in ("start_ns", "end_ns", "time_base_version")},
             extra={"cloud_fraction": round(cf, 6), "score": score, "rejected": rejected,
                    "reject_threshold": float(cfg["reject_threshold"])})
    if rejected:
        ctx.request_tags(["rejected_scene"])
    ctx.metrics.update({"cloud_fraction": round(cf, 6), "rejected": rejected})
    ctx.log.info("cloud_screened", acq_id=ctx.acq_id, cloud_fraction=round(cf, 4),
                 rejected=rejected)
