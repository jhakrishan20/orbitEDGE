"""Scene-level checks over the generated scenes (run `make scenes` first).

Validates each `.oescene` against its own header and the §7 parameters, the truth
files, and the dev SAR quick-look sanity (targets focus within 2 px). Skipped with a
clear reason when scenes haven't been generated; CI's scenes job generates them first.
Tests may read ground truth; onboard code never does.
"""
import json

import numpy as np
import pytest

from orbitedge.common.config import repo_root
from orbitedge.contracts import ids
from orbitedge.tools.scenegen import msi, sar
from orbitedge.tools.scenegen.__main__ import SCENES
from orbitedge.tools.scenegen.oescene import iter_blocks, read_header

SCENE_DIR = repo_root() / "scenes"
_missing = [n for n in SCENES if not (SCENE_DIR / f"{n}.oescene").exists()]
pytestmark = pytest.mark.skipif(
    bool(_missing), reason=f"scenes not generated ({', '.join(_missing)}); run `make scenes`"
)


def _load(name: str):
    with open(SCENE_DIR / f"{name}.oescene", "rb") as fh:
        header = read_header(fh)
        blocks = [h for h, _ in iter_blocks(fh)]  # verifies every CRC32C
    truth = json.loads((SCENE_DIR / f"{name}.truth.json").read_text(encoding="utf-8"))
    return header, blocks, truth


@pytest.mark.parametrize("name", list(SCENES))
def test_scene_structure(name):
    header, blocks, _ = _load(name)
    assert header["n_blocks"] == len(blocks)
    assert [b.seq for b in blocks] == list(range(len(blocks)))     # no gaps
    assert all(b.drops_since_last == 0 for b in blocks)
    assert blocks[-1].flags & ids.OE_BF_END_OF_ACQUISITION
    assert not any(b.flags & ids.OE_BF_END_OF_ACQUISITION for b in blocks[:-1])


@pytest.mark.parametrize("name", ["sar_maritime_12ships", "sar_empty_sea"])
def test_sar_scene_matches_brief(name):
    header, blocks, truth = _load(name)
    assert header["sample_fmt"] == ids.OE_SF_BAQ4
    echoes = [b for b in blocks if b.kind == ids.OE_BK_SAR_ECHO]
    cals = [b for b in blocks if b.kind == ids.OE_BK_SAR_CAL]
    noises = [b for b in blocks if b.kind == ids.OE_BK_SAR_NOISE]
    assert sum(b.lines for b in echoes) == sar.N_PULSES == 8192
    assert all(b.lines == 256 and b.samples_or_px == 4096 for b in echoes)
    assert len(cals) == len(noises) == sar.N_PULSES // 2048   # one each per 2048 lines
    expected = 12 if name == "sar_maritime_12ships" else 0
    assert truth["n_targets"] == expected == len(truth["targets"])


@pytest.mark.parametrize("name,frac", [("msi_coast_cloudy", 0.85), ("msi_coast_clear", 0.10)])
def test_msi_scene_matches_brief(name, frac):
    header, blocks, truth = _load(name)
    assert header["sample_fmt"] == ids.OE_SF_U12_IN_U16
    assert sum(b.lines for b in blocks) == msi.N_LINES == 4096
    assert all(b.lines == 128 and b.bands == 7 and b.samples_or_px == 2048 for b in blocks)
    assert all(b.payload_len == 128 * 7 * 2048 * 2 for b in blocks)
    assert abs(truth["cloud_fraction"] - frac) < 0.01


def test_sar_quicklook_targets_focus_within_2px():
    from orbitedge.tools import ql_preview as q

    cube, rep = q.load_echoes(SCENE_DIR / "sar_maritime_12ships.oescene")
    mag = q.focus(cube, rep)
    truth = json.loads((SCENE_DIR / "sar_maritime_12ships.truth.json").read_text())
    ok, results = q.check_targets(mag, truth)
    assert ok, results
    assert len(results) == 12


def test_sar_quicklook_empty_sea_has_no_point_targets():
    from orbitedge.tools import ql_preview as q

    cube, rep = q.load_echoes(SCENE_DIR / "sar_empty_sea.oescene")
    mag = q.focus(cube, rep)
    # Weakest ship in the maritime scene is ~25 dB (x18) over median; sea speckle stays ~x4.
    assert float(mag.max() / np.median(mag)) < 10.0
