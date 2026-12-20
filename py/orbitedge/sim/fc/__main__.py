"""oe-sim-fc — simulated flight computer (BRIEF §6.11).

* Mission clock: starts at the mission epoch and runs at `time_accel` outside
  acquisitions and at 1x from each ACQ_CMD until `acq_hold_ms` after its window ends
  (BRIEF §3.3). An extra TIME goes out on every rate change.
* TIME (1 Hz, all), ORBIT (1 Hz) and ATTITUDE (10 Hz) to the FC bridge.
* ACQ_CMD: from the configured schedule or the sim control port. The FC sends a fresh
  TIME, then ACQ_CMD {acq_id, mode, scene, start_ns, end_ns} with start = now + lead;
  end = start + scene duration / rate_scale.
* HK sink for every onboard process (BRIEF §6.12).

Sim control port (fc.ctrl_addr, CBOR/UDP; tests and the console use it):
    {t: SIM_ACQUIRE, scene}  -> {t: SIM_ACQUIRE_OK, acq_id, mode, scene, start_ns, end_ns}
                             or {t: SIM_ACQUIRE_REFUSED, reason} while the store signals
                                REQ_NO_L0_ACQ / REFUSE_ACQ (received on fc.rx_addr)
    {t: SIM_STATUS}          -> {t: SIM_STATUS_OK, mission_time_ns, rate, active}
"""
from __future__ import annotations

import os
import select
import socket
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import cbor2

from orbitedge.common.config import get_service_config
from orbitedge.common.fc import encode, send_to
from orbitedge.common.hk import HkSink, parse_endpoint
from orbitedge.common.service import Service
from orbitedge.contracts import ids
from orbitedge.sim.fc.orbit import OrbitModel
from orbitedge.tools.scenegen.oescene import read_header_file, scene_duration_ns

_SENSOR_MODE = {"sar": "SAR", "msi": "MSI"}  # ACQ_CMD mode per scene sensor


class MissionClock:
    """Piecewise-linear mission clock: mission = anchor + (mono - mono_anchor) * rate."""

    def __init__(self, epoch_ns: int, rate: float) -> None:
        self._mono_anchor = time.monotonic_ns()
        self._mission_anchor = epoch_ns
        self.rate = rate

    def now(self, mono_ns: int | None = None) -> int:
        mono = time.monotonic_ns() if mono_ns is None else mono_ns
        return self._mission_anchor + int((mono - self._mono_anchor) * self.rate)

    def set_rate(self, rate: float) -> bool:
        if rate == self.rate:
            return False
        mono = time.monotonic_ns()
        self._mission_anchor = self.now(mono)
        self._mono_anchor = mono
        self.rate = rate
        return True


@dataclass
class Acquisition:
    acq_id: int
    mode: str
    scene: str
    start_ns: int
    end_ns: int
    hold_until_ns: int


@dataclass
class Scheduled:
    scene: str
    at_ns: int
    issued: bool = False


@dataclass
class _Periodic:
    period_s: float
    next_s: float = field(default=0.0)

    def due(self, now_s: float) -> bool:
        if now_s >= self.next_s:
            self.next_s = max(self.next_s + self.period_s, now_s)
            return True
        return False


