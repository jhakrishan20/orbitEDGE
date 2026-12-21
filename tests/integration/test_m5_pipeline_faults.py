"""M5 gate: a plugin crash and a timeout each leave no staging residue and show as failed
steps (plus a raised error, a blown memory limit and a missing input).

Real oe-stored + real oe-pipeline with test DAGs over fixture plugins
(tests/plugins/fixtures). Each DAG is triggered by committing a product of its trigger
type; the failing step stages a product first, so the test can see that the store aborts
it when the dead step's connection closes.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import cbor2
import pytest
from chain import HkCollector, free_port
from store_harness import StoreProc, store_prereq

from orbitedge.common.config import build_service_config, deep_merge, repo_root

ROOT = repo_root()
pytestmark = pytest.mark.skipif(bool(store_prereq()), reason=store_prereq() or "")

# name -> (steps, expected failing step, reason substring)
DAGS: dict[str, tuple[list[dict[str, Any]], str, str]] = {
    "crash": ([{"id": "first", "plugin": "t_ok", "inputs": ["trigger"], "timeout_s": 30},
               {"id": "bad", "plugin": "t_crash", "inputs": ["first"], "timeout_s": 30},
               {"id": "after", "plugin": "t_ok", "inputs": ["bad"], "timeout_s": 30}],
              "bad", "crashed: signal 9"),
    "hang": ([{"id": "bad", "plugin": "t_hang", "inputs": ["trigger"], "timeout_s": 3},
              {"id": "after", "plugin": "t_ok", "inputs": ["bad"], "timeout_s": 30}],
             "bad", "timeout after 3 s"),
    "raise": ([{"id": "bad", "plugin": "t_raise", "inputs": ["trigger"], "timeout_s": 30},
               {"id": "after", "plugin": "t_ok", "inputs": ["bad"], "timeout_s": 30}],
              "bad", "RuntimeError: deliberate plugin failure"),
    "mem": ([{"id": "bad", "plugin": "t_mem", "inputs": ["trigger"], "timeout_s": 30},
             {"id": "after", "plugin": "t_ok", "inputs": ["bad"], "timeout_s": 30}],
            "bad", "MemoryError"),
    "needs": ([{"id": "bad", "plugin": "t_needs", "inputs": ["trigger"], "timeout_s": 30},
               {"id": "after", "plugin": "t_ok", "inputs": ["bad"], "timeout_s": 30}],
              "bad", "inputs ['test.never'] not found"),
}


def _write_dags(d: Path) -> None:
    d.mkdir(parents=True)
    for name, (steps, _bad, _why) in DAGS.items():
        doc = {"name": f"t_{name}", "trigger": {"event": "committed",
                                                "type": f"test.trigger.{name}"},
               "steps": steps}
        (d / f"t_{name}.yaml").write_text(json.dumps(doc))  # JSON is valid YAML


def _commit(c: Any, type_: str, acq: int) -> int:
    data = type_.encode()
    h, fd = c.begin_product(type_, "DERIVED", acq)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    return int(c.commit(h, hashlib.sha256(data).digest(), {"time": {"start_ns": 1,
                                                                     "end_ns": 2}}))


def test_failed_steps_leave_no_staging_residue(tmp_path: Path) -> None:
    store = StoreProc(tmp_path)
    store.start()
    _write_dags(tmp_path / "pipelines")
    cfg = deep_merge(build_service_config("oe-pipeline", "dev"), {
        "run_dir": str(store.run_dir),
        "fc": {"endpoints": {"oe-pipeline": f"127.0.0.1:{free_port()}"}},
        "pipeline": {"pipelines_dir": str(tmp_path / "pipelines"),
                     "plugin_dirs": [str(ROOT / "plugins"),
                                     str(ROOT / "tests" / "plugins" / "fixtures")],
                     "live_plugins": [], "requires_wait_s": 2.0, "max_parallel_runs": 2}})
    hk = HkCollector()
    log = tmp_path / "oe-pipeline.log"
    env = dict(os.environ, OE_COMPONENT="oe-pipeline", OE_CONFIG_JSON=json.dumps(cfg),
               OE_HK_ADDR=hk.addr, OE_HK_PERIOD_MS="200", PYTHONUNBUFFERED="1")
    pipe = subprocess.Popen([sys.executable, "-m", "orbitedge.pipeline"], env=env,
                            stdout=open(log, "wb"), stderr=subprocess.STDOUT)  # noqa: SIM115
    try:
        end = time.monotonic() + 30
        while not hk.fields("oe-pipeline").get("store_connected"):
            assert pipe.poll() is None, log.read_text()
            assert time.monotonic() < end, "pipeline never connected"
            time.sleep(0.05)
        acqs = {name: (1 << 48) | (0x5000 + i) for i, name in enumerate(DAGS)}
        with store.client("pipeline") as c:
            for name, acq in acqs.items():
                _commit(c, f"test.trigger.{name}", acq)
        end = time.monotonic() + 90
        while True:
            f = hk.fields("oe-pipeline")
            if f.get("runs_failed", 0) + f.get("runs_completed", 0) >= len(DAGS) \
                    and f.get("running") == 0:
                break
            assert time.monotonic() < end, f"runs not finished: {f}\n{log.read_text()[-3000:]}"
            time.sleep(0.1)

        assert f["runs_failed"] == len(DAGS) and f["runs_completed"] == 0, f
        assert f["steps_failed"] == len(DAGS), f
        assert f["steps_skipped"] == len(DAGS), f            # every "after" step
        # No staging residue: nothing on disk in staging/, nothing staged in the store.
        assert sorted(os.listdir(store.root / "staging")) == []
        with store.client("console_ro") as c:
            assert c.usage()["products"] > 0
            for name, acq in acqs.items():
                rows = c.query(acq_id=acq)
                types = sorted(r["type"] for r in rows)
                _steps, bad, why = DAGS[name]
                assert "test.partial" not in types, (name, types)   # aborted, not committed
                logs = [r for r in rows if r["type"] == "log.pipeline.step_failed"]
                assert len(logs) == 1, (name, types)
                assert logs[0]["level"] == "LOG" and logs[0]["retention_class"] == "R0"
                manifest, data = c.read_product(int(logs[0]["product_id"]))
                rec = cbor2.loads(data)
                assert rec["step"] == bad and why in rec["reason"], (name, rec)
                assert manifest["extra"]["reason"] == rec["reason"]
                # Steps after the failure did not run.
                assert types.count("test.ok") == (1 if name == "crash" else 0), (name, types)
        events = [json.loads(x) for x in log.read_text().splitlines() if x.startswith("{")]
        failed = [e for e in events if e.get("event") == "step_failed"]
        assert len(failed) == len(DAGS)
        assert all(e.get("code") == "OE-PIPE-STEP-FAIL" for e in failed)
    finally:
        pipe.terminate()
        code = pipe.wait(timeout=30)
        hk.close()
        store_code = store.stop()
    assert code == 0, log.read_text()[-3000:]
    assert store_code == 0
