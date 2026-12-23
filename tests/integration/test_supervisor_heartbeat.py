"""Integration: the supervisor launches a service from config and it heartbeats.

Runs the real `oe-supervisor` as a subprocess against a temp config that starts one
dummy service, and asserts both the dummy and the supervisor send HK to our sink.
On POSIX we also assert a clean (code 0) shutdown on SIGTERM.
"""
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import yaml

import orbitedge
from orbitedge.common.hk import HkSink

PY_SRC = str(Path(orbitedge.__file__).resolve().parent.parent)

DUMMY_SNIPPET = (
    "import os;"
    "from orbitedge.common.service import Service;"
    "Service(os.environ['OE_COMPONENT']).run()"
)


REPO_SERVICES = Path(__file__).resolve().parents[2] / "config" / "services"


def _free_udp() -> str:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        return f"127.0.0.1:{s.getsockname()[1]}"


def _write_config(cfg_dir: Path) -> None:
    """The repo's common.yaml and supervisor.yaml, with one dummy child and free ports for
    the supervisor's own sockets (FC inbound, control port)."""
    services = cfg_dir / "services"
    services.mkdir(parents=True)
    common = yaml.safe_load((REPO_SERVICES / "common.yaml").read_text(encoding="utf-8"))
    common["fc"]["endpoints"]["oe-supervisor"] = _free_udp()
    common["ground_net"]["supervisor_ctrl"] = _free_udp()
    common["run_dir"] = str(cfg_dir / "run")
    (services / "common.yaml").write_text(yaml.safe_dump(common), encoding="utf-8")
    sup = yaml.safe_load((REPO_SERVICES / "supervisor.yaml").read_text(encoding="utf-8"))
    sup.pop("profiles", None)
    sup.update({"hk_addr": "127.0.0.1:1",      # overridden by OE_HK_ADDR
                "startup_stagger_ms": 50,
                "services": [{"name": "oe-dummy", "cmd": ["python", "-c", DUMMY_SNIPPET]}]})
    (services / "supervisor.yaml").write_text(yaml.safe_dump(sup), encoding="utf-8")


def test_supervisor_launches_and_heartbeats(tmp_path):
    sink = HkSink("127.0.0.1:0")
    hk_addr = f"127.0.0.1:{sink.port}"
    _write_config(tmp_path)

    env = dict(os.environ)
    env["OE_CONFIG_DIR"] = str(tmp_path)
    env["OE_HK_ADDR"] = hk_addr
    env["OE_PROFILE"] = "dev"
    env["OE_HK_PERIOD_MS"] = "200"
    env["PYTHONPATH"] = PY_SRC + os.pathsep + env.get("PYTHONPATH", "")

    proc = subprocess.Popen([sys.executable, "-m", "orbitedge.supervisor"], env=env)
    try:
        seen: set[str] = set()
        deadline = time.time() + 10.0
        while time.time() < deadline and not {"oe-supervisor", "oe-dummy"} <= seen:
            frame = sink.recv(timeout=1.0)
            if frame is not None:
                seen.add(frame["component"])
        assert "oe-dummy" in seen, f"dummy never heartbeat; saw {seen}"
        assert "oe-supervisor" in seen, f"supervisor never heartbeat; saw {seen}"
    finally:
        proc.terminate()
        rc = proc.wait(timeout=15)
        sink.close()

    if os.name == "posix":
        # SIGTERM triggers the clean-shutdown path (children reaped, exit 0).
        assert rc == 0, f"supervisor did not exit cleanly: rc={rc}"
