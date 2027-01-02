"""Harness for data-plane integration tests: real oe-sim-fc, oe-sim-fpga and adapters as
processes over real shm rings, UDP and UDS, with the FrameSink standing in for the L0
writer. Linux only (POSIX shm + SOCK_SEQPACKET); needs `make build` and `make scenes`.
"""
from __future__ import annotations

import hashlib
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import cbor2

from orbitedge.common.config import build_service_config, deep_merge, repo_root
from orbitedge.common.hk import HkSink
from orbitedge.tools.scenegen.oescene import iter_blocks, read_header

ROOT = repo_root()
BIN_DIR = Path(os.environ.get("OE_BIN_DIR", ROOT / "build" / "bin"))
SCENES = ROOT / "scenes"
BINARIES = ("oe-sim-fpga", "oe-adapter-sar", "oe-adapter-msi")


def missing_prereqs(scenes: tuple[str, ...]) -> str | None:
    if sys.platform != "linux":
        return "needs Linux (POSIX shm rings + SOCK_SEQPACKET)"
    for b in BINARIES:
        if not (BIN_DIR / b).exists():
            return f"{BIN_DIR / b} not built (run `make build`)"
    for s in scenes:
        if not (SCENES / f"{s}.oescene").exists():
            return f"scene {s} not generated (run `make scenes`)"
    return None


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return int(port)


def scene_blocks(name: str) -> list[dict[str, Any]]:
    """Scene block headers + payload hashes (the test's reference; truth not needed)."""
    out = []
    with open(SCENES / f"{name}.oescene", "rb") as fh:
        read_header(fh)
        for h, payload in iter_blocks(fh, verify_crc=False):
            out.append({"kind": h.kind, "t_rel_ns": h.fpga_time_ns, "lines": h.lines,
                        "samples_or_px": h.samples_or_px, "bands": h.bands,
                        "flags": h.flags, "first_line_index": h.first_line_index,
                        "payload_len": h.payload_len,
                        "sha256": hashlib.sha256(payload).hexdigest()})
    return out


class HkCollector:
    def __init__(self) -> None:
        self.sink = HkSink("127.0.0.1:0")
        self.addr = f"127.0.0.1:{self.sink.port}"
        self.latest: dict[str, dict[str, Any]] = {}
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._loop, daemon=True)
        self._t.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            f = self.sink.recv(timeout=0.2)
            if f is not None:
                self.latest[f["component"]] = f

    def fields(self, component: str) -> dict[str, Any]:
        return dict(self.latest.get(component, {}).get("fields", {}))

    def close(self) -> None:
        self._stop.set()
        self._t.join(timeout=2)
        self.sink.close()


