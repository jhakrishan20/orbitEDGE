"""oe-sim-link — the simulated space link (BRIEF §5.1, §6.10): radio + RF path.

Downlink: datagrams from the FC (link.onboard_rx) go to the ground gateway (link.gw_addr).
Uplink:   datagrams from the gateway (link.ground_rx) go to the FC (fc.link_rx_addr) after
          the pass's `uplink_latency_ms` (wall time: a physical delay).

Both directions pass only while a pass from the FC CONTACT_PLAN is open (mission time) and
the link is not cut. Downlink datagrams are dropped at `loss_pct` (seeded RNG) and above
the pass rate (token bucket in mission time, `burst_bytes` deep); uplink at
`uplink_loss_pct`. Every drop is counted by reason. Payloads are not parsed.

LINK_STATUS {up, pass_id} goes to the FC (and on to oe-downlink) on every change and at
`status_hz`: the stand-in for the transceiver's lock indication.

Sim control port (link.ctrl_addr, CBOR/UDP; tests and the console's fault button):
    {t: SIM_LINK_CUT, cut: bool}                      -> {t: SIM_LINK_OK, ...status}
    {t: SIM_LINK_SET, loss_pct?, uplink_loss_pct?}    -> {t: SIM_LINK_OK, ...status}
    {t: SIM_LINK_STATUS}                              -> {t: SIM_LINK_OK, ...status}
"""
from __future__ import annotations

import heapq
import os
import random
import select
import socket
import time
from typing import Any

import cbor2

from orbitedge.common.config import get_service_config
from orbitedge.common.fc import FcListener, TimeModel, encode
from orbitedge.common.hk import parse_endpoint
from orbitedge.common.service import Service
from orbitedge.contracts import ids


def _udp(bind: str | None = None, rcvbuf: int = 0) -> socket.socket:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    if rcvbuf:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, rcvbuf)
    if bind:
        s.bind(parse_endpoint(bind))
    s.setblocking(False)
    return s


