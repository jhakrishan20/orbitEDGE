"""oe-sim-fc as a process: TIME/ORBIT/ATTITUDE emission, ACQ_CMD, 20x <-> 1x clock.

Runs the real FC (Python) with its consumers' endpoints pointed at listeners in this
test. Portable (no shm), so it runs on the dev host too. Needs the SAR scene file for
its header (duration) — never the truth file.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time

import cbor2
import pytest
from chain import SCENES, free_port

from orbitedge.common.config import build_service_config, deep_merge
from orbitedge.common.fc import FcListener
from orbitedge.common.hk import HkSink
from orbitedge.tools.scenegen.oescene import read_header_file, scene_duration_ns

SAR = "sar_maritime_12ships"
pytestmark = pytest.mark.skipif(not (SCENES / f"{SAR}.oescene").exists(),
                                reason="run `make scenes` first")


def _collect(listener: FcListener, seconds: float) -> list[tuple[float, dict]]:
    out = []
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        m = listener.recv(timeout=0.05)
        if m is not None:
            out.append((time.monotonic(), m))
    return out


def test_fc_time_ancillary_and_acquisition_clock(tmp_path):
    sup = FcListener("127.0.0.1:0")       # stands in for the FC bridge (oe-supervisor)
    fpga = FcListener("127.0.0.1:0")      # stands in for an ACQ_CMD consumer
    ctrl_port = free_port()
    hk = HkSink("127.0.0.1:0")
    dummy = f"127.0.0.1:{free_port()}"
    cfg = deep_merge(build_service_config("oe-sim-fc", "dev"), {
        "rate_scale": 1.0, "scenes_dir": str(SCENES),
        "fc": {"ctrl_addr": f"127.0.0.1:{ctrl_port}", "rx_addr": f"127.0.0.1:{free_port()}",
               "dl_rx_addr": f"127.0.0.1:{free_port()}",
               "link_rx_addr": f"127.0.0.1:{free_port()}",
               "endpoints": {
            "oe-supervisor": f"127.0.0.1:{sup.port}", "oe-sim-fpga": f"127.0.0.1:{fpga.port}",
            "oe-adapter-sar": dummy, "oe-adapter-msi": dummy, "oe-stored": dummy,
            "oe-pipeline": dummy, "oe-downlink": dummy}},
    })
    env = dict(os.environ, OE_COMPONENT="oe-sim-fc", OE_CONFIG_JSON=json.dumps(cfg),
               OE_HK_ADDR=f"127.0.0.1:{hk.port}", PYTHONUNBUFFERED="1",
               OE_HK_SINK_ADDR=f"127.0.0.1:{free_port()}")
    proc = subprocess.Popen([sys.executable, "-m", "orbitedge.sim.fc"], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    try:
        msgs = _collect(sup, 2.6)
        kinds = [m["t"] for _, m in msgs]
        assert kinds.count("TIME") >= 2 and kinds.count("ORBIT") >= 2
        assert kinds.count("ATTITUDE") >= 18, kinds.count("ATTITUDE")  # 10 Hz

        times = [(t, m) for t, m in msgs if m["t"] == "TIME"]
        (t0, a), (t1, b) = times[-2], times[-1]
        rate = (b["mission_time_ns"] - a["mission_time_ns"]) / ((t1 - t0) * 1e9)
        assert 15 < rate < 25, f"outside acquisitions the clock runs at ~20x, got {rate:.1f}"
        assert {"time_base_version", "fpga_offset_ns", "fpga_drift_ppm"} <= set(b)
        assert b["rate"] == 20.0  # CR-3

        orbit = next(m for _, m in reversed(msgs) if m["t"] == "ORBIT")
        assert abs(orbit["alt_m"] - 500_000) < 1 and -90 <= orbit["lat_deg"] <= 90
        att = next(m for _, m in reversed(msgs) if m["t"] == "ATTITUDE")
        assert abs(sum(c * c for c in att["q_ecef_body"]) - 1) < 1e-9

        # --- acquisition: TIME immediately before ACQ_CMD, then 1x until end + hold.
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(5)
        s.sendto(cbor2.dumps({"t": "SIM_ACQUIRE", "scene": SAR}), ("127.0.0.1", ctrl_port))
        reply = cbor2.loads(s.recvfrom(65535)[0])
        s.close()
        assert reply["t"] == "SIM_ACQUIRE_OK" and reply["mode"] == "SAR"
        acq = reply["acq_id"]  # sat_id(16) | orbit(24) | seq_in_orbit(24), BRIEF §6.5
        assert acq >> 48 == 1 and (acq >> 24) & 0xFFFFFF >= 1 and acq & 0xFFFFFF == 1
        dur = scene_duration_ns(read_header_file(str(SCENES / f"{SAR}.oescene")))
        assert reply["end_ns"] - reply["start_ns"] == dur + 1  # rate_scale 1.0
        # M9: SIM_STATUS lists the recent commanded acquisitions (console "data still onboard").
        (rec,) = _ctrl(ctrl_port, {"t": "SIM_STATUS"})["acquisitions"]
        assert rec == {"acq_id": acq, "mode": "SAR", "scene": SAR,
                       "start_ns": reply["start_ns"], "end_ns": reply["end_ns"]}

        got = _collect(fpga, 3.0)
        seq = [m["t"] for _, m in got]
        i = seq.index("ACQ_CMD")
        assert i > 0 and seq[i - 1] == "TIME", seq[: i + 1]
        cmd, pre = got[i][1], got[i - 1][1]
        assert cmd["acq_id"] == reply["acq_id"] and cmd["scene"] == SAR
        lead = cmd["start_ns"] - pre["mission_time_ns"]
        assert 450e6 <= lead <= 550e6, f"lead {lead / 1e6:.1f} ms (config 500)"
        in_window = [got[i - 1]] + [(t, m) for t, m in got[i + 1:] if m["t"] == "TIME"
                                    and m["mission_time_ns"] < cmd["end_ns"]]
        assert len(in_window) >= 2
        (t0, a), (t1, b) = in_window[0], in_window[-1]
        rate = (b["mission_time_ns"] - a["mission_time_ns"]) / ((t1 - t0) * 1e9)
        assert 0.9 < rate < 1.1, f"during the acquisition the clock runs at 1x, got {rate:.2f}"
        assert pre["rate"] == 1.0  # the TIME before ACQ_CMD already states 1x

        # After end + hold (2 s) the clock returns to time_accel.
        later = _collect(fpga, 3.5)
        times = [(t, m) for t, m in later if m["t"] == "TIME"]
        assert any(m["mission_time_ns"] > cmd["end_ns"] + 2_000_000_000 for _, m in times)
        (t0, a), (t1, b) = times[-2], times[-1]
        rate = (b["mission_time_ns"] - a["mission_time_ns"]) / ((t1 - t0) * 1e9)
        assert rate > 10, f"clock did not return to 20x after the hold: {rate:.1f}"
    finally:
        proc.terminate()
        rc = proc.wait(timeout=10)
        sup.close()
        fpga.close()
        hk.close()
    if os.name == "posix":
        assert rc == 0


def _ctrl(port: int, msg: dict) -> dict:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(5)
    try:
        s.sendto(cbor2.dumps(msg), ("127.0.0.1", port))
        return dict(cbor2.loads(s.recvfrom(65535)[0]))
    finally:
        s.close()


def test_fc_refuses_acquisitions_on_store_pressure_signals(tmp_path):
    """§6.11: REQ_NO_L0_ACQ / REFUSE_ACQ from the store block new acquisitions until cleared."""
    ctrl_port, rx_port = free_port(), free_port()
    hk = HkSink("127.0.0.1:0")
    dummy = f"127.0.0.1:{free_port()}"
    cfg = deep_merge(build_service_config("oe-sim-fc", "dev"), {
        "scenes_dir": str(SCENES),
        "fc": {"ctrl_addr": f"127.0.0.1:{ctrl_port}", "rx_addr": f"127.0.0.1:{rx_port}",
               "dl_rx_addr": f"127.0.0.1:{free_port()}",
               "link_rx_addr": f"127.0.0.1:{free_port()}",
               "endpoints": {k: dummy for k in (
                   "oe-supervisor", "oe-sim-fpga", "oe-adapter-sar", "oe-adapter-msi",
                   "oe-stored", "oe-pipeline", "oe-downlink")}},
    })
    env = dict(os.environ, OE_COMPONENT="oe-sim-fc", OE_CONFIG_JSON=json.dumps(cfg),
               OE_HK_ADDR=f"127.0.0.1:{hk.port}", PYTHONUNBUFFERED="1",
               OE_HK_SINK_ADDR=f"127.0.0.1:{free_port()}")
    proc = subprocess.Popen([sys.executable, "-m", "orbitedge.sim.fc"], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    def signal(t: str, active: bool) -> None:
        tx.sendto(cbor2.dumps({"t": t, "active": active, "pressure": "test"}),
                  ("127.0.0.1", rx_port))

    def acquire_until(want: str, reason: str | None = None, timeout: float = 5.0) -> dict:
        end = time.monotonic() + timeout
        while True:  # a datagram may race the request; retry until the state shows
            r = _ctrl(ctrl_port, {"t": "SIM_ACQUIRE", "scene": SAR})
            if (r["t"] == want and (reason is None or r.get("reason") == reason)) \
                    or time.monotonic() > end:
                return r
            time.sleep(0.05)

    try:
        _ctrl_ready_end = time.monotonic() + 10
        while time.monotonic() < _ctrl_ready_end:
            try:
                _ctrl(ctrl_port, {"t": "SIM_STATUS"})
                break
            except OSError:
                time.sleep(0.1)
        signal("REQ_NO_L0_ACQ", True)
        r = acquire_until("SIM_ACQUIRE_REFUSED", "REQ_NO_L0_ACQ")
        assert r == {"t": "SIM_ACQUIRE_REFUSED", "reason": "REQ_NO_L0_ACQ"}, r
        signal("REFUSE_ACQ", True)
        signal("REQ_NO_L0_ACQ", False)
        # The previous refusal can still answer first (ctrl and rx are separate sockets).
        r = acquire_until("SIM_ACQUIRE_REFUSED", "REFUSE_ACQ")
        assert r == {"t": "SIM_ACQUIRE_REFUSED", "reason": "REFUSE_ACQ"}, r
        signal("REFUSE_ACQ", False)
        assert acquire_until("SIM_ACQUIRE_OK")["t"] == "SIM_ACQUIRE_OK"
    finally:
        tx.close()
        proc.terminate()
        proc.wait(timeout=10)
        hk.close()
