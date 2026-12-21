"""One plugin step in its own process (started by oe-pipeline; BRIEF §6.9).

    python -m orbitedge.pipeline.runner        (job: CBOR on stdin)

The job names the plugin entry, its config, the input product ids and the limits. The
runner applies the memory limit to itself first (RLIMIT_AS, before NumPy/CuPy load),
connects to the store as `plugin`, builds the SDK Context and calls `run(ctx)`. The
result (outputs, lifecycle requests, metrics, or the error) goes back as one CBOR map on
the file descriptor named by OE_RESULT_FD. Log lines go to stdout like any component.

Live plugins (kind: live) get `run_live(ctx, emit)` instead and stream stats maps back,
one CBOR map per emit, length-prefixed (u32 LE), until oe-pipeline stops them.

If the process dies (crash, kill, timeout), its store connection closes and the store
aborts whatever it had staged, so a failed step leaves no staging residue.
"""
from __future__ import annotations

import importlib
import os
import resource
import struct
import sys
import time
import traceback
from typing import Any

import cbor2


def _set_limits(job: dict[str, Any]) -> None:
    mem_mb = int(job.get("mem_mb") or 0)
    if mem_mb > 0 and job.get("rlimit_as", True):
        lim = mem_mb << 20
        resource.setrlimit(resource.RLIMIT_AS, (lim, lim))
    threads = str(int(job.get("cpu_threads") or 1))
    for var in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ[var] = threads


def _load_entry(job: dict[str, Any], attr_default: str) -> Any:
    plugin_root = str(job["plugin_root"])  # the directory holding the plugin package
    if plugin_root not in sys.path:
        sys.path.insert(0, plugin_root)
    mod_name, _, attr = str(job["entry"]).partition(":")
    mod = importlib.import_module(mod_name)
    return getattr(mod, attr or attr_default)


def main() -> int:
    job = cbor2.loads(sys.stdin.buffer.read())
    _set_limits(job)
    result_fd = int(os.environ["OE_RESULT_FD"])
    result = os.fdopen(result_fd, "wb", buffering=0)

    # Heavy imports only after the limit is in place.
    from orbitedge.common.log import Logger
    from orbitedge.sdk import gpu
    from orbitedge.sdk.plugin import Context
    from orbitedge.sdk.store_client import StoreClient

    log = Logger(f"oe-pipeline/{job['plugin']}")
    t0 = time.monotonic()
    out: dict[str, Any] = {"ok": False}
    ctx = None
    try:
        backend = gpu.select(job.get("gpu_mode"))
        if job.get("kind") == "live":
            from orbitedge.sdk.live import LiveContext

            live = LiveContext(job, log)

            def emit(stats: dict[str, Any]) -> None:
                b = cbor2.dumps(stats)
                result.write(struct.pack("<I", len(b)) + b)

            _load_entry(job, "run_live")(live, emit)
            return 0
        with StoreClient(job["run_dir"], "plugin", connect_timeout=10.0) as client:
            ctx = Context(client, job, backend, log)
            _load_entry(job, "run")(ctx)
            ctx.close()
            out = {"ok": True, "outputs": ctx.outputs, "requests": ctx.requests,
                   "metrics": ctx.metrics, "backend": backend.name}
    except Exception as e:  # noqa: BLE001 — every failure is reported, not raised
        out = {"ok": False, "error": f"{type(e).__name__}: {e}",
               "traceback": traceback.format_exc()[-4000:],
               "outputs": ctx.outputs if ctx else []}
        log.error("plugin_failed", error=out["error"], code="OE-PIPE-STEP-FAIL")
    out.setdefault("metrics", {})
    out["metrics"]["wall_s"] = round(time.monotonic() - t0, 3)
    out["metrics"]["maxrss_mb"] = round(
        resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1)
    result.write(cbor2.dumps(out))
    result.close()
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
