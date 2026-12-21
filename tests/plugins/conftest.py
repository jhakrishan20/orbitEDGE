"""Plugin acceptance (BRIEF §8): one real run of the whole chain over the four scenes.

The module fixture acquires every scene through oe-sim-fc -> oe-sim-fpga -> adapters ->
oe-stored, lets oe-pipeline run both DAGs with the real plugins, then reads back every
product through the store API. The acceptance tests compare those products with the
scene truth (tests may read truth; onboard code never does).
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import cbor2
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "integration"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "plugins"))

from m5_harness import SCENES, M5Chain, m5_prereq  # noqa: E402

from orbitedge.sdk import arrays  # noqa: E402

_why = m5_prereq()


@pytest.fixture(scope="session")
def m5_run(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    if _why:
        pytest.skip(_why)
    tmp = tmp_path_factory.mktemp("m5")
    m = M5Chain(tmp).start()
    out: dict[str, Any] = {"scenes": {}, "tmp": tmp}
    try:
        acqs = {s: m.acquire(s) for s in SCENES}
        out["pipeline_hk"] = m.wait_runs(len(SCENES), timeout=600)
        with m.client() as c:
            for scene, acq in acqs.items():
                rows = c.query(acq_id=acq)
                prods: dict[str, Any] = {"acq_id": acq, "rows": rows, "data": {}, "manifests": {}}
                for r in rows:
                    t = r["type"]
                    if r["level"] in ("L0", "CAL"):
                        continue
                    manifest, data = c.read_product(int(r["product_id"]))
                    prods["manifests"][t] = manifest
                    if t in ("msi.l1.toa", "sar.l1.quicklook", "mask.cloud"):
                        arr, meta = arrays.decode(data)
                        prods["data"][t] = (arr.copy(), meta)
                    elif t in ("det.ships", "alert.ship", "log.pipeline.step_failed"):
                        prods["data"][t] = cbor2.loads(data)
                    else:
                        prods["data"][t] = data
                out["scenes"][scene] = prods
            out["usage"] = c.usage()
    finally:
        out["codes"] = m.stop()
        out["logs"] = {n: m.ch.log_text(n) for n in m.ch.logs}
    out["fsck"] = m.fsck()
    return out
