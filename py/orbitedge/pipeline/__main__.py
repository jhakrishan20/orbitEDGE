"""oe-pipeline — the pipeline runtime (BRIEF §5.1, §6.9).

* Loads the plugin manifests (plugins/*/plugin.yaml) and the DAGs (config/pipelines/*.yaml).
* Subscribes to the store's `committed` events. A committed product whose type is a
  pipeline's trigger starts a run of that pipeline for the product's acquisition.
* A run first waits until every `requires` parent of the trigger exists, then runs the
  steps in order. Each step is a separate subprocess (orbitedge.pipeline.runner) with a
  timeout, a memory limit and, for GPU plugins, a semaphore (one at a time). A step's
  inputs are the products of the steps it names; inputs its plugin declares but the DAG
  does not produce (e.g. the SAR CAL replica) are looked up in the same acquisition,
  waiting on `committed` events up to `requires_wait_s`.
* A failed step (error, crash, timeout, missing input) is recorded as a LOG product; the
  steps after it are skipped. The dead step's staged products are aborted by the store
  when its connection closes, so nothing is left in staging.
* Lifecycle requests from a successful step (tag the acquisition, set current
  priorities) are applied here with the pipeline role.
* Live plugins (kind: live, e.g. live_stats) run as long-lived subprocesses that stream
  stats into this service's HK; they are restarted with back-off if they die.
"""
from __future__ import annotations

import hashlib
import os
import signal
import struct
import subprocess
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import cbor2

from orbitedge.common.config import deep_merge, get_service_config, repo_root
from orbitedge.common.fc import FcListener, TimeModel
from orbitedge.common.service import Service
from orbitedge.contracts import ids
from orbitedge.pipeline.spec import Pipeline, Plugin, Step, load_pipelines, load_plugins
from orbitedge.sdk.store_client import StoreClient, StoreError

DEFAULT_COMPONENT = "oe-pipeline"


def _path(p: str) -> Path:
    q = Path(p)
    return q if q.is_absolute() else repo_root() / q


@dataclass
class StepResult:
    ok: bool
    reason: str = ""
    outputs: list[dict[str, Any]] = field(default_factory=list)
    requests: dict[str, list[Any]] = field(default_factory=dict)
    metrics: dict[str, Any] = field(default_factory=dict)
    exit_code: int | None = None
    stderr_tail: str = ""


