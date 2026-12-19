"""Integration: the supervisor launches a service from config and it heartbeats.

Runs the real `oe-supervisor` as a subprocess against a temp config that starts one
dummy service, and asserts both the dummy and the supervisor send HK to our sink.
On POSIX we also assert a clean (code 0) shutdown on SIGTERM.
"""
import os
import subprocess
import sys
import time
from pathlib import Path

import orbitedge
from orbitedge.common.hk import HkSink

PY_SRC = str(Path(orbitedge.__file__).resolve().parent.parent)

DUMMY_SNIPPET = (
    "import os;"
    "from orbitedge.common.service import Service;"
    "Service(os.environ['OE_COMPONENT']).run()"
)


def _write_config(cfg_dir: Path) -> None:
    services = cfg_dir / "services"
    services.mkdir(parents=True)
    (services / "supervisor.yaml").write_text(
        "hk_addr: \"127.0.0.1:1\"\n"      # overridden by OE_HK_ADDR
        "bin_dir: \"build/bin\"\n"
        "startup_stagger_ms: 50\n"
        "services:\n"
        f"  - {{name: oe-dummy, cmd: [\"python\", \"-c\", \"{DUMMY_SNIPPET}\"]}}\n",
        encoding="utf-8",
    )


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
