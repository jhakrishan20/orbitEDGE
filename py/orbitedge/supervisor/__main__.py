"""oe-supervisor — launches and watches the service set from config (BRIEF §5.1).

M0 scope: start every enabled service as a subprocess, pass it OE_COMPONENT and
OE_HK_ADDR, stream its stdout through, watch for unexpected exits (logged), and shut
the whole set down cleanly on SIGTERM/SIGINT. Restart back-off and the mode manager
are M7 — this build logs child deaths but does not yet restart them.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from typing import Any

from orbitedge.common.config import build_service_config, load_service_config
from orbitedge.common.service import Service


def _resolve_tokens(cmd: list[str], variables: dict[str, str]) -> list[str]:
    out = []
    for tok in cmd:
        for key, val in variables.items():
            tok = tok.replace("${" + key + "}", val)
        # Route "python"/"python3" to the interpreter running the supervisor (venv-safe).
        if tok in ("python", "python3"):
            tok = sys.executable
        out.append(tok)
    return out


class Supervisor(Service):
    def __init__(self) -> None:
        super().__init__(os.environ.get("OE_COMPONENT", "oe-supervisor"))
        self.mode = "IDLE"
        self._profile = os.environ.get("OE_PROFILE", "dev")
        self._cfg: dict[str, Any] = load_service_config("supervisor", self._profile)

        self._hk_addr = os.environ.get("OE_HK_ADDR", self._cfg.get("hk_addr", "127.0.0.1:52001"))
        self._bin_dir = os.environ.get("OE_BIN_DIR", self._cfg.get("bin_dir", "build/bin"))
        self._stagger_s = float(self._cfg.get("startup_stagger_ms", 300)) / 1000.0
        self._children: list[tuple[str, subprocess.Popen[bytes]]] = []

    def on_start(self) -> None:
        variables = {"bin_dir": self._bin_dir, "hk_addr": self._hk_addr}
        for svc in self._cfg.get("services", []):
            if not svc.get("enabled", True):
                self.log.info("service_disabled", name=svc.get("name"))
                continue
            name = svc["name"]
            cmd = _resolve_tokens(list(svc["cmd"]), variables)
            child_env = dict(os.environ)
            child_env["OE_COMPONENT"] = name
            child_env["OE_HK_ADDR"] = self._hk_addr
            child_env["OE_PROFILE"] = self._profile
            # Merged common + service config, profile applied (C++ services read only this).
            child_env["OE_CONFIG_JSON"] = json.dumps(
                build_service_config(name, self._profile), separators=(",", ":"))
            try:
                proc = subprocess.Popen(cmd, env=child_env)
            except FileNotFoundError:
                self.log.error("child_start_failed", name=name, cmd=cmd,
                               reason="executable not found (built?)")
                continue
            self._children.append((name, proc))
            self.log.info("child_started", name=name, pid=proc.pid, cmd=cmd)
            if self._stagger_s:
                time.sleep(self._stagger_s)

    def on_tick(self, heartbeat: int) -> None:
        for name, proc in self._children:
            rc = proc.poll()
            if rc is not None and not getattr(proc, "_oe_reported", False):
                proc._oe_reported = True  # type: ignore[attr-defined]
                self.log.error("child_exited", name=name, pid=proc.pid, returncode=rc)

    def on_stop(self) -> None:
        self.log.info("shutdown_begin", children=len(self._children))
        for _name, proc in self._children:
            if proc.poll() is None:
                proc.terminate()
        for name, proc in self._children:
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                self.log.warn("child_kill", name=name, pid=proc.pid)
                proc.kill()
                proc.wait(timeout=2.0)
        self.log.info("shutdown_done")


def main() -> int:
    return Supervisor().run()


if __name__ == "__main__":
    raise SystemExit(main())
