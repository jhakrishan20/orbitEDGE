"""oe-sim-fc — simulated flight computer (BRIEF §6.11).

* Mission clock: starts at the mission epoch and runs at `time_accel` outside
  acquisitions and at 1x from each ACQ_CMD until `acq_hold_ms` after its window ends
  (BRIEF §3.3). An extra TIME goes out on every rate change.
* TIME (1 Hz, all), ORBIT (1 Hz) and ATTITUDE (10 Hz) to the FC bridge.
* ACQ_CMD: from the configured schedule or the sim control port. The FC sends a fresh
  TIME, then ACQ_CMD {acq_id, mode, scene, start_ns, end_ns} with start = now + lead;
  end = start + scene duration / rate_scale.
* HK sink for every onboard process (BRIEF §6.12). Each frame is forwarded as {t: HK, hk}
  to the `HK` route (the supervisor's heartbeat watch) and to `hk_debug_addr` (the
  console's labelled debug feed). While a pass is open and the link reports lock, one
  HK_FRAME {seq, mission_time_ns, mode, components} per `hk_link.period_s` goes down the
  space link with the payload data (M7).
* MODE (§6.11) from the supervisor's mode manager on fc.rx_addr: the FC reports it in HK
  and refuses acquisitions in SAFE.
* CONTACT_PLAN (§6.10): ground passes from `fc_sim.contact_plan` plus any added on the
  control port, sent on change and every `publish_period_s` (UDP is lossy). Passes that
  ended within `history_s` stay in the plan so a restarted consumer can still count them.
* Space-link relay (§5.2): oe-downlink datagrams (fc.dl_rx_addr) go to the link unparsed;
  from the link (fc.link_rx_addr), telecommands go out as TC {tc} and the link's
  LINK_STATUS is passed on, both by `routes`.

Sim control port (fc.ctrl_addr, CBOR/UDP; tests and the console use it):
    {t: SIM_ACQUIRE, scene, after_ns?}
                             -> {t: SIM_ACQUIRE_OK, acq_id, mode, scene, start_ns, end_ns}
                                (after_ns: start no earlier than this mission time; chains
                                acquisitions back to back for the M8 ingest benchmark)
                             or {t: SIM_ACQUIRE_REFUSED, reason} while the store signals
                                REQ_NO_L0_ACQ / REFUSE_ACQ (received on fc.rx_addr) or
                                the mode is SAFE
    {t: SIM_STATUS}          -> {t: SIM_STATUS_OK, mission_time_ns, rate, active, passes,
                                 mode, link_up, acquisitions (last 24 commanded)}
    {t: SIM_ADD_PASS, in_s, duration_s, rate_bytes_per_s, uplink_latency_ms}
                             -> {t: SIM_ADD_PASS_OK, pass_id, aos_ns, los_ns, ...}
                                (in_s / duration_s are mission seconds from now)
"""
from __future__ import annotations

