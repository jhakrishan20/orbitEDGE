"""Store API client (BRIEF §6.4): UDS SOCK_SEQPACKET + CBOR, fds via SCM_RIGHTS. Linux only.

One client = one connection = one role (the socket `run_dir/stored-<role>.sock` decides it).
Calls are synchronous; events from `subscribe` that arrive while waiting for a response are
queued and returned by `next_event()`.

    with StoreClient(run_dir, "plugin") as st:
        h, fd = st.begin_product("det.ships", "DERIVED", acq_id, requires=[l0_id])
        os.write(fd, data); os.close(fd)
        pid = st.commit(h, hashlib.sha256(data).digest(), {"extra": {"n_detections": 3}})
"""
from __future__ import annotations

import os
import socket
import time
from collections import deque
from pathlib import Path
from typing import Any

import cbor2

_MAX_MSG = 4 << 20


class StoreError(Exception):
    """A response with ok=false: `code` is the §6.4 error string (E_PERM, E_HASH, ...)."""

    def __init__(self, code: str, msg: str = "") -> None:
        super().__init__(f"{code}: {msg}" if msg else code)
        self.code = code
        self.msg = msg


class StoreClient:
    def __init__(self, run_dir: str | Path, role: str, timeout: float = 30.0,
                 connect_timeout: float = 0.0) -> None:
        self.path = str(Path(run_dir) / f"stored-{role}.sock")
        self.role = role
        self.timeout = timeout
        self._req = 0
        self._events: deque[dict[str, Any]] = deque()
        end = time.monotonic() + connect_timeout
        while True:
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            try:
                self.sock.connect(self.path)
                break
            except OSError:
                self.sock.close()
                if time.monotonic() >= end:
                    raise
                time.sleep(0.05)

    # --- plumbing ---
    def close(self) -> None:
        self.sock.close()

    def __enter__(self) -> StoreClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _recv(self, timeout: float | None) -> tuple[dict[str, Any], int | None]:
        self.sock.settimeout(timeout)
        data, fds, _flags, _addr = socket.recv_fds(self.sock, _MAX_MSG, 1)
        if not data:
            for fd in fds:
                os.close(fd)
            raise ConnectionError("store closed the connection")
        return cbor2.loads(data), (fds[0] if fds else None)

    def call_fd(self, op: str, pass_fd: int | None = None,
                **fields: Any) -> tuple[dict[str, Any], int | None]:
        """Send one request; return (response, received fd or None). Raises StoreError."""
        self._req += 1
        req = self._req
        msg = {"op": op, "req_id": req, **fields}
        data = cbor2.dumps(msg)
        if pass_fd is None:
            self.sock.sendall(data)
        else:
            socket.send_fds(self.sock, [data], [pass_fd])
        end = time.monotonic() + self.timeout
        while True:
            rsp, fd = self._recv(max(0.001, end - time.monotonic()))
            if "event" in rsp and "req_id" not in rsp:
                self._events.append(rsp)
                continue
            if rsp.get("req_id") != req:
                if fd is not None:
                    os.close(fd)
                continue  # a stale answer (e.g. to a request that timed out)
            if not rsp.get("ok"):
                if fd is not None:
                    os.close(fd)
                raise StoreError(str(rsp.get("err", "E_INTERNAL")), str(rsp.get("msg", "")))
            return rsp, fd

    def call(self, op: str, pass_fd: int | None = None, **fields: Any) -> dict[str, Any]:
        rsp, fd = self.call_fd(op, pass_fd, **fields)
        if fd is not None:
            os.close(fd)
        return rsp

    # --- adapter role ---
    def open_segment(self, stream_id: int, acq_id: int, ring_fd: int, ring: str) -> int:
        r = self.call("open_segment", ring_fd, stream_id=stream_id, acq_id=acq_id, ring=ring)
        return int(r["segment_id"])

    def append_frame(self, segment_id: int, frame: bytes, offset: int, length: int) -> bool:
        """True if written, False if the store already had it (a duplicate)."""
        r = self.call("append_frame", segment_id=segment_id, frame=frame, offset=offset,
                      len=length)
        return not r.get("dup", False)

    def seal_segment(self, segment_id: int, reason: str) -> int | None:
        r = self.call("seal_segment", segment_id=segment_id, reason=reason)
        pid = r.get("product_id")
        return int(pid) if pid is not None else None

    # --- producers ---
    def begin_product(self, type: str, level: str, acq_id: int,
                      requires: list[int] | None = None,
                      derived_from: list[int] | None = None,
                      component: str | None = None) -> tuple[int, int]:
        """Returns (handle, staging fd opened read-write). The caller closes the fd."""
        fields: dict[str, Any] = {
            "type": type, "level": level, "acq_id": acq_id,
            "parents": {"requires": requires or [], "derived_from": derived_from or []}}
        if component:
            fields["component"] = component
        rsp, fd = self.call_fd("begin_product", **fields)
        if fd is None:
            raise StoreError("E_INTERNAL", "begin_product returned no staging fd")
        return int(rsp["handle"]), fd

    def commit(self, handle: int, sha256: bytes, manifest_fields: dict[str, Any] | None = None
               ) -> int:
        r = self.call("commit", handle=handle, sha256=sha256,
                      manifest_fields=manifest_fields or {})
        return int(r["product_id"])

    def abort(self, handle: int) -> None:
        self.call("abort", handle=handle)

    def put_ancillary(self, acq_id: int, type: str, records: list[dict[str, Any]]) -> int:
        return int(self.call("put_ancillary", acq_id=acq_id, type=type,
                             records=records)["product_id"])

    # --- lifecycle (downlink, ground_cmd, pipeline, supervisor; §6.7) ---
    def set_state(self, product_id: int, to: str, reason: str = "",
                  sha256: bytes | None = None) -> None:
        fields: dict[str, Any] = {"product_id": product_id, "to": to, "reason": reason}
        if sha256 is not None:
            fields["sha256"] = sha256
        self.call("set_state", **fields)

    def set_priority(self, product_id: int, priority: float, reason: str = "") -> None:
        self.call("set_priority", product_id=product_id, priority=float(priority), reason=reason)

    def tag_acquisition(self, acq_id: int, tags: list[str]) -> None:
        self.call("tag_acquisition", acq_id=acq_id, tags=tags)

    def _target(self, op: str, product_id: int | None, acq_id: int | None,
                reason: str) -> list[int]:
        fields: dict[str, Any] = {"reason": reason}
        if product_id is not None:
            fields["product_id"] = product_id
        if acq_id is not None:
            fields["acq_id"] = acq_id
        return [int(p) for p in self.call(op, **fields)["products"]]

    def pin(self, product_id: int | None = None, acq_id: int | None = None,
            reason: str = "") -> list[int]:
        return self._target("pin", product_id, acq_id, reason)

    def unpin(self, product_id: int | None = None, acq_id: int | None = None,
              reason: str = "") -> list[int]:
        return self._target("unpin", product_id, acq_id, reason)

    def delete(self, product_id: int | None = None, acq_id: int | None = None,
               reason: str = "") -> list[int]:
        return self._target("delete", product_id, acq_id, reason)

    def apply_policy(self, bundle: bytes | None = None, policy_cbor: bytes | None = None,
                     signature: bytes | None = None) -> int:
        """Send a signed policy (a bundle from tools/sign_policy, or its two parts)."""
        if bundle is not None:
            b = cbor2.loads(bundle)
            policy_cbor, signature = b["policy"], b.get("signature")
        fields: dict[str, Any] = {"policy_cbor": policy_cbor}
        if signature is not None:
            fields["signature"] = signature
        return int(self.call("apply_policy", **fields)["policy_version"])

    # --- everyone ---
    def query(self, limit: int = 500, **flt: Any) -> list[dict[str, Any]]:
        r = self.call("query", filter=flt, limit=limit)
        return list(r["products"])

    def open(self, product_id: int) -> tuple[dict[str, Any], bytes, int]:
        """Returns (manifest, manifest canonical CBOR bytes, read-only object fd)."""
        rsp, fd = self.call_fd("open", product_id=product_id)
        if fd is None:
            raise StoreError("E_INTERNAL", "open returned no fd")
        return rsp["manifest"], bytes(rsp["manifest_cbor"]), fd

    def read_product(self, product_id: int) -> tuple[dict[str, Any], bytes]:
        manifest, _raw, fd = self.open(product_id)
        with os.fdopen(fd, "rb", closefd=True) as f:
            return manifest, f.read()

    def subscribe(self, topics: list[str]) -> dict[str, Any]:
        return self.call("subscribe", topics=topics)

    def usage(self) -> dict[str, Any]:
        return self.call("usage")

    def next_event(self, timeout: float = 5.0) -> dict[str, Any] | None:
        if self._events:
            return self._events.popleft()
        try:
            msg, fd = self._recv(timeout)
        except (TimeoutError, BlockingIOError):   # timeout=0 polls: non-blocking, no event
            return None
        if fd is not None:
            os.close(fd)
        return msg
