"""M7: oe-supervisor over real processes — restart back-off, hung detection through the FC's
HK forwarding, the mode manager (DOWNLINK from the contact plan, MODE to the FC), the SAFE
latch when a critical service gives up (the FC then refuses acquisitions), leaving SAFE,
and the fault port's kill. The real oe-sim-fc runs; the other children are small Python
programs with known behaviour (crash, hang, steady heartbeat).
"""
from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import cbor2
import pytest
import yaml
from chain import free_port

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="needs Linux")

HK_STEADY = ("import os,time\nfrom orbitedge.common.hk import HkEmitter\n"
             "h=HkEmitter(os.environ['OE_COMPONENT'],os.environ['OE_HK_ADDR'])\n"
             "i=0\nwhile True:\n    h.send('IDLE',i); i+=1; time.sleep(0.2)\n")
HK_HANG = ("import os,time\nfrom orbitedge.common.hk import HkEmitter\n"
           "h=HkEmitter(os.environ['OE_COMPONENT'],os.environ['OE_HK_ADDR'])\n"
           "for i in range(3):\n    h.send('IDLE',i); time.sleep(0.2)\n"
           "time.sleep(600)\n")
CRASH = "import time; time.sleep(0.3); raise SystemExit(3)"


class Rig:
    def __init__(self, tmp: Path, children: list[dict[str, Any]]) -> None:
        self.tmp = tmp
        p = {n: free_port() for n in ("hk", "fc_ctrl", "fc_rx", "fc_dl", "fc_link", "sup",
                                      "sup_ctrl", "link_on", "fpga", "sar", "msi", "stored",
                                      "pipe", "dl", "link")}
        ep = lambda k: f"127.0.0.1:{p[k]}"  # noqa: E731
        self.sup_ctrl = ("127.0.0.1", p["sup_ctrl"])
        self.fc_ctrl = ("127.0.0.1", p["fc_ctrl"])
        common = {
            "run_dir": str(tmp / "run"),
            "fc": {"ctrl_addr": ep("fc_ctrl"), "rx_addr": ep("fc_rx"), "dl_rx_addr": ep("fc_dl"),
                   "link_rx_addr": ep("fc_link"), "endpoints": {
                       "oe-sim-fpga": ep("fpga"), "oe-adapter-sar": ep("sar"),
                       "oe-adapter-msi": ep("msi"), "oe-stored": ep("stored"),
                       "oe-supervisor": ep("sup"), "oe-pipeline": ep("pipe"),
                       "oe-downlink": ep("dl"), "oe-sim-link": ep("link")}},
            "link": {"onboard_rx": ep("link_on")},
            "ground_net": {"supervisor_ctrl": ep("sup_ctrl")},
            "fc_sim": {"hk_debug_addr": ""},
        }
        sup = {"hk_addr": ep("hk"), "startup_stagger_ms": 200,
               "restart": {"initial_backoff_s": 0.2, "factor": 2.0, "max_backoff_s": 1.0,
                           "stable_s": 30.0, "max_restarts": 3, "window_s": 60.0,
                           "heartbeat_timeout_s": 1.0},
               "services": [{"name": "oe-sim-fc", "cmd": ["python", "-m", "orbitedge.sim.fc"],
                             "critical": True}, *children]}
        ov = tmp / "overlay.yaml"
        ov.write_text(yaml.safe_dump({"common": common, "services": {"supervisor": sup}}))
        env = dict(os.environ, OE_OVERLAY=str(ov), OE_HK_ADDR=ep("hk"), PYTHONUNBUFFERED="1",
                   OE_HK_PERIOD_MS="200")
        self.log = tmp / "supervisor.log"
        self.proc = subprocess.Popen([sys.executable, "-m", "orbitedge.supervisor"], env=env,
                                     stdout=open(self.log, "wb"),  # noqa: SIM115
                                     stderr=subprocess.STDOUT, start_new_session=True)

    def req(self, addr: tuple[str, int], msg: dict[str, Any]) -> dict[str, Any]:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(2.0)
        try:
            s.sendto(cbor2.dumps(msg), addr)
            r: dict[str, Any] = cbor2.loads(s.recvfrom(65535)[0])
            return r
        finally:
            s.close()

    def status(self) -> dict[str, Any]:
        return self.req(self.sup_ctrl, {"t": "SUP_STATUS"})

    def fc(self, msg: dict[str, Any]) -> dict[str, Any]:
        return self.req(self.fc_ctrl, msg)

    def wait(self, pred: Any, timeout: float, what: str) -> Any:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            assert self.proc.poll() is None, f"supervisor died:\n{self.text()[-3000:]}"
            try:
                v = pred()
            except (OSError, KeyError):
                v = None
            if v:
                return v
            time.sleep(0.1)
        raise AssertionError(f"timed out waiting for {what}\n{self.text()[-4000:]}")

    def text(self) -> str:
        return self.log.read_text(errors="replace") if self.log.exists() else ""

    def events(self, event: str) -> list[dict[str, Any]]:
        out = []
        for line in self.text().splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("event") == event:
                out.append(r)
        return out

    def stop(self) -> int | None:
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
        try:
            return self.proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            os.killpg(self.proc.pid, signal.SIGKILL)
            self.proc.wait()
            return None


