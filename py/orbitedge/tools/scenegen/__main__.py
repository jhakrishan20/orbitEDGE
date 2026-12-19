"""oe-scenegen — deterministic synthetic scenes + ground truth (BRIEF §7).

Writes <out>/<name>.oescene and <out>/<name>.truth.json for all four scenes (or one
named scene). Fully deterministic from fixed per-scene seeds; prints SHA-256 hashes so
the gate can confirm byte-identical output across runs.

Ground truth (*.truth.json) is for tests and the ground console ONLY — never read by
onboard code (BRIEF §0.5).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

from . import msi, sar

# name -> (sensor, kwargs, seed)
SCENES: dict[str, dict] = {
    "sar_maritime_12ships": {"sensor": "sar", "seed": 1001, "targets": "maritime"},
    "sar_empty_sea": {"sensor": "sar", "seed": 1002, "targets": "none"},
    "msi_coast_cloudy": {"sensor": "msi", "seed": 2001, "cloud_target": 0.85},
    "msi_coast_clear": {"sensor": "msi", "seed": 2002, "cloud_target": 0.10},
}


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def generate_scene(name: str, out_dir: Path) -> dict:
    cfg = SCENES[name]
    oescene_path = out_dir / f"{name}.oescene"
    truth_path = out_dir / f"{name}.truth.json"

    with open(oescene_path, "wb") as fh:
        if cfg["sensor"] == "sar":
            targets = sar.maritime_targets(cfg["seed"]) if cfg["targets"] == "maritime" else []
            truth = sar.generate(fh, name, targets, cfg["seed"])
        else:
            truth = msi.generate(fh, name, cfg["cloud_target"], cfg["seed"])

    with open(truth_path, "w", encoding="utf-8") as fh:
        json.dump(truth, fh, sort_keys=True, separators=(",", ":"))

    return {
        "scene": name,
        "oescene": oescene_path.name,
        "oescene_bytes": oescene_path.stat().st_size,
        "oescene_sha256": _sha256(oescene_path),
        "truth_sha256": _sha256(truth_path),
    }


def main() -> int:
    ap = argparse.ArgumentParser(prog="oe-scenegen")
    ap.add_argument("--out", default="scenes", help="output directory (default: scenes)")
    ap.add_argument("--scene", default=None, help="generate only this scene")
    args = ap.parse_args()

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    names = [args.scene] if args.scene else list(SCENES)
    for name in names:
        if name not in SCENES:
            sys.stderr.write(f"unknown scene: {name}; known: {', '.join(SCENES)}\n")
            return 2
        info = generate_scene(name, out_dir)
        print(json.dumps(info, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