class SimLink(Service):
    def __init__(self) -> None:
        super().__init__(os.environ.get("OE_COMPONENT", "oe-sim-link"))
        self.cfg = get_service_config(self.component)
        lk, sim = self.cfg["link"], self.cfg["sim_link"]
        self.loss = float(sim["loss_pct"]) / 100.0
        self.up_loss = float(sim["uplink_loss_pct"]) / 100.0
        self.burst = float(sim["burst_bytes"])
        self.status_period = 1.0 / float(sim["status_hz"])
        self.rng = random.Random(int(sim["seed"]))
        rcvbuf = int(sim["socket_buffer_bytes"])
        self.tm = TimeModel(int(self.cfg["mission_epoch_ns"]))
        self.fc = FcListener(self.cfg["fc"]["endpoints"][self.component])
        self.down = _udp(lk["onboard_rx"], rcvbuf)
        self.up = _udp(lk["ground_rx"], rcvbuf)
        self.ctrl = _udp(lk["ctrl_addr"])
        # Forwarding blocks briefly on a full send buffer instead of dropping: the link
        # loses only what loss_pct / the rate cap / a closed window say.
        self.out = _udp(rcvbuf=0)
        self.out.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, rcvbuf)
        self.out.settimeout(0.05)
        self.gw = parse_endpoint(lk["gw_addr"])
        self.fc_link = parse_endpoint(self.cfg["fc"]["link_rx_addr"])
        self.passes: list[dict[str, Any]] = []
        self.cut = False
        self.tokens = 0.0
        self.last_mission: int | None = None
        self.pending: list[tuple[float, int, bytes]] = []   # uplink: (due, seq, datagram)
        self.seq = 0
        self.next_status = 0.0
        self.was_up: bool | None = None
        self.c = {k: 0 for k in ("down_rx", "down_tx", "down_bytes", "down_drop_closed",
                                 "down_send_errors",
                                 "down_drop_loss", "down_drop_rate", "up_rx", "up_tx",
                                 "up_drop_closed", "up_drop_loss", "status_sent")}

    # ------------------------------------------------------------------ state
    def current_pass(self) -> dict[str, Any] | None:
        now = self.tm.mission_now()
        if now is None:
            return None
        for p in self.passes:
            if int(p["aos_ns"]) <= now < int(p["los_ns"]):
                return p
        return None

    def is_up(self) -> bool:
        return not self.cut and self.current_pass() is not None

    def status(self) -> dict[str, Any]:
        p = self.current_pass()
        return {"up": not self.cut and p is not None, "cut": self.cut,
                "pass_id": int(p["pass_id"]) if p else None,
                "loss_pct": self.loss * 100.0, "uplink_loss_pct": self.up_loss * 100.0,
                "counters": dict(self.c)}

    # ------------------------------------------------------------------ service hooks
    def mission_time_ns(self) -> int | None:
        return self.tm.mission_now()

    def hk_fields(self) -> dict[str, Any]:
        s = self.status()
        return {**s.pop("counters"), **s, "time_valid": self.tm.valid,
                "passes_known": len(self.passes), "uplink_pending": len(self.pending)}

    def on_poll(self, budget_s: float) -> None:
        end = time.monotonic() + budget_s
        while not self.stopping:
            self._rx_fc()
            self._refill()
            self._pump_down()
            self._pump_up()
            self._deliver_uplink()
            self._ctrl()
            self._status()
            remaining = end - time.monotonic()
            if remaining <= 0:
                return
            wait = 0.01
            if self.pending:
                wait = max(0.0, min(wait, self.pending[0][0] - time.monotonic()))
            select.select([self.fc.sock, self.down, self.up, self.ctrl], [], [],
                          min(remaining, wait))

    def on_stop(self) -> None:
        for s in (self.down, self.up, self.ctrl, self.out):
            s.close()
        self.fc.close()

    # ------------------------------------------------------------------ work
    def _rx_fc(self) -> None:
        for msg, _a in self.fc.recv_all():
            t = msg.get("t")
            if t == ids.FC_TIME:
                self.tm.on_time(msg)
            elif t == ids.FC_CONTACT_PLAN:
                self.passes = list(msg.get("passes", []))

    def _refill(self) -> None:
        now = self.tm.mission_now()
        p = self.current_pass()
        if now is None or p is None:
            self.last_mission, self.tokens = now, 0.0
            return
        if self.last_mission is not None:
            dt = max(0, now - self.last_mission) / 1e9
            self.tokens = min(self.burst, self.tokens + float(p["rate_bytes_per_s"]) * dt)
        self.last_mission = now

    def _pump_down(self) -> None:
        up = self.is_up()
        while True:
            try:
                data = self.down.recv(65535)
            except (BlockingIOError, InterruptedError):
                return
            self.c["down_rx"] += 1
            if not up:
                self.c["down_drop_closed"] += 1
            elif self.loss and self.rng.random() < self.loss:
                self.c["down_drop_loss"] += 1
            elif self.tokens < len(data):
                self.c["down_drop_rate"] += 1
            else:
                self.tokens -= len(data)
                try:
                    self.out.sendto(data, self.gw)
                    self.c["down_tx"] += 1
                    self.c["down_bytes"] += len(data)
                except OSError:
                    self.c["down_send_errors"] += 1   # gateway not listening

    def _pump_up(self) -> None:
        p = self.current_pass()
        up = not self.cut and p is not None
        latency = float(p.get("uplink_latency_ms", 0)) / 1000.0 if p else 0.0
        while True:
            try:
                data = self.up.recv(65535)
            except (BlockingIOError, InterruptedError):
                return
            self.c["up_rx"] += 1
            if not up:
                self.c["up_drop_closed"] += 1
            elif self.up_loss and self.rng.random() < self.up_loss:
                self.c["up_drop_loss"] += 1
            else:
                self.seq += 1
                heapq.heappush(self.pending, (time.monotonic() + latency, self.seq, data))

    def _deliver_uplink(self) -> None:
        now = time.monotonic()
        while self.pending and self.pending[0][0] <= now:
            _due, _s, data = heapq.heappop(self.pending)
            try:
                self.out.sendto(data, self.fc_link)
                self.c["up_tx"] += 1
            except OSError:
                self.c["up_drop_closed"] += 1

    def _status(self) -> None:
        up = self.is_up()
        now = time.monotonic()
        if up == self.was_up and now < self.next_status:
            return
        if up != self.was_up:
            p = self.current_pass()
            self.log.info("link_up" if up else "link_down", code="OE-LINK-STATE", cut=self.cut,
                          pass_id=int(p["pass_id"]) if p else None)
        self.was_up = up
        self.next_status = now + self.status_period
        p = self.current_pass()
        msg = {"t": "LINK_STATUS", "up": up, "cut": self.cut,
               "pass_id": int(p["pass_id"]) if p else None}
        try:
            self.out.sendto(encode(msg), self.fc_link)
            self.c["status_sent"] += 1
        except OSError:
            pass

    def _ctrl(self) -> None:
        while True:
            try:
                data, addr = self.ctrl.recvfrom(65535)
            except (BlockingIOError, InterruptedError):
                return
            try:
                msg = cbor2.loads(data)
                t = msg.get("t")
                if t == "SIM_LINK_CUT":
                    self.cut = bool(msg["cut"])
                    self.log.warn("link_cut" if self.cut else "link_restored",
                                  code="OE-LINK-CUT", cut=self.cut)
                elif t == "SIM_LINK_SET":
                    if "loss_pct" in msg:
                        self.loss = float(msg["loss_pct"]) / 100.0
                    if "uplink_loss_pct" in msg:
                        self.up_loss = float(msg["uplink_loss_pct"]) / 100.0
                    self.log.info("link_set", loss_pct=self.loss * 100,
                                  uplink_loss_pct=self.up_loss * 100)
                elif t != "SIM_LINK_STATUS":
                    raise ValueError(f"unknown request {t!r}")
                if t == "SIM_LINK_CUT":
                    self._status()   # tell the onboard side at once
                reply = {"t": "SIM_LINK_OK", **self.status()}
            except Exception as e:  # noqa: BLE001 — report to the requester, keep running
                reply = {"t": "SIM_ERROR", "err": str(e)}
            try:
                self.ctrl.sendto(encode(reply), addr)
            except OSError:
                pass


def main() -> int:
    return SimLink().run()


if __name__ == "__main__":
    raise SystemExit(main())