class SimFc(Service):
    def __init__(self) -> None:
        super().__init__(os.environ.get("OE_COMPONENT", "oe-sim-fc"))
        self.cfg = get_service_config(self.component)
        fc = self.cfg["fc_sim"]
        self.epoch_ns = int(self.cfg["mission_epoch_ns"])
        self.rate_scale = float(self.cfg["rate_scale"])
        self.scenes_dir = Path(self.cfg["scenes_dir"])
        self.accel = float(fc["time_accel"])
        self.time_base_version = int(fc["time_base_version"])
        self.fpga_offset_ns = int(fc["fpga_offset_ns"])
        self.fpga_drift_ppm = float(fc["fpga_drift_ppm"])
        self.lead_ns = int(fc["acq_lead_ms"]) * 1_000_000
        self.hold_ns = int(fc["acq_hold_ms"]) * 1_000_000
        self.orbit = OrbitModel.from_config(fc["orbit"])
        self.sat_id = int(self.cfg["sat_id"]) & 0xFFFF
        self._acq_orbit, self._acq_seq = 0, 0
        self.clock = MissionClock(self.epoch_ns, self.accel)

        endpoints: dict[str, str] = dict(self.cfg["fc"]["endpoints"])
        self.routes: dict[str, list[str]] = {}
        for mtype, dests in fc["routes"].items():
            names = list(endpoints) if dests == "all" else list(dests)
            unknown = [n for n in names if n not in endpoints]
            if unknown:
                raise ValueError(f"fc_sim.routes.{mtype}: unknown consumers {unknown}")
            self.routes[mtype] = [endpoints[n] for n in names]

        self.schedule = [
            Scheduled(scene=a["scene"], at_ns=self.epoch_ns + int(float(a["at_mission_s"]) * 1e9))
            for a in fc.get("acquisitions", []) or []
        ]
        self.active: list[Acquisition] = []
        self.acq_issued = 0
        self.sent: dict[str, int] = {}
        self._t_time = _Periodic(1.0 / float(fc["time_hz"]))
        self._t_orbit = _Periodic(1.0 / float(fc["orbit_hz"]))
        self._t_att = _Periodic(1.0 / float(fc["attitude_hz"]))

        self.out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.out.setblocking(False)
        self.ctrl = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.ctrl.bind(parse_endpoint(self.cfg["fc"]["ctrl_addr"]))
        self.ctrl.setblocking(False)
        # Onboard -> FC messages (store pressure signals, §6.11). Latched until cleared.
        self.rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.rx.bind(parse_endpoint(self.cfg["fc"]["rx_addr"]))
        self.rx.setblocking(False)
        self.no_l0_acq = False
        self.refuse_acq = False
        self.acq_refused = 0

        # The FC is the HK sink (BRIEF §6.12). OE_HK_SINK_ADDR lets tests collect HK
        # themselves; by default the sink binds the address every service sends to.
        self._hk_addr = os.environ.get("OE_HK_SINK_ADDR",
                                       os.environ.get("OE_HK_ADDR", "127.0.0.1:52001"))
        self._sink: HkSink | None = None
        self._sink_thread: threading.Thread | None = None
        self._sink_stop = threading.Event()

    # ------------------------------------------------------------------ service hooks
    def mission_time_ns(self) -> int | None:
        return self.clock.now()

    def on_start(self) -> None:
        self._sink = HkSink(self._hk_addr)
        self._sink_thread = threading.Thread(target=self._sink_loop, name="hk-sink", daemon=True)
        self._sink_thread.start()
        self.log.info("hk_sink_listening", addr=self._hk_addr, time_accel=self.accel)
        self.log.info("fc_ready", rate_scale=self.rate_scale, scheduled=len(self.schedule),
                      routes={k: len(v) for k, v in self.routes.items()})

    def on_poll(self, budget_s: float) -> None:
        end = time.monotonic() + budget_s
        while not self.stopping:
            self._handle_ctrl()
            self._handle_rx()
            self._run_schedule()
            self._manage_rate()
            self._periodic()
            remaining = end - time.monotonic()
            if remaining <= 0:
                return
            select.select([self.ctrl, self.rx], [], [], min(remaining, 0.01))

    def hk_fields(self) -> dict[str, Any]:
        return {"rate": self.clock.rate, "active_acqs": len(self.active),
                "acq_issued": self.acq_issued, "sent": dict(self.sent),
                "no_l0_acq": self.no_l0_acq, "refuse_acq": self.refuse_acq,
                "acq_refused": self.acq_refused}

    def on_stop(self) -> None:
        self._sink_stop.set()
        if self._sink_thread is not None:
            self._sink_thread.join(timeout=2.0)
        if self._sink is not None:
            self._sink.close()
        self.ctrl.close()
        self.rx.close()
        self.out.close()

    # ------------------------------------------------------------------ messages
    def _publish(self, mtype: str, msg: dict[str, Any]) -> None:
        msg = {"t": mtype, **msg}
        for ep in self.routes.get(mtype, []):
            send_to(self.out, ep, msg)
        self.sent[mtype] = self.sent.get(mtype, 0) + 1

    def _send_time(self) -> None:
        self._publish(ids.FC_TIME, {
            "mission_time_ns": self.clock.now(),
            "time_base_version": self.time_base_version,
            "fpga_offset_ns": self.fpga_offset_ns,
            "fpga_drift_ppm": self.fpga_drift_ppm,
            "rate": self.clock.rate,  # CR-3: clients extrapolate mission time exactly
        })

    def _periodic(self) -> None:
        now_s = time.monotonic()
        if self._t_time.due(now_s):
            self._send_time()
        mission = self.clock.now()
        t_s = (mission - self.epoch_ns) / 1e9
        if self._t_orbit.due(now_s):
            self._publish(ids.FC_ORBIT, {"mission_time_ns": mission, **self.orbit.state(t_s)})
        if self._t_att.due(now_s):
            self._publish(ids.FC_ATTITUDE, {
                "mission_time_ns": mission, "q_ecef_body": list(self.orbit.nadir_quaternion(t_s)),
                "frame": "ECEF", "pointing": "NADIR",
            })

    def _manage_rate(self) -> None:
        now = self.clock.now()
        self.active = [a for a in self.active if a.hold_until_ns > now]
        want = 1.0 if self.active else self.accel
        if self.clock.set_rate(want):
            self.log.info("fc_rate", rate=want, active=len(self.active))
            self._send_time()

    # ------------------------------------------------------------------ acquisitions
    def _run_schedule(self) -> None:
        now = self.clock.now()
        for s in self.schedule:
            if not s.issued and now >= s.at_ns - self.lead_ns:
                s.issued = True
                if self.acq_blocked():
                    self.acq_refused += 1
                    self.log.warn("acq_refused", scene=s.scene, reason=self.acq_blocked())
                    continue
                self.issue_acquisition(s.scene, min_start_ns=s.at_ns)

    def acq_blocked(self) -> str | None:
        """Every MVP acquisition records L0, so either store signal blocks it."""
        if self.refuse_acq:
            return "REFUSE_ACQ"
        if self.no_l0_acq:
            return "REQ_NO_L0_ACQ"
        return None

    def _handle_rx(self) -> None:
        while True:
            try:
                data, _addr = self.rx.recvfrom(65535)
            except (BlockingIOError, InterruptedError):
                return
            try:
                msg = cbor2.loads(data)
            except Exception:  # noqa: BLE001 — malformed datagram: ignore
                continue
            t, active = msg.get("t"), bool(msg.get("active"))
            if t == ids.FC_REQ_NO_L0_ACQ and active != self.no_l0_acq:
                self.no_l0_acq = active
                self.log.warn("fc_no_l0_acq", active=active, pressure=msg.get("pressure"))
            elif t == ids.FC_REFUSE_ACQ and active != self.refuse_acq:
                self.refuse_acq = active
                self.log.warn("fc_refuse_acq", active=active, pressure=msg.get("pressure"))

    def issue_acquisition(self, scene: str, min_start_ns: int = 0) -> dict[str, Any]:
        path = self.scenes_dir / f"{scene}.oescene"
        header = read_header_file(str(path))  # scene *header* only — never truth
        mode = _SENSOR_MODE[header["sensor"]]
        # 1x from now until the window (plus hold) is over; TIME first so every consumer
        # can map start_ns onto its own clock.
        if self.clock.set_rate(1.0):
            self.log.info("fc_rate", rate=1.0, active=len(self.active) + 1)
        self._send_time()
        start = max(self.clock.now() + self.lead_ns, min_start_ns)
        end = start + int(scene_duration_ns(header) / self.rate_scale) + 1
        acq_id = self._next_acq_id(start)
        acq = Acquisition(acq_id, mode, scene, start, end, end + self.hold_ns)
        self.active.append(acq)
        self.acq_issued += 1
        self._publish(ids.FC_ACQ_CMD, {"acq_id": acq_id, "mode": mode, "scene": scene,
                                          "start_ns": start, "end_ns": end})
        self.log.info("acq_cmd_sent", acq_id=acq_id, mode=mode, scene=scene, start_ns=start,
                      end_ns=end, duration_s=round((end - start) / 1e9, 3))
        return {"acq_id": acq_id, "mode": mode, "scene": scene, "start_ns": start,
                "end_ns": end}

    def _next_acq_id(self, start_ns: int) -> int:
        """acq_id = sat_id(16) | orbit(24) | seq_in_orbit(24) (BRIEF §6.5); orbit numbers
        count from 1 at the mission epoch, seq_in_orbit from 1 within each orbit."""
        orbit = int((start_ns - self.epoch_ns) / 1e9 // self.orbit.period_s) + 1
        if orbit != self._acq_orbit:
            self._acq_orbit, self._acq_seq = orbit, 0
        self._acq_seq += 1
        return (self.sat_id << 48) | ((orbit & 0xFFFFFF) << 24) | (self._acq_seq & 0xFFFFFF)

    def _handle_ctrl(self) -> None:
        while True:
            try:
                data, addr = self.ctrl.recvfrom(65535)
            except (BlockingIOError, InterruptedError):
                return
            try:
                msg = cbor2.loads(data)
                t = msg.get("t")
                if t == "SIM_ACQUIRE" and self.acq_blocked():
                    self.acq_refused += 1
                    self.log.warn("acq_refused", scene=msg.get("scene"), reason=self.acq_blocked())
                    reply: dict[str, Any] = {"t": "SIM_ACQUIRE_REFUSED",
                                             "reason": self.acq_blocked()}
                elif t == "SIM_ACQUIRE":
                    reply = {"t": "SIM_ACQUIRE_OK", **self.issue_acquisition(str(msg["scene"]))}
                elif t == "SIM_STATUS":
                    reply = {"t": "SIM_STATUS_OK", "mission_time_ns": self.clock.now(),
                             "rate": self.clock.rate, "active": len(self.active)}
                else:
                    reply = {"t": "SIM_ERROR", "err": f"unknown request {t!r}"}
            except Exception as e:  # noqa: BLE001 — report to the requester, keep running
                self.log.warn("fc_ctrl_error", error=str(e))
                reply = {"t": "SIM_ERROR", "err": str(e)}
            try:
                self.ctrl.sendto(encode(reply), addr)
            except OSError:
                pass

    # ------------------------------------------------------------------ HK sink
    def _sink_loop(self) -> None:
        assert self._sink is not None
        while not self._sink_stop.is_set():
            frame = self._sink.recv(timeout=0.5)
            if frame is None:
                continue
            self.log.info(
                "hk_rx",
                src=frame.get("component"),
                src_pid=frame.get("pid"),
                src_mode=frame.get("mode"),
                heartbeat=frame.get("heartbeat"),
            )


def main() -> int:
    return SimFc().run()


if __name__ == "__main__":
    raise SystemExit(main())