class Chain:
    """Start FC + FPGA + both adapters with an isolated config (ports, shm, sockets)."""

    def __init__(self, tmp: Path, overrides: dict[str, Any] | None = None) -> None:
        self.tmp = tmp
        self.run_dir = tmp / "run"
        self.run_dir.mkdir(parents=True, exist_ok=True)
        tag = f"t{os.getpid()}_{int(time.time() * 1000) % 100000}_"
        ports = {n: free_port() for n in ("fc", "fpga", "sar", "msi", "stored", "sup",
                                          "pipe", "dl", "fc_ctrl", "fpga_ctrl", "fc_rx",
                                          "fc_dl", "fc_link", "link", "link_on", "link_gr",
                                          "link_ctrl", "gw")}
        ep = lambda k: f"127.0.0.1:{ports[k]}"  # noqa: E731
        base = {
            "scenes_dir": str(SCENES),
            "run_dir": str(self.run_dir),
            "rings": {"shm_prefix": f"/oe_ring_{tag}"},
            "fc": {"ctrl_addr": ep("fc_ctrl"), "rx_addr": ep("fc_rx"),
                   "dl_rx_addr": ep("fc_dl"), "link_rx_addr": ep("fc_link"), "endpoints": {
                "oe-sim-fpga": ep("fpga"), "oe-adapter-sar": ep("sar"),
                "oe-adapter-msi": ep("msi"), "oe-stored": ep("stored"),
                "oe-supervisor": ep("sup"), "oe-pipeline": ep("pipe"),
                "oe-downlink": ep("dl"), "oe-sim-link": ep("link")}},
            "link": {"onboard_rx": ep("link_on"), "ground_rx": ep("link_gr"),
                     "ctrl_addr": ep("link_ctrl"), "gw_addr": ep("gw")},
            "cmd_auth": {"hmac_key": str(tmp / "keys" / "cmd_hmac.key")},
            "downlink": {"state_path": str(tmp / "downlink" / "state.cbor")},
            "ground": {"catalogue_dir": str(tmp / "ground" / "catalogue"),
                       "work_dir": str(tmp / "ground" / "incoming")},
            "sim_fpga": {"ctrl_addr": ep("fpga_ctrl")},
        }
        self.overrides = deep_merge(base, overrides or {})
        self.fc_ctrl = ep("fc_ctrl")
        self.fpga_ctrl = ep("fpga_ctrl")
        self.link_ctrl = ep("link_ctrl")
        self.hk = HkCollector()
        self.procs: dict[str, subprocess.Popen[bytes]] = {}
        self.cmds: dict[str, list[str]] = {}
        self.logs: dict[str, Path] = {}

    def config(self, name: str) -> dict[str, Any]:
        return deep_merge(build_service_config(name, "dev"), self.overrides)

    @property
    def rate_scale(self) -> float:
        return float(self.config("oe-sim-fc")["rate_scale"])

    def _spawn(self, name: str, cmd: list[str]) -> None:
        env = dict(os.environ)
        env.update({"OE_COMPONENT": name, "OE_HK_ADDR": self.hk.addr, "OE_HK_PERIOD_MS": "200",
                    "OE_CONFIG_JSON": json.dumps(self.config(name)), "PYTHONUNBUFFERED": "1",
                    # the FC's own HK sink must not take the test collector's frames
                    "OE_HK_SINK_ADDR": f"127.0.0.1:{free_port()}"})
        self.cmds[name] = cmd
        n = sum(1 for p in self.tmp.glob(f"{name}*.log"))
        log = self.tmp / (f"{name}.log" if n == 0 else f"{name}.{n}.log")  # keep earlier runs
        self.logs[name] = log
        self.procs[name] = subprocess.Popen(cmd, env=env, stdout=open(log, "wb"),  # noqa: SIM115
                                            stderr=subprocess.STDOUT)

    def start(self) -> Chain:
        self._spawn("oe-sim-fc", [sys.executable, "-m", "orbitedge.sim.fc"])
        self._spawn("oe-sim-fpga", [str(BIN_DIR / "oe-sim-fpga")])
        self._spawn("oe-adapter-sar", [str(BIN_DIR / "oe-adapter-sar")])
        self._spawn("oe-adapter-msi", [str(BIN_DIR / "oe-adapter-msi")])
        self.wait_for(self._ready, 20, "chain ready (rings attached, TIME received)")
        return self

    def _ready(self) -> bool:
        for name, p in self.procs.items():
            if p.poll() is not None:
                raise RuntimeError(f"{name} exited early rc={p.returncode}:\n{self.log_text(name)}")
        a = self.hk.fields("oe-adapter-sar")
        b = self.hk.fields("oe-adapter-msi")
        f = self.hk.fields("oe-sim-fpga")
        return bool(a.get("ring_attached") and b.get("ring_attached") and a.get("time_valid")
                    and b.get("time_valid") and f.get("time_valid"))

    def kill9(self, name: str) -> None:
        """SIGKILL one process (a crash: no cleanup, rings and sockets left as they are)."""
        p = self.procs[name]
        p.kill()
        p.wait(timeout=5)

    def respawn(self, name: str) -> None:
        """Start a killed process again with the same command and config (the supervisor's
        restart, without its back-off). Its log goes to a new file; events() reads that."""
        assert self.procs[name].poll() is not None, f"{name} is still running"
        self._spawn(name, self.cmds[name])

    def wait_for(self, pred: Any, timeout: float, what: str) -> None:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if pred():
                return
            time.sleep(0.05)
        raise TimeoutError(f"timed out waiting for {what}")

    def ctrl(self, addr: str, msg: dict[str, Any], timeout: float = 5.0) -> dict[str, Any]:
        host, port = addr.rsplit(":", 1)
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(timeout)
        try:
            s.sendto(cbor2.dumps(msg), (host, int(port)))
            data, _ = s.recvfrom(65535)
        finally:
            s.close()
        reply: dict[str, Any] = cbor2.loads(data)
        return reply

    def acquire(self, scene: str) -> dict[str, Any]:
        r = self.ctrl(self.fc_ctrl, {"t": "SIM_ACQUIRE", "scene": scene})
        assert r.get("t") == "SIM_ACQUIRE_OK", r
        return r

    def log_text(self, name: str) -> str:
        p = self.logs.get(name)
        return p.read_text(errors="replace") if p and p.exists() else ""

    def events(self, name: str, event: str) -> list[dict[str, Any]]:
        out = []
        for line in self.log_text(name).splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if rec.get("event") == event:
                out.append(rec)
        return out

    def stop(self, timeout: float = 10.0) -> dict[str, int | None]:
        """SIGTERM everything; return exit codes (None = had to be killed: a hang)."""
        for p in self.procs.values():
            if p.poll() is None:
                p.send_signal(signal.SIGTERM)
        codes: dict[str, int | None] = {}
        end = time.monotonic() + timeout
        for name, p in self.procs.items():
            try:
                codes[name] = p.wait(timeout=max(0.1, end - time.monotonic()))
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
                codes[name] = None
        self.hk.close()
        return codes
