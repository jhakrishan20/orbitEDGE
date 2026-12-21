"""M5 unit tests: SDK formats (OEA1, L0 records, BAQ4), GPU shim, pipeline spec checks and
the plugin algorithms on small synthetic inputs (no store, no processes)."""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest

from orbitedge.contracts import ids
from orbitedge.contracts.frame import FrameHeader
from orbitedge.pipeline import spec
from orbitedge.sdk import arrays, gpu, l0
from orbitedge.sdk.baq import decode_block
from orbitedge.tools.scenegen.baq import encode_block

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "plugins"))

from cloud_screen import core as cs  # noqa: E402
from msi_l1 import core as l1  # noqa: E402
from prioritiser.main import compute  # noqa: E402
from ship_detect import core as sd  # noqa: E402


# --- formats ----------------------------------------------------------------------------
@pytest.mark.parametrize("dtype", ["uint8", "uint16", "float32", "complex64"])
def test_oea1_round_trip_is_aligned_and_zero_copy(dtype: str) -> None:
    a = (np.arange(3 * 5 * 7) % 251).astype(dtype).reshape(3, 5, 7)
    buf = arrays.encode(a, {"k": [1, 2], "s": "x"})
    b, meta = arrays.decode(buf)
    assert meta == {"k": [1, 2], "s": "x"} and b.dtype == a.dtype and np.array_equal(a, b)
    assert (len(buf) - a.nbytes) % arrays.ALIGN == 0
    with pytest.raises(ValueError):
        arrays.decode(b"NOPE" + buf[4:])
    with pytest.raises(ValueError):
        arrays.decode(buf[:-1])


def test_l0_records_walk_and_quality_flags() -> None:
    blob = bytearray()
    for seq, n, flags in ((0, 100, 0), (2, 5000, ids.OE_QF_GAP_BEFORE), (3, 4008, 0)):
        fh = FrameHeader(stream_id=1, seq_first=seq, seq_last=seq, payload_bytes=n,
                         quality_flags=flags, dims=(n, 1, 1))
        rec = fh.pack() + bytes([seq]) * n
        blob += rec + b"\0" * (l0.record_size(n) - len(rec))
    frames = list(l0.iter_frames(bytes(blob)))
    assert [f.header.seq_first for f in frames] == [0, 2, 3]
    assert [len(f.payload) for f in frames] == [100, 5000, 4008]
    assert bytes(frames[1].payload[:3]) == b"\2\2\2" and frames[1].gap_before
    assert l0.summarize_quality(frames) == ["input_gaps"]
    third = l0.record_size(100) + l0.record_size(5000)        # offset of the last record
    with pytest.raises(ValueError):                           # its payload cut short
        list(l0.iter_frames(bytes(blob[:third + 88 + 10])))


def test_baq_decoder_inverts_encoder() -> None:
    rng = np.random.default_rng(7)
    x = (rng.standard_normal((4, 256)) + 1j * rng.standard_normal((4, 256))).astype(np.complex64)
    y = decode_block(encode_block(x), 4, 256)
    assert y.dtype == np.complex64 and y.shape == x.shape
    # 4-bit quantisation of a Gaussian: error well under the signal power.
    assert float(np.mean(np.abs(y - x) ** 2) / np.mean(np.abs(x) ** 2)) < 0.05
    out = np.empty((4, 256), np.complex64)
    assert decode_block(encode_block(x), 4, 256, out=out) is out


def test_gpu_shim_modes(monkeypatch: pytest.MonkeyPatch) -> None:
    assert gpu.select("off").name == "numpy"
    monkeypatch.setitem(sys.modules, "cupy", None)            # cupy cannot be imported
    b = gpu.select("auto")
    assert b.name == "numpy" and "cupy import failed" in b.reason
    with pytest.raises(gpu.GpuUnavailable):
        gpu.select("on")
    with pytest.raises(ValueError):
        gpu.select("maybe")


# --- pipeline spec ----------------------------------------------------------------------
def test_shipped_plugins_and_pipelines_load() -> None:
    plugins = spec.load_plugins([ROOT / "plugins"])
    assert set(plugins) == {"msi_l1", "cloud_screen", "sar_quicklook", "ship_detect",
                            "prioritiser", "live_stats"}
    assert plugins["live_stats"].kind == "live" and plugins["sar_quicklook"].gpu
    pls = {p.name: p for p in spec.load_pipelines(ROOT / "config" / "pipelines", plugins)}
    assert [s.plugin for s in pls["sar_chain"].steps] == ["sar_quicklook", "ship_detect",
                                                          "prioritiser"]
    assert pls["msi_chain"].trigger_type == "msi.l0.lines"
    h1 = plugins["msi_l1"].config_hash(1)
    assert h1 != plugins["msi_l1"].config_hash(2) and len(h1) == 64


