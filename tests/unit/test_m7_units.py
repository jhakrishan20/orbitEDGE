"""M7 unit tests: restart back-off, mode manager, FC bridge, HK framing, console geometry
and console state (no processes, no sockets except where a class binds one by design)."""
from __future__ import annotations

import json
import math
import time
from pathlib import Path
from typing import Any

import cbor2
import pytest

from orbitedge.ground.console import geometry as geo
from orbitedge.ground.console.state import ConsoleState
from orbitedge.sim.fc.orbit import RE, OrbitModel
from orbitedge.supervisor.children import (
    BACKOFF,
    FAILED,
    RUNNING,
    STOPPED,
    ChildState,
    RestartPolicy,
)
from orbitedge.supervisor.fc_bridge import FcBridge
from orbitedge.supervisor.modes import (
    DOWNLINK,
    IDLE,
    IMAGING,
    PROCESSING,
    SAFE,
    ModeInputs,
    ModeManager,
)

ORBIT = {"altitude_m": 500000.0, "inclination_deg": 97.4, "raan_deg": 80.0,
         "arg_lat_deg": 0.0, "gmst_deg": 100.0}
EPOCH = 1_735_689_600_000_000_000


# ---------------------------------------------------------------- restart back-off
def test_backoff_grows_and_caps() -> None:
    p = RestartPolicy(initial_backoff_s=0.5, factor=2.0, max_backoff_s=4.0)
    assert [p.backoff(k) for k in range(1, 6)] == [0.5, 1.0, 2.0, 4.0, 4.0]


def test_policy_from_config_rejects_unknown_and_bad_values() -> None:
    with pytest.raises(ValueError, match="unknown"):
        RestartPolicy.from_config({"initial_backoff_s": 1, "nope": 2})
    with pytest.raises(ValueError):
        RestartPolicy.from_config({"initial_backoff_s": 5, "max_backoff_s": 1})
    assert RestartPolicy.from_config({"max_restarts": 3}).max_restarts == 3


def test_child_restarts_with_backoff_then_gives_up() -> None:
    p = RestartPolicy(initial_backoff_s=1.0, factor=2.0, max_backoff_s=60, stable_s=30,
                      max_restarts=3, window_s=100)
    k = ChildState("svc", critical=True)
    now = 0.0
    k.on_started(now)
    delays = []
    for _ in range(3):
        now += 1.0                       # crashes quickly
        assert k.on_exit(now, 1, p) == BACKOFF
        delays.append(k.next_start_at - now)
        assert not k.due(now)
        now = k.next_start_at
        assert k.due(now)
        k.on_started(now)
    assert delays == [1.0, 2.0, 4.0]
    now += 1.0
    assert k.on_exit(now, 1, p) == FAILED     # 4th restart inside the window
    assert k.restarts == 3
    k.reset()
    assert k.state == BACKOFF and k.due(now) and k.consecutive_failures == 0


def test_stable_run_resets_failure_count_and_window_slides() -> None:
    p = RestartPolicy(initial_backoff_s=1.0, factor=2.0, stable_s=10, max_restarts=2, window_s=50)
    k = ChildState("svc")
    k.on_started(0.0)
    k.on_exit(1.0, 1, p)
    k.on_started(2.0)
    k.on_exit(3.0, 1, p)
    assert k.consecutive_failures == 2
    k.on_started(5.0)
    assert k.on_exit(100.0, 1, p) == BACKOFF    # ran 95 s (stable) and the window slid
    assert k.consecutive_failures == 1 and k.next_start_at == 101.0


def test_no_restart_child_stops() -> None:
    k = ChildState("once", restart=False)
    k.on_started(0.0)
    assert k.on_exit(1.0, 0, RestartPolicy()) == STOPPED


def test_hung_detection_only_after_first_heartbeat() -> None:
    p = RestartPolicy(heartbeat_timeout_s=5.0)
    k = ChildState("svc")
    k.on_started(0.0)
    assert not k.is_hung(100.0, p)            # never heard: start-up, not hung
    k.on_heartbeat(10.0)
    assert not k.is_hung(14.0, p)
    assert k.is_hung(15.5, p)
    assert k.state == RUNNING
    assert not k.is_hung(15.5, RestartPolicy(heartbeat_timeout_s=0))


