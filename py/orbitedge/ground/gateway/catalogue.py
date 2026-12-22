"""Ground catalogue (BRIEF §6.10): verified products under
`catalogue/<acq_id>/<product_id>/` with the data, the signed manifest, a STAC-like
`item.json` (id, type, time, footprint, assets, lineage) and, for L1 products and alerts,
a PNG preview. Items appear atomically (built in a temp directory, then renamed), and each
is appended to `catalogue/index.jsonl` for the console (M7).
"""
from __future__ import annotations

import io
import json
import os
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import cbor2

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
OEA_MAGIC = b"OEA1"


def iso(ns: int) -> str | None:
    if not ns:
        return None
    return datetime.fromtimestamp(ns / 1e9, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def jsonable(v: Any, depth: int = 0) -> Any:
    """Manifest `extra` for JSON: bytes become a short note, deep nesting is cut."""
    if isinstance(v, (bytes, bytearray)):
        return f"<{len(v)} bytes>"
    if depth > 6:
        return "<...>"
    if isinstance(v, dict):
        return {str(k): jsonable(x, depth + 1) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        if len(v) > 64:
            return [jsonable(x, depth + 1) for x in v[:64]] + [f"<{len(v) - 64} more>"]
        return [jsonable(x, depth + 1) for x in v]
    if isinstance(v, float) and v != v:
        return None
    return v


def data_kind(head: bytes, level: str) -> str:
    if head.startswith(PNG_MAGIC):
        return "png"
    if head.startswith(OEA_MAGIC):
        return "oea"
    if level == "L0":
        return "bin"
    return "cbor"


def _png(img: Any) -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.fromarray(img).save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def _fit(img: Any, max_px: int) -> Any:
    step = max(1, -(-max(img.shape[0], img.shape[1]) // max_px))
    return img[::step, ::step]


def _stretch(a: Any) -> Any:
    import numpy as np
    lo, hi = np.percentile(a, (1.0, 99.0))
    out = (a.astype(np.float32) - lo) / max(float(hi - lo), 1e-9)
    return (np.clip(out, 0.0, 1.0) * 255.0 + 0.5).astype(np.uint8)


def make_preview(path: Path, kind: str, man: dict[str, Any], max_px: int,
                 rgb_bands: tuple[int, int, int]) -> bytes | None:
    """PNG preview for L1 products and alerts (None for other products)."""
    level, ptype = man["level"], man["type"]
    if kind == "png":
        return path.read_bytes()
    if kind == "oea" and level in ("L1", "FUSED"):
        import numpy as np

        from orbitedge.sdk.arrays import decode
        with open(path, "rb") as f:
            buf = f.read()
        arr, _meta = decode(buf)
        if arr.ndim == 2:
            img = arr if arr.dtype == np.uint8 else _stretch(arr)
            return _png(_fit(np.ascontiguousarray(img), max_px))
        if arr.ndim == 3 and arr.shape[0] > max(rgb_bands):
            step = max(1, -(-max(arr.shape[1], arr.shape[2]) // max_px))
            rgb = np.stack([arr[b, ::step, ::step] for b in rgb_bands], axis=-1)
            return _png(np.ascontiguousarray(_stretch(rgb)))
        return None
    if ptype.startswith("alert.") and kind == "cbor":
        import numpy as np
        rec = cbor2.loads(path.read_bytes())
        chips, px = rec.get("chips") or [], int(rec.get("chip_px", 0))
        if not chips or px <= 0:
            return None
        cols = min(len(chips), 6)
        rows = -(-len(chips) // cols)
        mosaic = np.zeros((rows * (px + 2), cols * (px + 2)), dtype=np.uint8)
        for i, c in enumerate(chips):
            r, k = divmod(i, cols)
            tile = np.frombuffer(bytes(c), dtype=np.uint8)
            if tile.size != px * px:
                continue
            mosaic[r * (px + 2): r * (px + 2) + px, k * (px + 2): k * (px + 2) + px] = \
                tile.reshape(px, px)
        return _png(mosaic)
    return None


def write_item(catalogue: Path, man: dict[str, Any], manifest_raw: bytes, data_path: Path,
               sha256: bytes, pass_ids: list[int], max_px: int,
               rgb_bands: tuple[int, int, int]) -> tuple[dict[str, Any], str | None]:
    """Move the verified data into the catalogue; returns (item, preview error or None)."""
    pid, acq = int(man["product_id"]), int(man["acq_id"])
    final = catalogue / f"{acq:016x}" / f"{pid:016x}"
    tmp = final.with_name(final.name + ".tmp")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    with open(data_path, "rb") as f:
        head = f.read(16)
    kind = data_kind(head, man["level"])
    data_name = f"data.{kind}"
    os.replace(data_path, tmp / data_name)
    (tmp / "manifest.cbor").write_bytes(manifest_raw)
    assets: dict[str, Any] = {
        "data": {"href": data_name, "size": int(man["size"]), "sha256": sha256.hex(),
                 "format": kind},
        "manifest": {"href": "manifest.cbor", "signed": "ed25519"},
    }
    preview_err = None
    try:
        png = make_preview(tmp / data_name, kind, man, max_px, rgb_bands)
        if png is not None:
            (tmp / "preview.png").write_bytes(png)
            assets["preview"] = {"href": "preview.png", "format": "png"}
    except Exception as e:  # noqa: BLE001 — a preview never blocks the ACK
        preview_err = f"{type(e).__name__}: {e}"
    fp = man.get("footprint")
    geometry = None
    if fp:
        ring = [[float(p[1]), float(p[0])] for p in fp]
        if ring and ring[0] != ring[-1]:
            ring.append(ring[0])
        geometry = {"type": "Polygon", "coordinates": [ring]}
    t = man.get("time", {})
    item: dict[str, Any] = {
        "stac_version": "1.0.0", "type": "Feature", "id": f"{pid:016x}",
        "geometry": geometry,
        "properties": {
            "product_id": pid, "acq_id": acq, "product_type": man["type"],
            "level": man["level"], "retention_class": man["retention_class"],
            "start_datetime": iso(int(t.get("start_ns", 0))),
            "end_datetime": iso(int(t.get("end_ns", 0))),
            "created_mission": iso(int(man.get("created", {}).get("mission_time_ns", 0))),
            "producer": man.get("producer"), "config_hash": man.get("config_hash"),
            "cal_version": man.get("cal_version"),
            "priority_initial": man.get("priority_initial"),
            "quality_flags": man.get("quality_flags", []), "extra": jsonable(man.get("extra")),
            "verified": True, "received": iso(time.time_ns()), "pass_ids": sorted(pass_ids),
        },
        "assets": assets,
        "lineage": {"requires": list(man["parents"].get("requires", [])),
                    "derived_from": list(man["parents"].get("derived_from", []))},
    }
    (tmp / "item.json").write_text(json.dumps(item, indent=2, sort_keys=True))
    if final.exists():
        shutil.rmtree(final)
    os.replace(tmp, final)
    with open(catalogue / "index.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({"id": item["id"], "product_id": pid, "acq_id": acq,
                            "type": man["type"], "level": man["level"],
                            "path": str(final.relative_to(catalogue)),
                            "received": iso(time.time_ns()),
                            "preview": "preview" in assets}) + "\n")
    return item, preview_err