import os
import select
import socket
import threading
import time
from collections import deque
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
        # The commanded plan as ground ops know it (console timeline/map, M9; sim status only)
        self.recent: deque[dict[str, Any]] = deque(maxlen=24)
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

        # Contact plan (§6.10) and the space-link relay (§5.2).
        cp = fc["contact_plan"]
        self.cp_period_s = float(cp["publish_period_s"])
        self.cp_horizon_ns = int(float(cp["horizon_s"]) * 1e9)
        self.cp_history_ns = int(float(cp["history_s"]) * 1e9)
        self.passes: list[dict[str, Any]] = []
        self._plan_lock = threading.Lock()
        for p in cp.get("passes", []) or []:
            self.add_pass(self.epoch_ns + int(float(p["aos_s"]) * 1e9), float(p["duration_s"]),
                          float(p["rate_bytes_per_s"]), float(p["uplink_latency_ms"]))
        self._t_plan = _Periodic(self.cp_period_s)
        self._plan_dirty = True
        self.link_addr = parse_endpoint(self.cfg["link"]["onboard_rx"])
        self.dl_rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.dl_rx.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, int(cp["relay_buffer_bytes"]))
        self.dl_rx.bind(parse_endpoint(self.cfg["fc"]["dl_rx_addr"]))
        self.link_rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.link_rx.bind(parse_endpoint(self.cfg["fc"]["link_rx_addr"]))
        self.relay_out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.relay_out.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF,
                                  int(cp["relay_buffer_bytes"]))
        self.relay = {"dl_packets": 0, "dl_bytes": 0, "dl_send_errors": 0, "tc": 0,
                      "link_status": 0, "uplink_other": 0}
        self._relay_thread: threading.Thread | None = None

        # HK over the link (M7) and the console's direct debug feed.
        hl = fc["hk_link"]
        self.hk_link_on = bool(hl["enabled"])
        self.hk_link_period_s = float(hl["period_s"])
        self.hk_link_max = int(hl["max_bytes"])
        self.hk_stale_s = float(hl["stale_s"])
        dbg = str(fc.get("hk_debug_addr") or "")
        self.hk_debug = parse_endpoint(dbg) if dbg else None
        self.hk_latest: dict[str, tuple[float, dict[str, Any]]] = {}
        self._hk_lock = threading.Lock()
        self._hk_out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._t_hk_link = _Periodic(self.hk_link_period_s)
        self.hk_frames = {"sent": 0, "bytes": 0, "trimmed": 0, "send_errors": 0}
        self.hk_frame_seq = 0
        self._hk_summary_next = 0.0
        self.link_up = False          # last LINK_STATUS from the link (relay thread)
        self.link_status_mono = 0.0
        self.sc_mode = "IDLE"         # spacecraft payload mode from the supervisor (MODE)
        self.sc_mode_reason = ""

    # ------------------------------------------------------------------ service hooks
    def mission_time_ns(self) -> int | None:
        return self.clock.now()

    def on_start(self) -> None:
        self._sink = HkSink(self._hk_addr)
        self._sink_thread = threading.Thread(target=self._sink_loop, name="hk-sink", daemon=True)
        self._sink_thread.start()
        self._relay_thread = threading.Thread(target=self._relay_loop, name="link-relay",
                                              daemon=True)
        self._relay_thread.start()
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
            self._contact_plan()
            self._hk_link()
            remaining = end - time.monotonic()
            if remaining <= 0:
                return
            select.select([self.ctrl, self.rx], [], [], min(remaining, 0.01))

    def hk_fields(self) -> dict[str, Any]:
        return {"rate": self.clock.rate, "active_acqs": len(self.active),
                "acq_issued": self.acq_issued, "sent": dict(self.sent),
                "no_l0_acq": self.no_l0_acq, "refuse_acq": self.refuse_acq,
                "acq_refused": self.acq_refused, "passes": len(self.passes),
                "relay": dict(self.relay), "sc_mode": self.sc_mode,
                "link_up": self.link_up, "hk_frames": dict(self.hk_frames),
                "lat_deg": round(self._sat_state()["lat_deg"], 4),
                "lon_deg": round(self._sat_state()["lon_deg"], 4)}

    def _sat_state(self) -> dict[str, Any]:
        return self.orbit.state((self.clock.now() - self.epoch_ns) / 1e9)

    def on_stop(self) -> None:
        self._sink_stop.set()
        if self._sink_thread is not None:
            self._sink_thread.join(timeout=2.0)
        if self._relay_thread is not None:
            self._relay_thread.join(timeout=2.0)
        for s in (self.dl_rx, self.link_rx, self.relay_out, self._hk_out):
            s.close()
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
        """Every MVP acquisition records L0, so either store signal blocks it; so does SAFE."""
        if self.sc_mode == ids.MODES[4]:  # SAFE
            return "SAFE"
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
            if not isinstance(msg, dict):
                continue
            t, active = msg.get("t"), bool(msg.get("active"))
            if t == ids.FC_MODE:
                mode = str(msg.get("mode", ""))
                if mode in ids.MODES and mode != self.sc_mode:
                    self.log.info("fc_mode", code="OE-FC-MODE", mode=mode, previous=self.sc_mode,
                                  reason=msg.get("reason", ""))
                    self.sc_mode, self.sc_mode_reason = mode, str(msg.get("reason", ""))
                    self.mode = mode
            elif t == ids.FC_REQ_NO_L0_ACQ and active != self.no_l0_acq:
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
        self.recent.append({"acq_id": acq_id, "mode": mode, "scene": scene, "start_ns": start,
                            "end_ns": end})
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
                    reply = {"t": "SIM_ACQUIRE_OK", **self.issue_acquisition(
                        str(msg["scene"]), int(msg.get("after_ns") or 0))}
                elif t == "SIM_STATUS":
                    reply = {"t": "SIM_STATUS_OK", "mission_time_ns": self.clock.now(),
                             "rate": self.clock.rate, "active": len(self.active),
                             "passes": self.plan_passes(), "mode": self.sc_mode,
                             "link_up": self.link_up, "acquisitions": list(self.recent)}
                elif t == "SIM_ADD_PASS":
                    p = self.add_pass(self.clock.now() + int(float(msg["in_s"]) * 1e9),
                                      float(msg["duration_s"]), float(msg["rate_bytes_per_s"]),
                                      float(msg.get("uplink_latency_ms", 0.0)))
                    reply = {"t": "SIM_ADD_PASS_OK", **p}
                else:
                    reply = {"t": "SIM_ERROR", "err": f"unknown request {t!r}"}
            except Exception as e:  # noqa: BLE001 — report to the requester, keep running
                self.log.warn("fc_ctrl_error", error=str(e))
                reply = {"t": "SIM_ERROR", "err": str(e)}
            try:
                self.ctrl.sendto(encode(reply), addr)
            except OSError:
                pass

    # ------------------------------------------------------------------ contact plan
    def add_pass(self, aos_ns: int, duration_s: float, rate: float,
                 uplink_latency_ms: float) -> dict[str, Any]:
        if duration_s <= 0 or rate <= 0:
            raise ValueError("a pass needs duration_s > 0 and rate_bytes_per_s > 0")
        with self._plan_lock:
            pid = max((p["pass_id"] for p in self.passes), default=0) + 1
            p = {"pass_id": pid, "aos_ns": aos_ns, "los_ns": aos_ns + int(duration_s * 1e9),
                 "rate_bytes_per_s": rate, "uplink_latency_ms": uplink_latency_ms}
            self.passes.append(p)
            self.passes.sort(key=lambda x: x["aos_ns"])
        self._plan_dirty = True
        self.log.info("pass_added", code="OE-FC-PASS", **p)
        return p

    def plan_passes(self) -> list[dict[str, Any]]:
        now = self.clock.now()
        with self._plan_lock:
            return [dict(p) for p in self.passes
                    if p["los_ns"] > now - self.cp_history_ns
                    and p["aos_ns"] < now + self.cp_horizon_ns]

    def _contact_plan(self) -> None:
        if self._plan_dirty or self._t_plan.due(time.monotonic()):
            self._plan_dirty = False
            self._publish(ids.FC_CONTACT_PLAN, {"generated_ns": self.clock.now(),
                                                "passes": self.plan_passes()})

    # ------------------------------------------------------------------ HK over the link
    def pass_open(self, now_ns: int | None = None) -> int | None:
        now = self.clock.now() if now_ns is None else now_ns
        with self._plan_lock:
            for p in self.passes:
                if p["aos_ns"] <= now < p["los_ns"]:
                    return int(p["pass_id"])
        return None

    def build_hk_frame(self) -> bytes:
        """One HK_FRAME: the latest frame of every component, trimmed to hk_link.max_bytes
        by dropping the largest components' `fields` first (they stay listed as alive)."""
        now_mono = time.monotonic()
        comps: dict[str, dict[str, Any]] = {}
        with self._hk_lock:
            latest = dict(self.hk_latest)
        for name, (rx_mono, f) in sorted(latest.items()):
            age = now_mono - rx_mono
            entry: dict[str, Any] = {"mode": f.get("mode"), "heartbeat": f.get("heartbeat"),
                                     "ts_mission_ns": f.get("ts_mission_ns"),
                                     "age_ms": int(age * 1000)}
            if age > self.hk_stale_s:
                entry["stale"] = True
            else:
                entry["fields"] = f.get("fields", {})
            comps[name] = entry
        self.hk_frame_seq += 1
        frame = {"t": "HK_FRAME", "seq": self.hk_frame_seq, "mission_time_ns": self.clock.now(),
                 "mode": self.sc_mode, "components": comps}
        data = cbor2.dumps(frame)
        trimmed = 0
        while len(data) > self.hk_link_max:
            sized = [(len(cbor2.dumps(c.get("fields", {}))), n) for n, c in comps.items()
                     if "fields" in c]
            if not sized:
                break
            _sz, victim = max(sized)
            del comps[victim]["fields"]
            comps[victim]["trimmed"] = True
            trimmed += 1
            data = cbor2.dumps(frame)
        if trimmed:
            self.hk_frames["trimmed"] += trimmed
        return data

    def _hk_link(self) -> None:
        if not self.hk_link_on or not self._t_hk_link.due(time.monotonic()):
            return
        locked = self.link_up and time.monotonic() - self.link_status_mono < 2.0
        if self.pass_open() is None or not locked:
            return  # transmitter off outside passes, like the payload data
        data = self.build_hk_frame()
        try:
            self.relay_out.sendto(data, self.link_addr)
            self.hk_frames["sent"] += 1
            self.hk_frames["bytes"] += len(data)
        except OSError:
            self.hk_frames["send_errors"] += 1

    # ------------------------------------------------------------------ link relay
    def _relay_loop(self) -> None:
        tc_types = (ids.TC_ACK, ids.TC_NAK, ids.TC_PIN, ids.TC_UNPIN, ids.TC_DELETE,
                    ids.TC_POLICY)
        while not self._sink_stop.is_set():
            r, _w, _x = select.select([self.dl_rx, self.link_rx], [], [], 0.2)
            if self.dl_rx in r:
                for _ in range(256):
                    try:
                        data = self.dl_rx.recv(65535, socket.MSG_DONTWAIT)
                    except (BlockingIOError, InterruptedError):
                        break
                    self.relay["dl_packets"] += 1
                    self.relay["dl_bytes"] += len(data)
                    try:
                        self.relay_out.sendto(data, self.link_addr)
                    except OSError:
                        self.relay["dl_send_errors"] += 1
            if self.link_rx in r:
                for _ in range(256):
                    try:
                        data = self.link_rx.recv(65535, socket.MSG_DONTWAIT)
                    except (BlockingIOError, InterruptedError):
                        break
                    try:
                        msg = cbor2.loads(data)
                    except Exception:  # noqa: BLE001 — malformed: counted, not fatal
                        self.relay["uplink_other"] += 1
                        continue
                    t = msg.get("t") if isinstance(msg, dict) else None
                    if t in tc_types:
                        self.relay["tc"] += 1
                        self._relay_send(ids.FC_TC, {"tc": msg})
                    elif t == "LINK_STATUS":
                        self.relay["link_status"] += 1
                        self.link_up = bool(msg.get("up"))
                        self.link_status_mono = time.monotonic()
                        self._relay_send("LINK_STATUS", msg)
                    else:
                        self.relay["uplink_other"] += 1

    def _relay_send(self, mtype: str, msg: dict[str, Any]) -> None:
        data = encode({**msg, "t": mtype})
        for ep in self.routes.get(mtype, []):
            try:
                self.relay_out.sendto(data, parse_endpoint(ep))
            except OSError:
                pass

    # ------------------------------------------------------------------ HK sink
    def _sink_loop(self) -> None:
        assert self._sink is not None
        while not self._sink_stop.is_set():
            frame = self._sink.recv(timeout=0.5)
            if frame is None or not isinstance(frame, dict):
                continue
            comp = str(frame.get("component", "?"))
            with self._hk_lock:
                self.hk_latest[comp] = (time.monotonic(), frame)
            fwd = encode({"t": ids.FC_HK, "hk": frame})
            dests = list(self.routes.get(ids.FC_HK, []))
            for ep in dests:
                try:
                    self._hk_out.sendto(fwd, parse_endpoint(ep))
                except OSError:
                    pass
            if self.hk_debug is not None:
                try:
                    self._hk_out.sendto(fwd, self.hk_debug)
                except OSError:
                    pass
            self.log.debug(
                "hk_rx",
                src=frame.get("component"),
                src_pid=frame.get("pid"),
                src_mode=frame.get("mode"),
                heartbeat=frame.get("heartbeat"),
            )
            if time.monotonic() >= self._hk_summary_next:
                self._hk_summary_next = time.monotonic() + 10.0
                with self._hk_lock:
                    alive = sorted(n for n, (m, _f) in self.hk_latest.items()
                                   if time.monotonic() - m < self.hk_stale_s)
                self.log.info("hk_summary", components=alive, n=len(alive))


def main() -> int:
    return SimFc().run()


if __name__ == "__main__":
    raise SystemExit(main())