# ---------------------------------------------------------------- mode manager
def test_mode_precedence_and_safe_latch() -> None:
    m = ModeManager()
    base = dict(acq_windows=[(100, 200)], passes=[(150, 300)], pipeline_running=1)
    assert m.derive(ModeInputs(50, **base), None)[0] == PROCESSING
    assert m.derive(ModeInputs(160, **base), None)[0] == IMAGING      # imaging beats downlink
    assert m.derive(ModeInputs(250, **base), None)[0] == DOWNLINK
    assert m.derive(ModeInputs(300, [], [(150, 300)], 0), None)[0] == IDLE  # los exclusive
    assert m.derive(ModeInputs(None, [], [], 0), None)[0] == IDLE
    assert m.update(ModeInputs(160, **base)) and m.mode == IMAGING
    assert not m.update(ModeInputs(170, **base))
    m.enter_safe("oe-stored failed")
    m.enter_safe("second reason ignored")
    assert m.update(ModeInputs(160, **base)) and (m.mode, m.reason) == (SAFE, "oe-stored failed")
    m.clear_safe()
    m.update(ModeInputs(400, [], [], 0))
    assert m.mode == IDLE and m.changes == 3


# ---------------------------------------------------------------- FC bridge
def _orbit_msg(t: int, **kw: Any) -> dict[str, Any]:
    return {"t": "ORBIT", "mission_time_ns": t, "lat_deg": 1.0, "lon_deg": 2.0, **kw}


def test_bridge_records_window_and_decimates() -> None:
    b = FcBridge(margin_s=1.0, buffer_s=100.0, max_message_bytes=600)
    b.on_time({"time_base_version": 7})
    s = 1_000_000_000
    for i in range(30):
        b.on_sample("ORBIT", _orbit_msg(i * s))
        b.on_sample("ATTITUDE", {"t": "ATTITUDE", "mission_time_ns": i * s,
                                 "q_ecef_body": [1, 0, 0, 0]})
    b.on_acq_cmd({"acq_id": 9, "start_ns": 10 * s, "end_ns": 20 * s})
    assert b.due(20 * s) == []                     # end + margin not reached
    (w,) = b.due(21 * s)
    recs, step = b.select("ORBIT", w)
    assert all(9 * s <= r["mission_time_ns"] <= 21 * s for r in recs)
    assert "t" not in recs[0] and recs[0]["time_base_version"] == 7
    assert len(cbor2.dumps(recs)) <= 600 and step >= 2 and b.c["decimated"] == 1
    b.finish(w, "ORBIT")
    assert b.due(21 * s) == [w]
    b.finish(w, "ATTITUDE")
    assert b.due(21 * s) == [] and 9 not in b.windows


def test_bridge_buffer_is_bounded() -> None:
    b = FcBridge(buffer_s=5.0)
    for i in range(20):
        b.on_sample("ORBIT", _orbit_msg(i * 1_000_000_000))
    ts = [r["mission_time_ns"] for r in b.buf["ORBIT"]]
    assert ts[-1] - ts[0] <= 5_000_000_000 and len(ts) == 6


# ---------------------------------------------------------------- FC HK frame
def test_hk_frame_trims_largest_fields_and_marks_stale() -> None:
    import threading

    from orbitedge.sim.fc.__main__ import MissionClock, SimFc
    fc = object.__new__(SimFc)
    fc._hk_lock = threading.Lock()
    fc.hk_stale_s = 10.0
    fc.hk_link_max = 1500
    fc.hk_frame_seq = 0
    fc.hk_frames = {"sent": 0, "bytes": 0, "trimmed": 0, "send_errors": 0}
    fc.sc_mode = "DOWNLINK"
    fc.clock = MissionClock(EPOCH, 1.0)
    now = time.monotonic()
    fc.hk_latest = {
        "big": (now, {"mode": "IDLE", "heartbeat": 3, "fields": {"blob": "x" * 2000}}),
        "small": (now, {"mode": "IDLE", "heartbeat": 4, "fields": {"n": 1}}),
        "dead": (now - 60, {"mode": "IDLE", "heartbeat": 1, "fields": {"n": 2}}),
    }
    frame = cbor2.loads(fc.build_hk_frame())
    assert frame["t"] == "HK_FRAME" and frame["seq"] == 1 and frame["mode"] == "DOWNLINK"
    c = frame["components"]
    assert c["big"].get("trimmed") and "fields" not in c["big"]
    assert c["small"]["fields"] == {"n": 1}
    assert c["dead"]["stale"] and "fields" not in c["dead"]
    assert fc.hk_frames["trimmed"] == 1


