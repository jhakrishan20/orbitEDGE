"""BRIEF §8 acceptance numbers, measured on the products of one real chain run (conftest).

Reference data a test may use: the scene truth files and, for the MSI metrics, the scene
generator's own noise-free model of each scene (land/water mask, cloud opacity, spectra).
Onboard code never sees any of it.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from orbitedge.tools.scenegen import msi as gen
from orbitedge.tools.scenegen.__main__ import SCENES as SCENE_CFG
from orbitedge.tools.scenegen.oescene import iter_blocks, read_header

ROOT = Path(__file__).resolve().parents[2]
MSI = ("msi_coast_cloudy", "msi_coast_clear")
DARK = np.array([20, 18, 16, 15, 14, 13, 12], dtype=np.float32)  # sensor characterisation


# ----------------------------------------------------------------------------- helpers
def truth(scene: str) -> dict[str, Any]:
    return dict(json.loads((ROOT / "scenes" / f"{scene}.truth.json").read_text()))


def _clean_scene(scene: str, n_lines: int) -> np.ndarray:
    """Noise-free, stripe-free DN of each band at scene lines 0..n_lines-1, (7, n, px)."""
    cfg = SCENE_CFG[scene]
    field = gen._cloud_field(cfg["seed"])
    thr = float(np.quantile(field, 1.0 - cfg["cloud_target"]))
    op = np.clip((field - thr) / max(1e-6, 1.0 - thr), 0.0, 1.0)[:n_lines]
    land = gen._land_water_mask()[:n_lines]
    return np.stack([np.where(land, gen.LAND_DN[k], gen.WATER_DN[k]) * (1 - op)
                     + gen.CLOUD_DN * op for k in range(gen.N_BANDS)]).astype(np.float32)


def _raw_scene(scene: str) -> np.ndarray:
    """The scene's raw DN as transmitted (band delays and stripes in), (7, lines, px)."""
    cube = np.zeros((gen.N_BANDS, gen.N_LINES, gen.N_PX), dtype=np.float32)
    with open(ROOT / "scenes" / f"{scene}.oescene", "rb") as fh:
        read_header(fh)
        for h, pl in iter_blocks(fh):
            blk = np.frombuffer(pl, "<u2").reshape(h.lines, h.bands, h.samples_or_px)
            cube[:, h.first_line_index:h.first_line_index + h.lines] = blk.transpose(1, 0, 2)
    return cube - DARK[:, None, None]


def _line_lag(img: np.ndarray, ref: np.ndarray, lags: range) -> int:
    """Line offset L maximising the correlation of img[l + L] with ref[l] (every 8th px)."""
    a = img[:, ::8].astype(np.float64)
    b = ref[:, ::8].astype(np.float64)
    best, best_c = 0, -2.0
    for lag in lags:
        if lag >= 0:
            x, y = a[lag:], b[:b.shape[0] - lag]
        else:
            x, y = a[:lag], b[-lag:]
        n = min(len(x), len(y))
        x, y = x[:n] - x[:n].mean(), y[:n] - y[:n].mean()
        c = float((x * y).sum() / np.sqrt((x * x).sum() * (y * y).sum()))
        if c > best_c:
            best, best_c = lag, c
    return best


