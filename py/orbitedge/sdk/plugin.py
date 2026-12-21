"""Plugin SDK (BRIEF §6.9): what a plugin's `run(ctx)` sees.

A plugin runs in its own subprocess (started by oe-pipeline through
orbitedge.pipeline.runner) with a plugin-role store connection. It reads its inputs
(opened products as read-only maps: L0 frames, OEA1 arrays, CBOR, raw bytes), writes new
products only through `ctx.new_product(...) -> writer` (a staging fd handed out by the
store), and never calls lifecycle ops. What it wants done to the lifecycle — tag the
acquisition, set current priorities — it *requests*; oe-pipeline (pipeline role) applies
the requests after the step succeeds.
"""
from __future__ import annotations

import hashlib
import mmap
import os
from dataclasses import dataclass, field
from typing import Any

import cbor2
import numpy as np

from orbitedge.common.log import Logger
from orbitedge.sdk import arrays, l0
from orbitedge.sdk.gpu import Backend
from orbitedge.sdk.store_client import StoreClient

# Retention class per level (BRIEF §6.7; the store derives it the same way).
LEVEL_CLASS = {"SCRATCH": "R4", "L0": "R2", "L1": "R1", "FUSED": "R1", "ANC": "R3",
               "CAL": "R3", "DERIVED": "R0", "LOG": "R0"}


class PluginError(Exception):
    """A plugin cannot do its job with the inputs it got (logged as a failed step)."""


@dataclass
class InputProduct:
    product_id: int
    type: str
    level: str
    acq_id: int
    manifest: dict[str, Any]
    _client: StoreClient = field(repr=False)
    _map: mmap.mmap | None = field(default=None, repr=False)

    @property
    def extra(self) -> dict[str, Any]:
        return dict(self.manifest.get("extra", {}))

    def buffer(self) -> mmap.mmap | bytes:
        """The object's bytes as a read-only map (opened once, kept for the step)."""
        if self._map is None:
            _m, _raw, fd = self._client.open(self.product_id)
            try:
                if os.fstat(fd).st_size == 0:
                    return b""
                self._map = mmap.mmap(fd, 0, prot=mmap.PROT_READ)
            finally:
                os.close(fd)
        return self._map

    def frames(self) -> list[l0.Frame]:
        return list(l0.iter_frames(self.buffer(),
                                   int(self.extra.get("record_align", l0.RECORD_ALIGN))))

    def array(self) -> tuple[np.ndarray, dict[str, Any]]:
        return arrays.decode(self.buffer())

    def cbor(self) -> Any:
        return cbor2.loads(bytes(self.buffer()))

    def read(self) -> bytes:
        return bytes(self.buffer())

    def close(self) -> None:
        if self._map is not None:
            try:
                self._map.close()
            except BufferError:
                pass  # a NumPy view still references it; freed with the process
            self._map = None