# ---------------------------------------------------------------- geometry
def test_destination_and_bearing_round_trip() -> None:
    p = (12.0, 77.0)
    q = geo.destination(p, 45.0, 100_000.0)
    assert abs(geo.bearing(p, q) - 45.0) < 0.5
    d = RE * math.acos(math.sin(math.radians(p[0])) * math.sin(math.radians(q[0]))
                       + math.cos(math.radians(p[0])) * math.cos(math.radians(q[0]))
                       * math.cos(math.radians(q[1] - p[1])))
    assert abs(d - 100_000.0) < 50.0


def test_footprint_and_track() -> None:
    m = OrbitModel.from_config(ORBIT)
    fp = geo.footprint(m, EPOCH, EPOCH + 600 * 10**9, EPOCH + 610 * 10**9, 30_000.0)
    assert fp[0] == fp[-1] and len(fp) == 17
    tr = geo.track(m, EPOCH, EPOCH, EPOCH + 3600 * 10**9, step_s=60)
    assert len(tr) == 61 and all(-90 <= la <= 90 and -180 <= lo <= 180 for la, lo in tr)


def _inside(pt: tuple[float, float], ring: list[list[float]]) -> bool:
    """Ray casting in (lon, lat); fine for small polygons away from the antimeridian."""
    la, lo = pt
    ins = False
    for (a_la, a_lo), (b_la, b_lo) in zip(ring, ring[1:], strict=False):
        if (a_la > la) != (b_la > la) and lo < a_lo + (la - a_la) * (b_lo - a_lo) / (b_la - a_la):
            ins = not ins
    return ins


def test_sar_footprint_contains_its_detections() -> None:
    """M9: the SAR footprint is on the look side, so ground-geolocated ships fall inside it
    (a nadir-centred strip put them ~300 km away in the zoom view)."""
    m = OrbitModel.from_config(ORBIT)
    t0, t1 = EPOCH + 600 * 10**9, EPOCH + 604 * 10**9
    alt = m.state(600.0)["alt_m"]
    r_near, swath = 575_000.0, 30_000.0
    near = geo.ground_range(alt, r_near)
    fp = geo.footprint(m, EPOCH, t0, t1, swath, offset_m=near + swath / 2)
    [ship] = geo.geolocate_ships(m, EPOCH, t0, t1, [
        {"id": 0, "slant_range_m": r_near + 5_000.0, "along_track_m": 0.0}], "right")
    assert _inside((ship["lat"], ship["lon"]), fp)
    assert not _inside((ship["lat"], ship["lon"]),
                       geo.footprint(m, EPOCH, t0, t1, swath))   # nadir strip misses it
    [left] = geo.geolocate_ships(m, EPOCH, t0, t1, [
        {"id": 0, "slant_range_m": r_near + 5_000.0, "along_track_m": 0.0}], "left")
    assert _inside((left["lat"], left["lon"]),
                   geo.footprint(m, EPOCH, t0, t1, swath, offset_m=-(near + swath / 2)))


