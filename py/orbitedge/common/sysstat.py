"""System health from /proc and /sys (M8): RAM, CPU load, temperatures, root FS free.

Same numbers on the Jetson and in dev (thermal zones exist only where the kernel has
them: on the AGX Orin cpu-thermal, gpu-thermal, soc*, tj-thermal). Used in the supervisor's
HK (`sys`, carried in HK_FRAMEs) and by oe-bench when tegrastats is absent.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any


class SysStat:
    def __init__(self, thermal_root: str = "/sys/class/thermal") -> None:
        self._thermal = Path(thermal_root)
        self._last_cpu: list[int] = []

    def sample(self) -> dict[str, Any]:
        out: dict[str, Any] = {"temps": {}}
        try:
            mem = dict(ln.split(":", 1) for ln in Path("/proc/meminfo").read_text().splitlines())
            total = int(mem["MemTotal"].split()[0]) // 1024
            avail = int(mem["MemAvailable"].split()[0]) // 1024
            out["ram_used_mb"], out["ram_total_mb"] = total - avail, total
        except (OSError, KeyError, ValueError):
            pass
        try:
            cpu = [int(x) for x in Path("/proc/stat").read_text().split("\n")[0].split()[1:]]
            if self._last_cpu and len(cpu) == len(self._last_cpu):
                d = [a - b for a, b in zip(cpu, self._last_cpu, strict=True)]
                idle = d[3] + (d[4] if len(d) > 4 else 0)
                out["cpu_pct"] = round(100.0 * (sum(d) - idle) / max(1, sum(d)), 1)
            self._last_cpu = cpu
            out["load1"] = round(os.getloadavg()[0], 2)
        except (OSError, ValueError, AttributeError):
            pass
        for z in sorted(self._thermal.glob("thermal_zone*")):
            try:
                name = (z / "type").read_text().strip().lower().replace("-thermal", "")
                out["temps"][name] = round(int((z / "temp").read_text()) / 1000.0, 1)
            except (OSError, ValueError):
                continue
        return out
