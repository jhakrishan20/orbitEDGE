"""ship_detect: sar.l1.quicklook -> det.ships (R0) + alert.ship (R0, only when ships found).

Detections are in quick-look pixels with their along-track / slant-range position. Lat/lon
needs the acquisition's orbit (ANC from the FC bridge, not recorded yet): until it exists
the products carry the quality flag `geolocation_unavailable` instead of a guess.
"""
from __future__ import annotations

from typing import Any

from orbitedge.sdk.plugin import Context

from .core import chip, detect, intensity_from_log8

C = 299_792_458.0


def run(ctx: Context) -> None:
    cfg = ctx.config
    ql = ctx.input("sar.l1.quicklook")
    img, meta = ql.array()
    power = intensity_from_log8(img, float(meta["db_lo"]), float(meta["db_per_count"]))
    dets, info = detect(power, int(cfg["cfar_guard"]), int(cfg["cfar_train"]),
                        float(cfg["pfa"]), int(cfg["min_px"]))

    ins = meta["instrument"]
    ml = int(meta["ml_azimuth"])
    dr = C / (2.0 * float(ins["fs_hz"]))
    dx_az = float(ins["v_mps"]) / float(ins["prf_hz"])
    n_az_full = int(meta["n_pulses"])
    records: list[dict[str, Any]] = []
    for i, d in enumerate(dets):
        records.append({**d.to_dict(), "id": i,
                        "along_track_m": round((d.az * ml - n_az_full / 2) * dx_az, 1),
                        "slant_range_m": round(float(ins["r_near_m"]) + d.rg * dr, 1),
                        "lat": None, "lon": None})
    flags = ["geolocation_unavailable"]
    t = {"start_ns": int(ql.manifest["time"]["start_ns"]),
         "end_ns": int(ql.manifest["time"]["end_ns"]),
         "time_base_version": int(ql.manifest["time"]["time_base_version"])}
    cfar = {"guard": int(cfg["cfar_guard"]), "train": int(cfg["cfar_train"]),
            "pfa": float(cfg["pfa"]), "alpha": round(info["alpha"], 4),
            "cells": info["cfar_cells"]}
    n = len(records)
    score = 1.0 if n > 0 else 0.0

    w = ctx.new_product("det.ships", "DERIVED", derived_from=[ql.product_id])
    w.write_cbor({"detections": records, "n_detections": n, "cfar": cfar,
                  "quicklook": ql.product_id, "grid": "quicklook (azimuth_ml, range)"})
    det_id = w.commit(time=t, quality_flags=flags,
                      extra={"n_detections": n, "score": score})
    if n > 0:
        px = int(cfg["chip_px"])
        chips = [chip(img, d.peak_az, d.peak_rg, px).tobytes() for d in dets]
        a = ctx.new_product("alert.ship", "DERIVED", derived_from=[ql.product_id, det_id])
        a.write_cbor({"detections": records, "n_detections": n, "chip_px": px,
                      "chip_dtype": "uint8", "chips": chips, "quicklook": ql.product_id,
                      "scale": {k: meta[k] for k in ("db_lo", "db_per_count")}})
        a.commit(time=t, quality_flags=flags, extra={"n_detections": n, "score": score})
    ctx.metrics.update({"n_detections": n, "cfar_cells": info["cfar_cells"]})
    ctx.log.info("ships_detected", n=n, acq_id=ctx.acq_id, alert=n > 0)