def test_hung_child_killed_restarts_mode_from_contact_plan_and_fault_kill(tmp_path: Path) -> None:
    rig = Rig(tmp_path, [
        {"name": "steady", "cmd": ["python", "-c", HK_STEADY]},
        {"name": "hanger", "cmd": ["python", "-c", HK_HANG]},
    ])
    try:
        st = rig.wait(lambda: (lambda s: s if s["children"]["hanger"]["hung_kills"] >= 1
                               and s["children"]["hanger"]["restarts"] >= 1 else None)(
            rig.status()), 30, "hanger killed as hung and restarted")
        assert st["children"]["steady"]["restarts"] == 0
        assert st["children"]["steady"]["state"] == "running"
        hung = rig.events("child_hung")
        assert hung and hung[0]["name"] == "hanger" and hung[0]["code"] == "OE-SUP-HUNG"

        # Mode manager: a pass from the FC's contact plan -> DOWNLINK, published to the FC.
        rig.wait(lambda: rig.status()["mode"] == "IDLE", 10, "IDLE before the pass")
        p = rig.fc({"t": "SIM_ADD_PASS", "in_s": 2.0, "duration_s": 60.0,
                    "rate_bytes_per_s": 1000.0})
        assert p["t"] == "SIM_ADD_PASS_OK"
        rig.wait(lambda: rig.status()["mode"] == "DOWNLINK", 15, "DOWNLINK during the pass")
        rig.wait(lambda: rig.fc({"t": "SIM_STATUS"})["mode"] == "DOWNLINK", 5,
                 "FC heard MODE DOWNLINK")
        rig.wait(lambda: rig.status()["mode"] == "IDLE", 30, "IDLE after LOS")
        modes = [e["mode"] for e in rig.events("mode_changed")]
        assert modes[-2:] == ["DOWNLINK", "IDLE"], modes

        # Fault port: kill -9 a child; it takes the restart path.
        pid0 = rig.status()["children"]["steady"]["pid"]
        assert rig.req(rig.sup_ctrl, {"t": "SUP_KILL", "name": "steady"})["t"] == "SUP_OK"
        rig.wait(lambda: (lambda c: c["pid"] not in (None, pid0) and c["state"] == "running")(
            rig.status()["children"]["steady"]), 10, "steady restarted after the fault kill")
        assert rig.status()["fault_kills"] == 1
        assert rig.req(rig.sup_ctrl, {"t": "SUP_KILL", "name": "nope"})["t"] == "SUP_ERROR"
    finally:
        assert rig.stop() == 0, rig.text()[-3000:]


def test_critical_child_gives_up_enters_safe_fc_refuses_then_clears(tmp_path: Path) -> None:
    rig = Rig(tmp_path, [{"name": "crasher", "cmd": ["python", "-c", CRASH], "critical": True}])
    try:
        st = rig.wait(lambda: (lambda s: s if s["mode"] == "SAFE" else None)(rig.status()), 30,
                      "SAFE after the critical child gave up")
        ch = st["children"]["crasher"]
        assert ch["state"] == "failed" and ch["restarts"] == 3 and ch["starts"] == 4
        assert "crasher failed" in st["safe_reason"]
        delays = [e["restart_in_s"] for e in rig.events("child_exited") if e["name"] == "crasher"]
        assert delays == [0.2, 0.4, 0.8], delays          # back-off doubles
        assert rig.events("child_gave_up")[0]["critical"] is True

        rig.wait(lambda: rig.fc({"t": "SIM_STATUS"})["mode"] == "SAFE", 5, "FC in SAFE")
        r = rig.fc({"t": "SIM_ACQUIRE", "scene": "any"})
        assert r == {"t": "SIM_ACQUIRE_REFUSED", "reason": "SAFE"}

        assert rig.req(rig.sup_ctrl, {"t": "SUP_SAFE", "on": False})["t"] == "SUP_OK"
        rig.wait(lambda: rig.status()["mode"] != "SAFE", 5, "SAFE cleared")
        rig.wait(lambda: rig.status()["children"]["crasher"]["starts"] >= 5, 10,
                 "crasher restarted after the operator reset")
        rig.wait(lambda: rig.fc({"t": "SIM_STATUS"})["mode"] != "SAFE", 5, "FC left SAFE")
        # Operator SAFE latches too.
        rig.req(rig.sup_ctrl, {"t": "SUP_SAFE", "on": True, "reason": "test"})
        rig.wait(lambda: rig.status()["safe_reason"] == "test", 5, "operator SAFE")
    finally:
        assert rig.stop() == 0, rig.text()[-3000:]