@pytest.mark.parametrize("doc,msg", [
    ({"name": "x", "trigger": {"event": "committed", "type": "t"}, "steps": [],
      "extra": 1}, "unknown keys"),
    ({"name": "x", "trigger": {"event": "state_changed", "type": "t"}, "steps": []},
     "only the 'committed'"),
    ({"name": "x", "trigger": {"event": "committed", "type": "t"}, "steps": [
        {"id": "a", "plugin": "msi_l1", "inputs": ["b"], "timeout_s": 1}]}, "not trigger"),
    ({"name": "x", "trigger": {"event": "committed", "type": "t"}, "steps": [
        {"id": "a", "plugin": "nope", "inputs": ["trigger"], "timeout_s": 1}]},
     "unknown plugin"),
    ({"name": "x", "trigger": {"event": "committed", "type": "t"}, "steps": [
        {"id": "a", "plugin": "live_stats", "inputs": ["trigger"], "timeout_s": 1}]},
     "live plugin"),
])
def test_pipeline_spec_rejects_bad_dags(tmp_path: Path, doc: dict, msg: str) -> None:
    import json
    p = tmp_path / "bad.yaml"
    p.write_text(json.dumps(doc))
    with pytest.raises(spec.SpecError, match=msg):
        spec.load_pipeline(p, spec.load_plugins([ROOT / "plugins"]))


# --- algorithms -------------------------------------------------------------------------
def test_ca_cfar_finds_targets_in_exponential_clutter() -> None:
    rng = np.random.default_rng(3)
    power = rng.exponential(1.0, (400, 400))
    for a, r in ((100, 100), (200, 300), (350, 50)):
        power[a, r] = 1e4
    dets, info = sd.detect(power, guard=4, train=16, pfa=1e-6)
    assert sorted((d.peak_az, d.peak_rg) for d in dets) == [(100, 100), (200, 300), (350, 50)]
    assert info["alpha"] == pytest.approx(13.8, abs=0.2)


def test_components_and_chips() -> None:
    m = np.zeros((10, 10), bool)
    m[1, 1] = m[2, 2] = m[7, 7] = m[7, 9] = True        # (1,1)-(2,2) touch diagonally
    sizes = sorted(len(c) for c in sd.components(m))
    assert sizes == [1, 1, 2]
    img = np.arange(100, dtype=np.uint8).reshape(10, 10)
    c = sd.chip(img, 0, 0, 4)
    assert c.shape == (4, 4) and c[2, 2] == img[0, 0] and c[0, 0] == 0


def test_msi_register_and_gain_estimate() -> None:
    rng = np.random.default_rng(5)
    bands, n, px = 3, 300, 256
    scene = np.repeat(np.linspace(500, 1500, n, dtype=np.float32)[:, None], px, 1)
    prnu = (1 + 0.02 * rng.standard_normal(px)).astype(np.float32)
    delays = [0, 5, 10]
    cube = np.stack([np.roll(scene, d, axis=0) * prnu for d in delays])   # band k late by d
    reg = l1.register(cube, delays)
    assert reg.shape == (bands, n - 10, px)
    assert np.allclose(reg[1], reg[0]) and np.allclose(reg[2], reg[0])
    g = l1.estimate_gain(cube, half=8)
    resid = g / (prnu / prnu.mean())
    # Stripe frequencies are recovered; the slowly varying gain is left alone by design.
    trend = np.convolve(np.pad(resid, 15, mode="reflect"), np.ones(31) / 31, "valid")
    assert float(np.std(resid / trend - 1)) < 0.1 * float(np.std(prnu))


def test_cloud_tests_on_reference_spectra() -> None:
    th = {"blue_min": 0.166, "coastal_min": 0.130, "nir_min": 0.049, "nir_red_max": 1.2}
    land = np.array([1200, 500, 600, 900, 700, 1800, 2600]) / 4095.0
    water = np.array([300, 350, 320, 280, 180, 120, 80]) / 4095.0
    cloud = np.full(7, 3600 / 4095.0)

    def px(op: float, base: np.ndarray) -> np.ndarray:
        return (base * (1 - op) + cloud * op).reshape(7, 1, 1).astype(np.float32)

    for base in (land, water):
        assert not cs.cloud_mask(px(0.0, base), th)[0, 0]
        assert cs.cloud_mask(px(0.05, base), th)[0, 0]          # thin cloud / haze
        assert cs.cloud_mask(px(1.0, base), th)[0, 0]


def test_priority_formula_bounds_and_rejection() -> None:
    pol = {"class_base": {"R0": 1000, "R1": 100}, "weights": {"plugin_score": 50,
                                                             "age_per_hour": 1.0},
           "bounds": {"min": 0, "max": 2000}}
    assert compute(pol, "R1", 0.9, 0.0, False, 0.1) == pytest.approx(145.0)
    assert compute(pol, "R1", 0.9, 2.0, True, 0.1) == pytest.approx(14.7)
    assert compute(pol, "R0", 1.0, 1e6, False, 0.1) == 2000.0      # clamped
    assert compute(pol, "R9", 0.0, 0.0, False, 0.1) == 0.0
