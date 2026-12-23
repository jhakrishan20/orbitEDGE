"""Service base loop (Python mirror of cpp/common Service).

Installs SIGTERM/SIGINT handlers, then loops: on_poll() does the service's work in short
slices (it must return within the given budget), and once per HK period the loop calls
on_tick() and sends an HK frame with hk_fields(). Exits cleanly (code 0).
"""
from __future__ import annotations

import os
import signal
import threading
import time
from typing import Any

from .hk import HkEmitter
from .log import Logger


class Service:
    def __init__(self, component: str, hk_addr: str | None = None) -> None:
        self.component = component
        self.log = Logger(component)
        self.mode = "IDLE"
        self._stop = threading.Event()
        self._hk_now = threading.Event()
        addr = hk_addr or os.environ.get("OE_HK_ADDR", "127.0.0.1:52001")
        self.hk = HkEmitter(component, addr)
        self.hk_period_s = float(os.environ.get("OE_HK_PERIOD_MS", "1000")) / 1000.0

    # --- hooks for subclasses ---
    def on_start(self) -> None:  # noqa: B027 (intentionally empty default)
        pass

    def on_poll(self, budget_s: float) -> None:
        """Do work for at most budget_s. Default: idle until the next HK tick."""
        self._stop.wait(budget_s)

    def on_tick(self, heartbeat: int) -> None:  # noqa: B027
        pass

    def on_stop(self) -> None:  # noqa: B027
        pass

    def hk_fields(self) -> dict[str, Any]:
        return {}

    def mission_time_ns(self) -> int | None:
        """FC mission time, or None until the time service has been heard."""
        return None

    @property
    def stopping(self) -> bool:
        return self._stop.is_set()

    def hk_now(self) -> None:
        """Ask for an HK frame at the next loop turn instead of the next period (a field
        another service acts on just changed). Thread-safe; on_poll should return soon
        when `hk_pending` is true."""
        self._hk_now.set()

    @property
    def hk_pending(self) -> bool:
        return self._hk_now.is_set()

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
        next_hk = time.monotonic()
        try:
            while not self._stop.is_set():
                now = time.monotonic()
                if now >= next_hk or self._hk_now.is_set():
                    early = now < next_hk
                    self._hk_now.clear()
                    self.on_tick(heartbeat)
                    mt = self.mission_time_ns()
                    self.log.set_mission_time(mt)
                    if not self.hk.send(self.mode, heartbeat, ts_mission_ns=mt,
                                        fields=self.hk_fields()):
                        self.log.warn("hk_send_failed", heartbeat=heartbeat)
                    heartbeat += 1
                    if not early:
                        next_hk += self.hk_period_s
                        if next_hk <= now:
                            next_hk = now + self.hk_period_s
                self.on_poll(max(0.0, next_hk - time.monotonic()))
        finally:
            self.on_stop()
            self.hk.close()
        self.log.info("service_stop", heartbeats=heartbeat, reason="signal")
        return 0
