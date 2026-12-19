"""Service base loop (Python mirror of cpp/common Service).

An M0 service installs SIGTERM/SIGINT handlers, emits an HK heartbeat once per second
until asked to stop, then exits cleanly (code 0). Subclasses override on_start/on_tick/
on_stop for real work in later milestones.
"""
from __future__ import annotations

import os
import signal
import threading

from .hk import HkEmitter
from .log import Logger


class Service:
    def __init__(self, component: str, hk_addr: str | None = None) -> None:
        self.component = component
        self.log = Logger(component)
        self.mode = "IDLE"
        self._stop = threading.Event()
        addr = hk_addr or os.environ.get("OE_HK_ADDR", "127.0.0.1:52001")
        self.hk = HkEmitter(component, addr)
        self.hk_period_s = float(os.environ.get("OE_HK_PERIOD_MS", "1000")) / 1000.0

    # --- hooks for subclasses ---
    def on_start(self) -> None:  # noqa: B027 (intentionally empty default)
        pass

    def on_tick(self, heartbeat: int) -> None:  # noqa: B027
        pass

    def on_stop(self) -> None:  # noqa: B027
        pass

    def mission_time_ns(self) -> int | None:
        """FC mission time, or None until the time service exists (M2+)."""
        return None

    def request_stop(self) -> None:
        self._stop.set()

    def _install_signals(self) -> None:
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: self._stop.set())

    def run(self) -> int:
        self._install_signals()
        self.log.info("service_start", pid=os.getpid(), mode=self.mode)
        self.on_start()

        heartbeat = 0
        try:
            while not self._stop.is_set():
                self.on_tick(heartbeat)
                mt = self.mission_time_ns()
                self.log.set_mission_time(mt)
                if not self.hk.send(self.mode, heartbeat, ts_mission_ns=mt):
                    self.log.warn("hk_send_failed", heartbeat=heartbeat)
                heartbeat += 1
                self._stop.wait(self.hk_period_s)
        finally:
            self.on_stop()
            self.hk.close()
        self.log.info("service_stop", heartbeats=heartbeat, reason="signal")
        return 0