def test_geolocate_ships_offsets() -> None:
    m = OrbitModel.from_config(ORBIT)
    t0, t1 = EPOCH + 600 * 10**9, EPOCH + 604 * 10**9
    h = m.state(0)["alt_m"]
    c = geo.subsat(m, EPOCH, (t0 + t1) // 2)
    nadir, far = geo.geolocate_ships(m, EPOCH, t0, t1, [
        {"id": 0, "slant_range_m": h, "along_track_m": 0.0},
        {"id": 1, "slant_range_m": math.hypot(h, 50_000.0), "along_track_m": 0.0}])
    assert abs(nadir["lat"] - c[0]) < 1e-3 and abs(nadir["lon"] - c[1]) < 1e-3
    hd = geo.heading(m, EPOCH, (t0 + t1) // 2)
    assert abs(geo.bearing(c, (far["lat"], far["lon"])) - (hd + 90) % 360) < 2.0


# ---------------------------------------------------------------- console state
def _console(tmp: Path) -> ConsoleState:
    cfg = {"events_kept": 50, "link_hk_stale_s": 30.0, "swath_km": {"SAR": 30.0, "MSI": 40.0},
           "sar_look": "right", "sar_near_range_m": 575_000.0,
           "ground_station": {"name": "gs", "lat": 0, "lon": 0},
           "track_window_s": 600.0}
    return ConsoleState(tmp, OrbitModel.from_config(ORBIT), EPOCH, cfg)


def _write_item(cat: Path, pid: int, acq: int, ptype: str, level: str, rc: str,
                data: bytes, extra: dict[str, Any]) -> None:
    rel = f"{acq:016x}/{pid:016x}"
    d = cat / rel
    d.mkdir(parents=True)
    (d / "data.cbor").write_bytes(data)
    t0 = "2025-01-01T00:10:00+00:00"
    item = {"id": f"{pid:016x}", "properties": {
        "product_id": pid, "acq_id": acq, "product_type": ptype, "level": level,
        "retention_class": rc, "start_datetime": t0, "end_datetime": "2025-01-01T00:10:04+00:00",
        "pass_ids": [1], "received": "2025-01-01T01:00:00+00:00", "extra": extra},
        "assets": {"data": {"href": "data.cbor", "size": len(data)}}}
    (d / "item.json").write_text(json.dumps(item))
    with open(cat / "index.jsonl", "a") as f:
        f.write(json.dumps({"id": item["id"], "path": rel}) + "\n")


def test_console_catalogue_footprints_ships_alerts(tmp_path: Path) -> None:
    st = _console(tmp_path)
    acq = (1 << 48) | (1 << 24) | 3
    dets = {"detections": [{"id": 0, "slant_range_m": 600_000.0, "along_track_m": 100.0}]}
    _write_item(tmp_path, 10, acq, "det.ships", "DERIVED", "R0", cbor2.dumps(dets),
                {"n_detections": 1})
    _write_item(tmp_path, 11, acq, "alert.ship", "DERIVED", "R0", b"x", {"n_detections": 1})
    st.scan_catalogue()
    snap = st.snapshot()
    (a,) = snap["acquisitions"]
    assert a["sensor"] == "SAR" and a["footprint"][0] == a["footprint"][-1]
    assert len(snap["ships"][f"{acq:016x}"]) == 1 and len(snap["alerts"]) == 1
    assert any(e["kind"] == "alert" for e in st.events_since(0))
    st.scan_catalogue()                     # incremental: nothing re-added
    assert len(st.catalogue_view()) == 2 and len(st.alerts) == 1


def test_console_link_hk_and_gateway_events(tmp_path: Path) -> None:
    st = _console(tmp_path)
    st.on_link_datagram(cbor2.dumps({"t": "HK_FRAME", "seq": 5, "mission_time_ns": EPOCH + 10,
                                     "mode": "DOWNLINK", "components": {"oe-stored": {
                                         "fields": {"pressure": "green"}}}}))
    st.on_link_datagram(cbor2.dumps({"t": "GW_EVENT", "event": "nak", "product_id": 7,
                                     "chunks": 3}))
    st.on_link_datagram(b"\xff garbage")
    snap = st.snapshot()
    assert snap["hk_link"]["seq"] == 5 and not snap["hk_link"]["stale"]
    assert snap["mission_source"] == "link" and snap["mission_time_ns"] == EPOCH + 10
    kinds = [e["kind"] for e in st.events_since(0)]
    assert kinds == ["hk", "nak"]
    st.on_sim_status("link", {"up": False, "cut": False})
    st.on_sim_status("link", {"up": False, "cut": True})
    assert st.events_since(0)[-1]["text"] == "link CUT"


def test_supervisor_overlay_merge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from orbitedge.supervisor.__main__ import load_overlay, service_config
    ov = tmp_path / "ov.yaml"
    ov.write_text("common: {run_dir: /x/run}\nservices: {oe-stored: {store: {root: /x/store}}}\n")
    monkeypatch.setenv("OE_OVERLAY", str(ov))
    o = load_overlay()
    c = service_config("oe-stored", "dev", o)
    assert c["run_dir"] == "/x/run" and c["store"]["root"] == "/x/store"
    assert c["store"]["segment_max_bytes"] == 268435456          # untouched values kept
    assert service_config("oe-downlink", "dev", o)["run_dir"] == "/x/run"
    ov.write_text("bogus: 1\n")
    with pytest.raises(ValueError, match="unknown overlay"):
        load_overlay()


# ---------------------------------------------------------------- downlink raw hold
def _hold_dl(rows: list[dict[str, Any]], now_ns: int) -> Any:
    from orbitedge.downlink.__main__ import Downlink

    dl = object.__new__(Downlink)
    dl.hold_on = True
    dl.hold_triggers = {"sar.l0.echo", "msi.l0.lines"}
    dl.hold_levels = {"L0", "CAL", "ANC"}
    dl.hold_max_ns = int(1800e9)
    dl.hold_settle_ns = int(120e9)
    dl._query = lambda **_flt: rows  # type: ignore[method-assign]
    dl.acq_end = {}
    dl.pipe_active = set()
    dl.pipe_active_mono = 0.0
    dl.hold_hk_stale_s = 5.0

    class _Tm:
        def mission_now(self) -> int:
            return now_ns

    dl.tm = _Tm()
    return dl


def _row(pid: int, acq: int, type_: str, level: str, end_ns: int,
         derived: list[int] | None = None, state: str = "STORED") -> dict[str, Any]:
    return {"product_id": pid, "acq_id": acq, "type": type_, "level": level, "state": state,
            "end_ns": end_ns, "parents": {"requires": [], "derived_from": derived or []}}


def test_downlink_holds_raw_until_the_trigger_is_processed() -> None:
    t = EPOCH
    rows = [_row(1, 10, "sar.l0.echo", "L0", t), _row(2, 10, "sar.l0.cal", "CAL", t)]
    assert _hold_dl(rows, t + int(5e9))._held_acqs() == {10}          # run pending
    done = rows + [_row(3, 10, "sar.l1.quicklook", "L1", t, derived=[1, 2])]
    assert _hold_dl(done, t + int(5e9))._held_acqs() == set()          # processed
    failed = rows + [_row(4, 10, "log.pipeline.step_failed", "LOG", t, derived=[1])]
    assert _hold_dl(failed, t + int(5e9))._held_acqs() == set()        # a failure LOG counts
    assert _hold_dl(rows, t + int(1801e9))._held_acqs() == set()       # bounded by max_hold


def test_downlink_holds_untriggered_raw_only_while_it_settles() -> None:
    t = EPOCH
    cal_only = [_row(1, 20, "sar.l0.cal", "CAL", t)]                   # echo not sealed yet
    assert _hold_dl(cal_only, t + int(10e9))._held_acqs() == {20}
    assert _hold_dl(cal_only, t + int(121e9))._held_acqs() == set()
    gone = [_row(1, 30, "sar.l0.echo", "L0", t, state="DELETED")]
    assert _hold_dl(gone, t + int(1e9))._held_acqs() == set()


def test_downlink_holds_raw_while_the_acquisition_records() -> None:
    t = EPOCH
    # Segment 1 processed, but the window (ACQ_CMD) is still open: segment 2 needs the CAL.
    rows = [_row(1, 40, "sar.l0.echo", "L0", t), _row(2, 40, "sar.l0.cal", "CAL", t),
            _row(3, 40, "sar.l1.quicklook", "L1", t, derived=[1, 2])]
    dl = _hold_dl(rows, t + int(2e9))
    dl.acq_end[40] = t + int(5e9)
    assert dl._held_acqs() == {40}
    dl2 = _hold_dl(rows, t + int(5e9) + int(121e9))
    dl2.acq_end[40] = t + int(5e9)
    assert dl2._held_acqs() == set()


def test_downlink_holds_an_acquisition_the_pipeline_is_working_on() -> None:
    t = EPOCH
    # Trigger processed (ql exists) but the run's later steps still need the L1.
    rows = [_row(1, 50, "sar.l0.echo", "L0", t),
            _row(2, 50, "sar.l1.quicklook", "L1", t, derived=[1])]
    dl = _hold_dl(rows, t + int(300e9))
    dl.pipe_active, dl.pipe_active_mono = {50}, time.monotonic()
    assert dl._held_acqs() == {50}
    dl.pipe_active_mono = time.monotonic() - 10.0          # stale pipeline HK: no hold
    assert dl._held_acqs() == set()
