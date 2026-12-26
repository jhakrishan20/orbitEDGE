"""M9: console story strip, commanded acquisitions, and the demo script stays in step with the
scenario's story."""
from __future__ import annotations

import re
from pathlib import Path

import cbor2
import pytest
import yaml
from tests.unit.test_m7_units import EPOCH, _console, _inside, _write_item

ROOT = Path(__file__).resolve().parents[2]


def test_story_merge_validate_and_events(tmp_path: Path) -> None:
    st = _console(tmp_path)
    assert st.get_story() == {"active": False, "next_seq": 0}
    st.set_story({"active": True, "step": 1, "total": 9, "title": "Boot", "say": "s",
                  "look": "services", "manual": True, "status": "running"})
    st.set_story({"status": "press Next on the console"})          # partial update merges
    s = st.get_story()
    assert s["step"] == 1 and s["title"] == "Boot" and s["status"].startswith("press")
    assert s["ts_wall_ns"] > 0
    story_ev = [e for e in st.events_since(0) if e["kind"] == "story"]
    assert [e["text"] for e in story_ev] == ["step 1: Boot"]       # status change: no event
    st.set_story({"step": 2, "title": "Clouds"})
    assert [e["text"] for e in st.events_since(0) if e["kind"] == "story"][-1] == "step 2: Clouds"
    with pytest.raises(ValueError, match="unknown story keys"):
        st.set_story({"step": 3, "bogus": 1})
    assert st.get_story()["step"] == 2                             # rejected update: no change
    assert st.story_next()["next_seq"] == 1 and st.story_next()["next_seq"] == 2
    assert st.snapshot()["story"]["next_seq"] == 2


def test_commanded_acquisition_then_products_arrive(tmp_path: Path) -> None:
    st = _console(tmp_path)
    acq = (1 << 48) | (1 << 24) | 3
    t0, t1 = EPOCH + 600 * 10**9, EPOCH + 604 * 10**9
    st.on_sim_status("fc", {"mission_time_ns": t1, "mode": "IDLE", "acquisitions": [
        {"acq_id": acq, "mode": "SAR", "scene": "x", "start_ns": t0, "end_ns": t1},
        {"acq_id": "junk"}]})                                      # malformed entry ignored
    (a,) = st.snapshot()["acquisitions"]
    assert a["commanded"] and not a["on_ground"] and a["sensor"] == "SAR"
    assert a["footprint"][0] == a["footprint"][-1]
    # The ships, once their product is on the ground, fall inside the commanded footprint.
    dets = {"detections": [{"id": 0, "slant_range_m": 575_000.0 + 5_000.0,
                            "along_track_m": 0.0}]}
    _write_item(tmp_path, 10, acq, "det.ships", "DERIVED", "R0", cbor2.dumps(dets),
                {"n_detections": 1})
    st.scan_catalogue()
    snap = st.snapshot()
    (a,) = snap["acquisitions"]                                    # merged, not duplicated
    assert a["on_ground"] and a["commanded"] and len(a["items"]) == 1
    (ship,) = snap["ships"][f"{acq:016x}"]
    assert _inside((ship["lat"], ship["lon"]), a["footprint"])
    # Re-reported by the FC later: still one entry, still on the ground.
    st.on_sim_status("fc", {"mission_time_ns": t1, "acquisitions": [
        {"acq_id": acq, "mode": "SAR", "scene": "x", "start_ns": t0, "end_ns": t1}]})
    (a,) = st.snapshot()["acquisitions"]
    assert a["on_ground"]


def test_demo_script_covers_every_story_step() -> None:
    text = (ROOT / "config/scenario/demo.yaml").read_text(encoding="utf-8")
    sc = yaml.safe_load(text)["scenario"]
    story = sc["story"]
    assert sorted(int(k) for k in story) == list(range(1, 10))
    looks = set(re.findall(r'data-look="([a-z]+)"', (
        ROOT / "py/orbitedge/ground/console/static/index.html").read_text(encoding="utf-8")))
    script = (ROOT / "docs/demo-script.md").read_text(encoding="utf-8")
    for n, st in story.items():
        assert st["look"] in looks, f"step {n}: no console panel data-look={st['look']!r}"
        assert st["title"] in script, f"step {n} title {st['title']!r} not in demo-script.md"
    assert float(sc["presenter"]["dwell_s"]) > 0