class Writer:
    """One staged product. Bytes go to the store's staging fd; commit() hashes them."""

    def __init__(self, ctx: Context, handle: int, fd: int, type: str, level: str,
                 priority_initial: float | None, extra: dict[str, Any] | None) -> None:
        self._ctx = ctx
        self.handle = handle
        self.type = type
        self.level = level
        self._f = os.fdopen(fd, "wb", buffering=1 << 20)
        self._sha = hashlib.sha256()
        self.size = 0
        self._priority = priority_initial
        self._extra = dict(extra or {})
        self.product_id: int | None = None
        self.closed = False

    def write(self, data: bytes | bytearray | memoryview) -> None:
        mv = memoryview(data).cast("B")
        self._sha.update(mv)
        self._f.write(mv)
        self.size += len(mv)

    def write_array(self, arr: np.ndarray, meta: dict[str, Any] | None = None) -> None:
        a = np.ascontiguousarray(arr)
        self.write(arrays.header_bytes(a.dtype, a.shape, meta))
        self.write(a.data.cast("B"))

    def write_cbor(self, obj: Any) -> None:
        self.write(cbor2.dumps(obj, canonical=True))

    def commit(self, time: dict[str, int] | None = None, quality_flags: list[str] | None = None,
               extra: dict[str, Any] | None = None, priority: float | None = None,
               cal_version: str | None = None, footprint: list[list[float]] | None = None
               ) -> int:
        if self.closed:
            raise PluginError(f"{self.type}: writer already closed")
        self._f.flush()
        os.fsync(self._f.fileno())
        self._f.close()
        self.closed = True
        fields: dict[str, Any] = {"extra": {**self._extra, **(extra or {})},
                                  "config_hash": self._ctx.config_hash,
                                  "producer_version": self._ctx.plugin_version}
        p = priority if priority is not None else self._priority
        if p is not None:
            fields["priority"] = float(p)
        if time is not None:
            fields["time"] = time
        if quality_flags:
            fields["quality_flags"] = list(quality_flags)
        if cal_version is not None:
            fields["cal_version"] = cal_version
        if footprint is not None:
            fields["footprint"] = footprint
        self.product_id = self._ctx.client.commit(self.handle, self._sha.digest(), fields)
        self._ctx._committed(self)
        return self.product_id

    def abort(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            self._f.close()
        finally:
            self._ctx.client.abort(self.handle)


class Context:
    def __init__(self, client: StoreClient, job: dict[str, Any], backend: Backend,
                 log: Logger) -> None:
        self.client = client
        self.job = job
        self.acq_id = int(job["acq_id"])
        self.config: dict[str, Any] = dict(job.get("config", {}))
        self.plugin_name = str(job["plugin"])
        self.plugin_version = str(job.get("plugin_version", "0"))
        self.config_hash = str(job.get("config_hash", ""))
        self.mission_time_ns: int | None = job.get("mission_time_ns")
        self.backend = backend
        self.log = log
        self.inputs: list[InputProduct] = []
        for s in job.get("inputs", []):
            m, _raw, fd = client.open(int(s["product_id"]))
            os.close(fd)
            self.inputs.append(InputProduct(int(m["product_id"]), str(m["type"]),
                                            str(m["level"]), int(m["acq_id"]), m, client))
        self.writers: list[Writer] = []
        self.outputs: list[dict[str, Any]] = []
        self.requests: dict[str, list[Any]] = {"tags": [], "priorities": []}
        self.metrics: dict[str, Any] = {}

    @property
    def xp(self) -> Any:
        return self.backend.xp

    # --- inputs ---
    def inputs_of(self, type: str) -> list[InputProduct]:
        return [i for i in self.inputs if i.type == type]

    def input(self, type: str) -> InputProduct:
        got = self.inputs_of(type)
        if len(got) != 1:
            raise PluginError(f"expected exactly one {type} input, got {len(got)}")
        return got[0]

    def query(self, **flt: Any) -> list[dict[str, Any]]:
        return self.client.query(**flt)

    def policy_priority(self) -> dict[str, Any]:
        """The active signed policy's priority formula (§6.8), as the store reports it."""
        return dict(self.client.usage()["priority"])

    # --- outputs ---
    def new_product(self, type: str, level: str, requires: list[int] | None = None,
                    derived_from: list[int] | None = None, retention_class: str | None = None,
                    priority_initial: float | None = None,
                    extra: dict[str, Any] | None = None) -> Writer:
        if level not in LEVEL_CLASS or level == "L0":
            raise PluginError(f"plugins cannot write level {level}")
        if retention_class is not None and retention_class != LEVEL_CLASS[level]:
            raise PluginError(f"{type}: level {level} is class {LEVEL_CLASS[level]}, "
                              f"not {retention_class}")
        if derived_from is None:
            derived_from = [i.product_id for i in self.inputs]
        handle, fd = self.client.begin_product(type, level, self.acq_id, requires=requires,
                                               derived_from=derived_from,
                                               component=f"plugin:{self.plugin_name}")
        w = Writer(self, handle, fd, type, level, priority_initial, extra)
        self.writers.append(w)
        return w

    def _committed(self, w: Writer) -> None:
        self.outputs.append({"product_id": w.product_id, "type": w.type, "level": w.level,
                             "size": w.size})

    # --- lifecycle requests (applied by oe-pipeline) ---
    def request_tags(self, tags: list[str]) -> None:
        self.requests["tags"].extend(tags)

    def request_priority(self, product_id: int, priority: float, reason: str) -> None:
        self.requests["priorities"].append({"product_id": int(product_id),
                                            "priority": float(priority), "reason": reason})

    def close(self) -> None:
        for w in self.writers:
            if not w.closed:
                w.abort()
        for i in self.inputs:
            i.close()