class LivePlugin:
    """A supervised long-lived live-plugin subprocess streaming stats maps."""

    def __init__(self, svc: PipelineService, plugin: Plugin) -> None:
        self.svc = svc
        self.plugin = plugin
        self.proc: subprocess.Popen[bytes] | None = None
        self.stats: dict[str, Any] = {}
        self.restarts = 0
        self.next_start = 0.0
        self._reader: threading.Thread | None = None

    def poll(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            return
        if self.proc is not None:
            self.svc.log.warn("live_plugin_exited", plugin=self.plugin.name,
                              exit_code=self.proc.returncode, restarts=self.restarts,
                              code="OE-PIPE-LIVE")
            self.proc = None
            self.restarts += 1
            self.next_start = time.monotonic() + min(30.0, 0.5 * 2 ** min(self.restarts, 6))
        if time.monotonic() >= self.next_start and not self.svc.stopping:
            self._start()

    def _start(self) -> None:
        job = self.svc.job_for(self.plugin, acq_id=0, inputs=[])
        job["kind"] = "live"
        # The adapters pass the ring fds and the plugin maps them read-only: shared pages that
        # are not the plugin's memory, but RLIMIT_AS counts them. Add them to the budget so
        # mem_mb keeps meaning the plugin's own memory at any rate_scale (M8: 650 MB of rings
        # at rate_scale 1.0 exceeded live_stats' 512 MB).
        job["mem_mb"] = int(job["mem_mb"]) + self.svc.ring_map_mb(self.plugin.inputs)
        r, w = os.pipe()
        self.proc = self.svc.spawn_runner(job, w, stderr=None)
        os.close(w)
        self._reader = threading.Thread(target=self._read, args=(r,), daemon=True)
        self._reader.start()
        self.svc.log.info("live_plugin_started", plugin=self.plugin.name, pid=self.proc.pid,
                          code="OE-PIPE-LIVE")

    def _read(self, fd: int) -> None:
        with os.fdopen(fd, "rb", buffering=0) as f:
            while True:
                head = f.read(4)
                if len(head) < 4:
                    return
                (n,) = struct.unpack("<I", head)
                body = f.read(n)
                if len(body) < n:
                    return
                self.stats = cbor2.loads(body)

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()


class PipelineService(Service):
    def __init__(self, component: str) -> None:
        super().__init__(component)
        cfg = get_service_config(component)
        pc = cfg["pipeline"]
        self.cfg = pc
        self.rings: dict[str, Any] = cfg.get("rings", {})
        self.run_dir = Path(cfg["run_dir"])
        self.plugins = load_plugins([_path(d) for d in pc["plugin_dirs"]])
        for name, over in (pc.get("plugin_config") or {}).items():
            if name not in self.plugins:
                raise ValueError(f"pipeline.plugin_config names unknown plugin {name}")
            self.plugins[name].config = deep_merge(self.plugins[name].config, over)
        self.pipelines = load_pipelines(_path(pc["pipelines_dir"]), self.plugins)
        self.live = [LivePlugin(self, self.plugins[n]) for n in pc.get("live_plugins", [])]
        self.gpu_mode = os.environ.get("OE_GPU", str(pc.get("gpu_mode", "off")))
        self.gpu_sem = threading.BoundedSemaphore(int(pc["gpu_concurrency"]))
        self.pool = ThreadPoolExecutor(max_workers=int(pc["max_parallel_runs"]),
                                       thread_name_prefix="run")
        self.time = TimeModel(int(cfg["mission_epoch_ns"]))
        ep = cfg.get("fc", {}).get("endpoints", {}).get(component)
        self.fc = FcListener(ep) if ep else None
        self.store: StoreClient | None = None
        self.next_connect = 0.0
        self.policy_version: int | None = None
        self.seen_triggers: set[int] = set()
        # acq_id -> runs queued or running; published in HK (`active_acqs`) so oe-downlink
        # keeps the acquisition's products out of a pass until processing is over.
        self.active: dict[int, int] = {}
        self.cv = threading.Condition()
        self.commit_seq = 0
        self.procs: set[subprocess.Popen[bytes]] = set()
        self.procs_lock = threading.Lock()
        self.counters = {"runs_started": 0, "runs_completed": 0, "runs_failed": 0,
                         "steps_ok": 0, "steps_failed": 0, "steps_skipped": 0,
                         "requests_failed": 0}
        self.running = 0
        self.last_latency_ms: float | None = None
        self.recent: deque[dict[str, Any]] = deque(maxlen=16)
        self.lock = threading.Lock()

    # --- service hooks ---
    def mission_time_ns(self) -> int | None:
        return self.time.mission_now()

    def on_start(self) -> None:
        self.log.info("pipeline_loaded", pipelines=[p.name for p in self.pipelines],
                      plugins=sorted(self.plugins), live=[lp.plugin.name for lp in self.live],
                      gpu_mode=self.gpu_mode)

    def on_poll(self, budget_s: float) -> None:
        end = time.monotonic() + budget_s
        while not self.stopping:
            self._fc_poll()
            for lp in self.live:
                lp.poll()
            remaining = end - time.monotonic()
            if remaining <= 0 or self.hk_pending:
                return
            if self.store is None:
                if time.monotonic() >= self.next_connect:
                    self._connect()
                if self.store is None:
                    self._stop.wait(min(remaining, 0.1))
                    continue
            assert self.store is not None
            try:
                ev = self.store.next_event(timeout=min(remaining, 0.1))
            except (ConnectionError, OSError) as e:
                self.log.warn("store_disconnected", error=str(e))
                self.store.close()
                self.store = None
                continue
            if ev is not None:
                self._on_event(ev)

    def on_stop(self) -> None:
        with self.cv:
            self.cv.notify_all()  # release runs waiting for inputs
        for lp in self.live:
            lp.stop()
        with self.procs_lock:
            for p in list(self.procs):
                self._kill(p)
        self.pool.shutdown(wait=True, cancel_futures=True)
        if self.store is not None:
            self.store.close()
        if self.fc is not None:
            self.fc.close()

    def hk_fields(self) -> dict[str, Any]:
        with self.lock:
            f: dict[str, Any] = dict(self.counters)
            f["running"] = self.running
            f["active_acqs"] = sorted(self.active)
            f["failed"] = self.counters["steps_failed"]
            f["last_latency_ms"] = self.last_latency_ms
            f["store_connected"] = self.store is not None
            f["live"] = {lp.plugin.name: {**lp.stats, "restarts": lp.restarts}
                         for lp in self.live}
        return f

    # --- store connection and events ---
    def _connect(self) -> None:
        try:
            self.store = StoreClient(self.run_dir, "pipeline")
            self.store.subscribe(["committed"])
            self.policy_version = int(self.store.usage().get("policy_version", 0))
            self.log.info("store_connected", policy_version=self.policy_version)
            self._catch_up()
        except (OSError, ConnectionError, StoreError) as e:
            if self.store is not None:
                self.store.close()
            self.store = None
            self.next_connect = time.monotonic() + float(self.cfg["store_retry_s"])
            self.log.info("store_unavailable", error=str(e))

    def _catch_up(self) -> None:
        """Queue trigger products committed while we were not subscribed (store restart,
        pipeline restart). Subscribed first, so nothing falls in between. A trigger counts as
        processed when some product of its acquisition derives from it (a step output or a
        failure LOG); the rest are queued like a live `committed` event."""
        assert self.store is not None
        for pl in self.pipelines:
            for prod in self.store.query(type=pl.trigger_type, limit=500):
                pid = int(prod["product_id"])
                if pid in self.seen_triggers or prod.get("state") in ("DELETED", "QUARANTINED"):
                    continue
                kids = [r for r in self.store.query(acq_id=int(prod["acq_id"]), limit=500)
                        if pid in (r.get("parents") or {}).get("derived_from", [])]
                if kids:
                    self.seen_triggers.add(pid)
                    continue
                self.log.info("run_catch_up", code="OE-PIPE-CATCHUP", pipeline=pl.name,
                              trigger=pid, acq_id=prod.get("acq_id"))
                self._on_event({"event": "committed", "product": prod})

    def _fc_poll(self) -> None:
        if self.fc is None:
            return
        for msg, _addr in self.fc.recv_all():
            if msg.get("t") == ids.FC_TIME:
                self.time.on_time(msg)

    def _on_event(self, ev: dict[str, Any]) -> None:
        if ev.get("event") != "committed":
            return
        prod = ev.get("product", {})
        with self.cv:
            self.commit_seq += 1
            self.cv.notify_all()
        pid = int(prod.get("product_id", 0))
        for pl in self.pipelines:
            if prod.get("type") == pl.trigger_type and pid not in self.seen_triggers:
                self.seen_triggers.add(pid)
                with self.lock:
                    self.counters["runs_started"] += 1
                    acq = int(prod.get("acq_id", 0))
                    self.active[acq] = self.active.get(acq, 0) + 1
                self.log.info("run_queued", pipeline=pl.name, trigger=pid,
                              acq_id=prod.get("acq_id"))
                self.pool.submit(self._run_guarded, pl, prod, time.monotonic())
                self.hk_now()

    def wait_commit(self, seen: int, timeout: float) -> int:
        """Block until another product is committed (or timeout); returns the counter."""
        with self.cv:
            self.cv.wait_for(lambda: self.commit_seq != seen or self.stopping, timeout)
            return self.commit_seq

    # --- runs ---
    def _run_guarded(self, pl: Pipeline, trigger: dict[str, Any], t_queued: float) -> None:
        with self.lock:
            self.running += 1
        try:
            ok = self._run(pl, trigger)
        except Exception as e:  # noqa: BLE001 — a runtime bug must not kill the service
            self.log.error("run_crashed", pipeline=pl.name, error=f"{type(e).__name__}: {e}",
                           code="OE-PIPE-CRASH")
            ok = False
        with self.lock:
            self.running -= 1
            self.counters["runs_completed" if ok else "runs_failed"] += 1
            acq = int(trigger.get("acq_id", 0))
            left = self.active.get(acq, 1) - 1
            if left > 0:
                self.active[acq] = left
            else:
                self.active.pop(acq, None)
            self.last_latency_ms = round((time.monotonic() - t_queued) * 1000.0, 1)
        self.hk_now()   # oe-downlink releases the acquisition on this, not a second later

    def _run(self, pl: Pipeline, trigger: dict[str, Any]) -> bool:
        acq = int(trigger["acq_id"])
        tid = int(trigger["product_id"])
        t0 = time.monotonic()
        with StoreClient(self.run_dir, "pipeline", connect_timeout=5.0) as client:
            manifest, _raw, fd = client.open(tid)
            os.close(fd)
            missing = self._wait_requires(client, manifest)
            if missing:
                self._fail(client, pl, Step("requires", "-", [], 0), acq, [tid],
                           StepResult(False, f"requires parents absent: {missing}"))
                return False
            produced: dict[str, list[dict[str, Any]]] = {"trigger": [trigger]}
            for i, step in enumerate(pl.steps):
                plugin = self.plugins[step.plugin]
                inputs = [p for ref in step.inputs for p in produced[ref]]
                extra, why = self._resolve_companions(client, plugin, acq, inputs)
                if why:
                    res = StepResult(False, why)
                    self.log.warn("step_failed", pipeline=pl.name, step=step.id,
                                  plugin=step.plugin, acq_id=acq, ok=False, reason=why,
                                  code="OE-PIPE-STEP-FAIL")
                else:
                    res = self._run_step(pl, step, plugin, acq, inputs + extra)
                if not res.ok and self.stopping:
                    self.log.warn("run_aborted", pipeline=pl.name, step=step.id, acq_id=acq,
                                  reason="shutdown", code="OE-PIPE-RUN")
                    return False
                if not res.ok:
                    self._fail(client, pl, step, acq, [p["product_id"] for p in inputs], res)
                    for later in pl.steps[i + 1:]:
                        self.log.warn("step_skipped", pipeline=pl.name, step=later.id,
                                      acq_id=acq, after=step.id, code="OE-PIPE-SKIP")
                        with self.lock:
                            self.counters["steps_skipped"] += 1
                    return False
                self._apply_requests(client, pl, step, acq, res)
                produced[step.id] = res.outputs
                with self.lock:
                    self.counters["steps_ok"] += 1
        self.log.info("run_done", pipeline=pl.name, acq_id=acq, trigger=tid,
                      wall_ms=round((time.monotonic() - t0) * 1000.0, 1), code="OE-PIPE-RUN")
        return True

    def _wait_requires(self, client: StoreClient, manifest: dict[str, Any]) -> list[int]:
        need = [int(p) for p in manifest.get("parents", {}).get("requires", [])]
        deadline = time.monotonic() + float(self.cfg["requires_wait_s"])
        seen = -1
        while True:
            missing = []
            for pid in need:
                try:
                    _m, _r, fd = client.open(pid)
                    os.close(fd)
                except StoreError:
                    missing.append(pid)
            left = deadline - time.monotonic()
            if not missing or left <= 0 or self.stopping:
                return missing
            seen = self.wait_commit(seen, left)

    def _resolve_companions(self, client: StoreClient, plugin: Plugin, acq: int,
                            inputs: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
        have = {p["type"] for p in inputs}
        want = [t for t in plugin.inputs if t not in have and t != "*"]
        found: list[dict[str, Any]] = []
        deadline = time.monotonic() + float(self.cfg["requires_wait_s"])
        seen = -1
        while want:
            for t in list(want):
                rows = [r for r in client.query(acq_id=acq, type=t)
                        if r.get("state") not in ("DELETED", "QUARANTINED")]
                if rows:
                    found.append(rows[0])
                    want.remove(t)
            left = deadline - time.monotonic()
            if not want:
                break
            if left <= 0 or self.stopping:
                return found, f"inputs {want} not found for acquisition {acq:#x}"
            seen = self.wait_commit(seen, left)
        return found, ""

    def job_for(self, plugin: Plugin, acq_id: int, inputs: list[dict[str, Any]],
                timeout_s: float = 0.0) -> dict[str, Any]:
        gpu_live = plugin.gpu and self.gpu_mode != "off"
        return {
            "plugin": plugin.name, "plugin_version": plugin.version, "entry": plugin.entry,
            "plugin_root": str(plugin.root), "config": plugin.config,
            "config_hash": plugin.config_hash(self.policy_version),
            "acq_id": acq_id, "inputs": [{"product_id": int(p["product_id"])} for p in inputs],
            "run_dir": str(self.run_dir), "mission_time_ns": self.time.mission_now(),
            "gpu_mode": self.gpu_mode if plugin.gpu else "off",
            "mem_mb": plugin.mem_mb or int(self.cfg["default_mem_mb"]),
            # CUDA reserves a huge virtual address space; RLIMIT_AS would break it.
            "rlimit_as": not gpu_live, "cpu_threads": plugin.cpu_threads,
            "timeout_s": timeout_s,
        }

    def ring_map_mb(self, inputs: list[str]) -> int:
        """MiB of ring mappings a live plugin with these `frame:<stream>` inputs will hold."""
        total = 0
        for inp in inputs:
            kind, _, stream = inp.partition(":")
            r = self.rings.get(stream) if kind == "frame" else None
            if isinstance(r, dict):
                # Slots plus the ring header / completion queue, rounded up generously.
                total += int(r["slot_count"]) * int(r["slot_size"]) + (2 << 20)
        return (total + (1 << 20) - 1) >> 20

    def spawn_runner(self, job: dict[str, Any], result_w: int,
                     stderr: int | None = subprocess.PIPE) -> subprocess.Popen[bytes]:
        env = dict(os.environ, OE_RESULT_FD=str(result_w), PYTHONUNBUFFERED="1")
        proc = subprocess.Popen([sys.executable, "-m", "orbitedge.pipeline.runner"],
                                stdin=subprocess.PIPE, stderr=stderr, pass_fds=(result_w,),
                                env=env, start_new_session=True)
        assert proc.stdin is not None
        proc.stdin.write(cbor2.dumps(job))
        proc.stdin.close()
        proc.stdin = None  # sent; communicate() must not touch it again
        return proc

    def _kill(self, proc: subprocess.Popen[bytes]) -> None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def _run_step(self, pl: Pipeline, step: Step, plugin: Plugin, acq: int,
                  inputs: list[dict[str, Any]]) -> StepResult:
        job = self.job_for(plugin, acq, inputs, step.timeout_s)
        sem = self.gpu_sem if plugin.gpu else None
        if sem is not None:
            sem.acquire()
        try:
            return self._exec(pl, step, job)
        finally:
            if sem is not None:
                sem.release()

    def _exec(self, pl: Pipeline, step: Step, job: dict[str, Any]) -> StepResult:
        r, w = os.pipe()
        chunks: list[bytes] = []

        def read_result() -> None:
            with os.fdopen(r, "rb") as f:
                chunks.append(f.read())

        reader = threading.Thread(target=read_result, daemon=True)
        t0 = time.monotonic()
        self.log.info("step_start", pipeline=pl.name, step=step.id, plugin=step.plugin,
                      acq_id=job["acq_id"], inputs=[i["product_id"] for i in job["inputs"]])
        proc = self.spawn_runner(job, w)
        os.close(w)
        reader.start()
        with self.procs_lock:
            self.procs.add(proc)
        timed_out = False
        try:
            _out, err = proc.communicate(timeout=step.timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            self._kill(proc)
            _out, err = proc.communicate()
        finally:
            with self.procs_lock:
                self.procs.discard(proc)
        reader.join(timeout=10)
        wall_ms = round((time.monotonic() - t0) * 1000.0, 1)
        tail = (err or b"").decode(errors="replace")[-2000:]
        body = b"".join(chunks)
        out: dict[str, Any] = {}
        if body:
            try:
                out = cbor2.loads(body)
            except Exception:  # noqa: BLE001 — a torn result is a crash
                out = {}
        if timed_out:
            res = StepResult(False, f"timeout after {step.timeout_s:g} s", exit_code=None)
        elif proc.returncode < 0:
            res = StepResult(False, f"crashed: signal {-proc.returncode}",
                             exit_code=proc.returncode)
        elif proc.returncode != 0 or not out.get("ok"):
            res = StepResult(False, str(out.get("error") or f"exit code {proc.returncode}"),
                             exit_code=proc.returncode)
        else:
            res = StepResult(True, outputs=list(out.get("outputs", [])),
                             requests=dict(out.get("requests", {})),
                             metrics=dict(out.get("metrics", {})), exit_code=0)
        res.stderr_tail = tail
        if not res.ok:
            res.outputs = list(out.get("outputs", []))
        self.log.log("info" if res.ok else "warn", "step_done" if res.ok else "step_failed",
                     pipeline=pl.name, step=step.id, plugin=step.plugin, acq_id=job["acq_id"],
                     ok=res.ok, reason=res.reason, wall_ms=wall_ms,
                     outputs=[o.get("product_id") for o in res.outputs], metrics=res.metrics,
                     **({"code": "OE-PIPE-STEP-FAIL"} if not res.ok else {}))
        return res

    def _fail(self, client: StoreClient, pl: Pipeline, step: Step, acq: int,
              input_ids: list[int], res: StepResult) -> None:
        with self.lock:
            self.counters["steps_failed"] += 1
        record = {"pipeline": pl.name, "step": step.id, "plugin": step.plugin,
                  "reason": res.reason, "exit_code": res.exit_code,
                  "inputs": [int(i) for i in input_ids], "stderr_tail": res.stderr_tail,
                  "mission_time_ns": self.time.mission_now()}
        data = cbor2.dumps(record, canonical=True)
        try:
            handle, fd = client.begin_product("log.pipeline.step_failed", "LOG", acq,
                                              derived_from=[int(i) for i in input_ids],
                                              component="oe-pipeline")
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            pid = client.commit(handle, hashlib.sha256(data).digest(),
                                {"extra": {"pipeline": pl.name, "step": step.id,
                                           "plugin": step.plugin, "reason": res.reason}})
            self.log.warn("step_failure_logged", pipeline=pl.name, step=step.id, acq_id=acq,
                          product_id=pid, reason=res.reason, code="OE-PIPE-STEP-FAIL")
        except (StoreError, OSError) as e:
            self.log.error("step_failure_log_failed", pipeline=pl.name, step=step.id,
                           error=str(e), code="OE-PIPE-STEP-FAIL")

    def _apply_requests(self, client: StoreClient, pl: Pipeline, step: Step, acq: int,
                        res: StepResult) -> None:
        tags = [str(t) for t in res.requests.get("tags", [])]
        try:
            if tags:
                client.tag_acquisition(acq, tags)
                self.log.info("acquisition_tagged", acq_id=acq, tags=tags, step=step.id,
                              code="OE-PIPE-TAG")
            for p in res.requests.get("priorities", []):
                try:
                    client.set_priority(int(p["product_id"]), float(p["priority"]),
                                        str(p.get("reason", f"{pl.name}/{step.id}")))
                except StoreError as e:
                    if e.code != "E_NOENT":
                        raise
                    # acked and deleted meanwhile: the rest of the requests still apply
            if res.requests.get("priorities"):
                self.log.info("priorities_set", acq_id=acq, step=step.id,
                              n=len(res.requests["priorities"]), code="OE-PIPE-PRIO")
        except StoreError as e:
            with self.lock:
                self.counters["requests_failed"] += 1
            self.log.error("request_failed", acq_id=acq, step=step.id, error=str(e),
                           code="OE-PIPE-REQ")


def main() -> int:
    return PipelineService(os.environ.get("OE_COMPONENT", DEFAULT_COMPONENT)).run()


if __name__ == "__main__":
    raise SystemExit(main())
