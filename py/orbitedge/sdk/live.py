"""Live-plugin context (BRIEF §6.3, §6.9): plugins that subscribe to adapter frames.

A live plugin's `run_live(ctx, emit)` connects to adapter subscriber sockets under
`ctx.run_dir`, handles frames until `ctx.stopping`, and calls `emit(stats)` (about once a
second) with a map that oe-pipeline folds into its HK.
"""
from __future__ import annotations

import signal
import threading
from pathlib import Path
from typing import Any

from orbitedge.common.log import Logger


class LiveContext:
    def __init__(self, job: dict[str, Any], log: Logger) -> None:
        self.job = job
        self.config: dict[str, Any] = dict(job.get("config", {}))
        self.run_dir = Path(job["run_dir"])
        self.plugin_name = str(job["plugin"])
        self.log = log
        self._stop = threading.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: self._stop.set())

    @property
    def stopping(self) -> bool:
        return self._stop.is_set()

    def wait(self, seconds: float) -> bool:
        """Sleep up to `seconds` unless asked to stop; True if stopping."""
        return self._stop.wait(seconds)