def _stripe(img_over_clean: np.ndarray, w: int = 63) -> float:
    """Column-to-column std of the column means of image / noise-free scene (stripes)."""
    cm = img_over_clean.mean(axis=0, dtype=np.float64)
    trend = np.convolve(np.pad(cm, w // 2, mode="reflect"), np.ones(w) / w, "valid")
    return float(np.std(cm / trend - 1.0))


def _toa(run: dict[str, Any], scene: str) -> tuple[np.ndarray, dict[str, Any]]:
    arr, meta = run["scenes"][scene]["data"]["msi.l1.toa"]
    return arr.astype(np.float32) * float(meta["scale"]), meta


def _row(run: dict[str, Any], scene: str, type_: str) -> dict[str, Any]:
    rows = [r for r in run["scenes"][scene]["rows"] if r["type"] == type_]
    assert len(rows) == 1, f"{scene}: {len(rows)} {type_} products"
    return rows[0]


def _log_events(run: dict[str, Any], component: str, event: str) -> list[dict[str, Any]]:
    out = []
    for line in run["logs"].get(component, "").splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if rec.get("event") == event:
            out.append(rec)
    return out


# ----------------------------------------------------------------------------- pipeline
def test_pipeline_ran_clean(m5_run: dict[str, Any]) -> None:
    hk = m5_run["pipeline_hk"]
    assert hk["runs_completed"] == 4 and hk["runs_failed"] == 0, hk
    assert hk["steps_failed"] == 0 and hk["requests_failed"] == 0, hk
    assert all(c == 0 for c in m5_run["codes"].values()), m5_run["codes"]
    assert m5_run["fsck"].ok, m5_run["fsck"].errors[:10]
    want = {"sar_maritime_12ships": {"sar.l1.quicklook", "det.ships", "alert.ship"},
            "sar_empty_sea": {"sar.l1.quicklook", "det.ships"},
            "msi_coast_cloudy": {"msi.l1.toa", "msi.l1.rgb_preview", "mask.cloud"},
            "msi_coast_clear": {"msi.l1.toa", "msi.l1.rgb_preview", "mask.cloud"}}
    for scene, types in want.items():
        got = {r["type"] for r in m5_run["scenes"][scene]["rows"] if r["level"] not in
               ("L0", "CAL")}
        assert got == types, (scene, got)
        for t in types:
            m = m5_run["scenes"][scene]["manifests"][t]
            assert m["producer"]["component"].startswith("plugin:"), m["producer"]
            assert m["config_hash"] and m["parents"]["derived_from"], (t, m["parents"])
    # Retention classes follow the level (BRIEF §8 table).
    cls = {r["type"]: r["retention_class"] for s in m5_run["scenes"].values() for r in s["rows"]}
    assert cls["msi.l1.toa"] == cls["msi.l1.rgb_preview"] == cls["sar.l1.quicklook"] == "R1"
    assert cls["mask.cloud"] == cls["det.ships"] == cls["alert.ship"] == "R0"


# ----------------------------------------------------------------------------- msi_l1
@pytest.mark.parametrize("scene", MSI)
def test_msi_l1_band_registration_error_zero_lines(m5_run: dict[str, Any], scene: str) -> None:
    toa, meta = _toa(m5_run, scene)
    assert meta["first_scene_line"] == 0
    clean = _clean_scene(scene, toa.shape[1])
    raw = _raw_scene(scene)
    for k in range(gen.N_BANDS):
        # The measurement sees the focal-plane delay in the raw data ...
        assert _line_lag(raw[k, :toa.shape[1]], clean[k], range(-20, 91)) == 12 * k, k
        # ... and none left in L1.
        assert _line_lag(toa[k], clean[k], range(-20, 91)) == 0, (scene, k)


@pytest.mark.parametrize("scene", MSI)
def test_msi_l1_flat_field_removes_stripes_5x(m5_run: dict[str, Any], scene: str) -> None:
    toa, _meta = _toa(m5_run, scene)
    n = toa.shape[1]
    clean = _clean_scene(scene, n)
    raw = _raw_scene(scene)
    ratios = []
    for k in range(gen.N_BANDS):
        before = _stripe(raw[k, 12 * k:12 * k + n] / clean[k])
        after = _stripe(toa[k] * 4095.0 / clean[k])
        ratios.append(before / after)
    print(f"{scene} stripe reduction per band: {[round(r, 1) for r in ratios]}")
    assert min(ratios) >= 5.0, ratios


# ----------------------------------------------------------------------------- cloud_screen
@pytest.mark.parametrize("scene", MSI)
def test_cloud_fraction_within_0_10_of_truth(m5_run: dict[str, Any], scene: str) -> None:
    m = m5_run["scenes"][scene]["manifests"]["mask.cloud"]
    cf = float(m["extra"]["cloud_fraction"])
    want = float(truth(scene)["cloud_fraction"])
    packed, meta = m5_run["scenes"][scene]["data"]["mask.cloud"]
    lines, px = meta["shape"]
    mask = np.unpackbits(packed, axis=1)[:, :px]
    assert mask.shape == (lines, px)
    assert abs(float(mask.mean()) - cf) < 1e-6            # the extra describes the mask
    print(f"{scene}: cloud fraction {cf:.4f} vs truth {want:.4f}")
    assert abs(cf - want) <= 0.10, (cf, want)


def test_cloudy_scene_rejected_clear_scene_accepted(m5_run: dict[str, Any]) -> None:
    cloudy = m5_run["scenes"]["msi_coast_cloudy"]
    clear = m5_run["scenes"]["msi_coast_clear"]
    assert cloudy["manifests"]["mask.cloud"]["extra"]["rejected"] is True
    assert clear["manifests"]["mask.cloud"]["extra"]["rejected"] is False
    tagged = {(e["acq_id"], tuple(e["tags"])) for e in
              _log_events(m5_run, "oe-stored", "acquisition_tagged")}
    assert (cloudy["acq_id"], ("rejected_scene",)) in tagged, tagged
    assert not any(a == clear["acq_id"] for a, _ in tagged), tagged


# ----------------------------------------------------------------------------- sar_quicklook
def test_sar_quicklook_targets_within_2px(m5_run: dict[str, Any]) -> None:
    img, meta = m5_run["scenes"]["sar_maritime_12ships"]["data"]["sar.l1.quicklook"]
    assert img.dtype == np.uint8 and meta["ml_azimuth"] == 4
    t = truth("sar_maritime_12ships")
    assert img.shape == (t["ql_azimuth_bins"], t["ql_range_bins"])
    offsets = []
    for tg in t["targets"]:
        a, r = tg["ql_azimuth_bin"], tg["ql_range_bin"]
        sub = img[a - 6:a + 7, r - 6:r + 7].astype(np.int32)
        da, dr = np.unravel_index(int(np.argmax(sub)), sub.shape)
        offsets.append(max(abs(int(da) - 6), abs(int(dr) - 6)))
    print(f"quick-look peak offsets (px): {offsets}")
    assert max(offsets) <= 2, offsets


def test_sar_quicklook_runtime_recorded(m5_run: dict[str, Any]) -> None:
    for scene in ("sar_maritime_12ships", "sar_empty_sea"):
        extra = m5_run["scenes"][scene]["manifests"]["sar.l1.quicklook"]["extra"]
        assert extra["backend"] in ("numpy", "cupy") and extra["runtime_s"] > 0, extra
        print(f"{scene}: sar_quicklook {extra['backend']} {extra['runtime_s']} s")


# ----------------------------------------------------------------------------- ship_detect
def test_ship_detect_recall_and_false_alarms(m5_run: dict[str, Any]) -> None:
    s = m5_run["scenes"]["sar_maritime_12ships"]
    dets = s["data"]["det.ships"]["detections"]
    targets = [(t["ql_azimuth_bin"], t["ql_range_bin"])
               for t in truth("sar_maritime_12ships")["targets"]]
    matched, false_alarms = set(), []
    for d in dets:
        dist = [max(abs(d["az"] - a), abs(d["rg"] - r)) for a, r in targets]
        i = int(np.argmin(dist))
        if dist[i] <= 3.0 and i not in matched:
            matched.add(i)
        else:
            false_alarms.append(d)
    recall = len(matched) / len(targets)
    print(f"ship_detect: recall {recall:.3f} ({len(matched)}/{len(targets)}), "
          f"false alarms {len(false_alarms)}")
    assert recall >= 0.9, (recall, dets)
    assert len(false_alarms) <= 1, false_alarms
    alert = s["data"]["alert.ship"]
    assert alert["n_detections"] == len(dets) and len(alert["chips"]) == len(dets)
    assert all(len(c) == 64 * 64 for c in alert["chips"])
    assert s["manifests"]["alert.ship"]["parents"]["derived_from"]


def test_ship_detect_empty_sea_no_alert(m5_run: dict[str, Any]) -> None:
    s = m5_run["scenes"]["sar_empty_sea"]
    assert s["data"]["det.ships"]["n_detections"] == 0
    assert "alert.ship" not in s["data"]


# ----------------------------------------------------------------------------- prioritiser
def test_priority_order_matches_demo_pass(m5_run: dict[str, Any]) -> None:
    """§2 step 5: the alert first, then the clear MSI L1, then the SAR quick-look; the
    rejected cloudy scene last (pass plan: R0 first, then current priority, §6.10)."""
    picks = {"alert": _row(m5_run, "sar_maritime_12ships", "alert.ship"),
             "msi_clear_l1": _row(m5_run, "msi_coast_clear", "msi.l1.toa"),
             "sar_ql": _row(m5_run, "sar_maritime_12ships", "sar.l1.quicklook"),
             "msi_cloudy_l1": _row(m5_run, "msi_coast_cloudy", "msi.l1.toa")}
    order = sorted(picks, key=lambda k: (picks[k]["retention_class"] != "R0",
                                         -float(picks[k]["priority"])))
    print({k: round(float(v["priority"]), 2) for k, v in picks.items()})
    assert order == ["alert", "msi_clear_l1", "sar_ql", "msi_cloudy_l1"], order
    # Every live product of every acquisition got a current priority from the prioritiser.
    for scene in m5_run["scenes"].values():
        for r in scene["rows"]:
            assert float(r["priority"]) >= 0
    cloudy_l0 = _row(m5_run, "msi_coast_cloudy", "msi.l0.lines")
    clear_l0 = _row(m5_run, "msi_coast_clear", "msi.l0.lines")
    assert float(cloudy_l0["priority"]) < float(clear_l0["priority"])


# ----------------------------------------------------------------------------- live_stats
def test_live_stats_counts_every_frame_without_revocation(m5_run: dict[str, Any]) -> None:
    """Normal mode: live_stats sees every live frame of both streams and releases each in
    time (the slow-mode revocation case is tests/integration/test_m5_live_revocation.py)."""
    live = m5_run["pipeline_hk"]["live"]["live_stats"]
    sar = sum(1 for s in ("sar_maritime_12ships", "sar_empty_sea")
              for _ in _scene_block_kinds(s))
    msi = sum(1 for s in MSI for _ in _scene_block_kinds(s))
    assert live["sar0"]["frames"] == sar and live["msi0"]["frames"] == msi, live
    for s in ("sar0", "msi0"):
        assert live[s]["revoked"] == 0 and live[s]["gaps"] == 0, live[s]
    assert live["restarts"] == 0


def _scene_block_kinds(scene: str) -> list[int]:
    with open(ROOT / "scenes" / f"{scene}.oescene", "rb") as fh:
        read_header(fh)
        return [h.kind for h, _ in iter_blocks(fh, verify_crc=False)]
