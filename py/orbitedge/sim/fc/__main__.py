"""oe-sim-fc main: mission clock + HK sink."""
from __future__ import annotations

import os
import threading
import time

from orbitedge.common.hk import HkSink
from orbitedge.common.service import Service

# A fixed, arbitrary mission epoch for the MVP (2025-01-01T00:00:00Z in ns).
MISSION_EPOCH_NS = 1_735_689_600_000_000_000


class SimFc(Service):
    def __init__(self) -> None:
        super().__init__(os.environ.get("OE_COMPONENT", "oe-sim-fc"))
        # Mission clock: base_ns advances from a monotonic anchor, scaled by time_accel.
        # (During real acquisitions the accel drops to 1x in M2; M0 runs at the default.)
        self._time_accel = float(os.environ.get("OE_TIME_ACCEL", "20"))
        self._mono_anchor = time.monotonic_ns()
        self._mission_base = MISSION_EPOCH_NS

        self._hk_addr = os.environ.get("OE_HK_ADDR", "127.0.0.1:52001")
        self._sink: HkSink | None = None
        self._sink_thread: threading.Thread | None = None
        self._sink_stop = threading.Event()

    def mission_time_ns(self) -> int:
        elapsed = time.monotonic_ns() - self._mono_anchor
        return self._mission_base + int(elapsed * self._time_accel)

    def on_start(self) -> None:
        self._sink = HkSink(self._hk_addr)
        self._sink_thread = threading.Thread(target=self._sink_loop, name="hk-sink", daemon=True)
        self._sink_thread.start()
        self.log.info(
            "hk_sink_listening", addr=self._hk_addr, time_accel=self._time_accel
        )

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

    def on_stop(self) -> None:
        self._sink_stop.set()
        if self._sink_thread is not None:
            self._sink_thread.join(timeout=2.0)
        if self._sink is not None:
            self._sink.close()


def main() -> int:
    return SimFc().run()


if __name__ == "__main__":
    raise SystemExit(main())
