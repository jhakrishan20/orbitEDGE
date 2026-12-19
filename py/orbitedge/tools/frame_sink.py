"""Dev/test L0-writer stand-in and live-subscriber client for the C2 adapters (Linux only).

`FrameSink` serves the adapter role of the store API (BRIEF §6.4) on a UDS SOCK_SEQPACKET
socket — open_segment (with the ring shm fd via SCM_RIGHTS), append_frame, seal_segment —
exactly as oe-stored will in M3, so the adapters are exercised against the real protocol.
It is a TEST DOUBLE: it writes nothing to a store; it reads each frame's payload from
shared memory, records its SHA-256 and header, and answers. `stall()` stops answering
append_frame (a deliberately stalled consumer); `unstall()` answers everything held.

`FrameSubscriber` is a live subscriber on an adapter's subscriber socket: it receives the
read-only ring fd in HELLO, then FRAME messages; it RELEASEs each frame unless told to
hold them (to exercise frame_deadline_ms revocation).

CLI (dev): python -m orbitedge.tools.frame_sink --socket /tmp/orbitedge/run/stored-adapter.sock
"""
from __future__ import annotations

import argparse
import hashlib
import json
import mmap
import os
import select
import socket
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any

import cbor2

from orbitedge.contracts.frame import FrameHeader

_MAX = 65536


def _recv(sock: socket.socket) -> tuple[dict[str, Any] | None, list[int]]:
    data, fds, _flags, _addr = socket.recv_fds(sock, _MAX, 4)
    if not data:
        return None, list(fds)
    return cbor2.loads(data), list(fds)


def _frame_dict(fh: FrameHeader) -> dict[str, Any]:
    return {
        "stream_id": fh.stream_id, "kind": fh.kind, "sample_fmt": fh.sample_fmt,
        "t_start_ns": fh.t_start_ns, "t_end_ns": fh.t_end_ns, "seq_first": fh.seq_first,
        "seq_last": fh.seq_last, "dims": list(fh.dims), "acq_id": fh.acq_id,
        "quality_flags": fh.quality_flags, "payload_bytes": fh.payload_bytes,
        "ring_slot": fh.ring_slot, "time_base_version": fh.time_base_version,
    }


@dataclass
class _Segment:
    segment_id: int
    stream_id: int
    acq_id: int
    ring: str
    mm: mmap.mmap
    frames: int = 0
    sealed_reason: str | None = None


@dataclass
class _Conn:
    sock: socket.socket
    held: list[dict[str, Any]] = field(default_factory=list)  # unanswered while stalled


class FrameSink:
    def __init__(self, path: str) -> None:
        self.path = path
        if os.path.exists(path):
            os.unlink(path)
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.listener.bind(path)
        self.listener.listen(8)
        self.lock = threading.Lock()
        self.frames: list[dict[str, Any]] = []
        self.segments: dict[int, _Segment] = {}
        self.sealed: list[dict[str, Any]] = []
        self.connections = 0
        self._conns: list[_Conn] = []
        self._next_seg = 1
        self._stalled = False
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="frame-sink", daemon=True)

    # --- control ---
    def start(self) -> FrameSink:
        self._thread.start()
        return self

    def stall(self) -> None:
        with self.lock:
            self._stalled = True

    def unstall(self) -> None:
        with self.lock:
            self._stalled = False

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)
        for c in self._conns:
            c.sock.close()
        self.listener.close()
        for s in self.segments.values():
            s.mm.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def snapshot(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        with self.lock:
            return list(self.frames), list(self.sealed)

    # --- server loop ---
    def _loop(self) -> None:
        while not self._stop.is_set():
            socks = [self.listener] + [c.sock for c in self._conns]
            ready, _, _ = select.select(socks, [], [], 0.05)
            for s in ready:
                if s is self.listener:
                    conn, _ = self.listener.accept()
                    self._conns.append(_Conn(conn))
                    self.connections += 1
                    continue
                c = next(c for c in self._conns if c.sock is s)
                try:
                    msg, fds = _recv(s)
                except OSError:
                    msg, fds = None, []
                if msg is None:
                    s.close()
                    self._conns.remove(c)
                    continue
                self._handle(c, msg, fds)
            with self.lock:
                stalled = self._stalled
            if not stalled:
                for c in self._conns:
                    while c.held:
                        self._answer_append(c, c.held.pop(0))

    def _reply(self, c: _Conn, rsp: dict[str, Any]) -> None:
        try:
            c.sock.send(cbor2.dumps(rsp))
        except OSError:
            pass

    def _handle(self, c: _Conn, msg: dict[str, Any], fds: list[int]) -> None:
        op, req = msg.get("op"), msg.get("req_id")
        if op == "open_segment":
            if not fds:
                self._reply(c, {"req_id": req, "ok": False, "err": "E_INTERNAL"})
                return
            mm = mmap.mmap(fds[0], 0, prot=mmap.PROT_READ)
            for fd in fds:
                os.close(fd)
            with self.lock:
                sid = self._next_seg
                self._next_seg += 1
                self.segments[sid] = _Segment(sid, int(msg["stream_id"]), int(msg["acq_id"]),
                                              str(msg.get("ring", "")), mm)
            self._reply(c, {"req_id": req, "ok": True, "segment_id": sid})
        elif op == "append_frame":
            for fd in fds:
                os.close(fd)
            # Read the payload now (the slot is ours until we answer), answer later if stalled.
            seg = self.segments.get(int(msg["segment_id"]))
            fh = FrameHeader.unpack(bytes(msg["frame"]))
            rec = {"req_id": req, "segment_id": msg["segment_id"], "rx_mono": time.monotonic(),
                   **_frame_dict(fh)}
            if seg is None:
                rec["error"] = "E_NOENT"
            else:
                off, ln = int(msg["offset"]), int(msg["len"])
                rec["sha256"] = hashlib.sha256(seg.mm[off:off + ln]).hexdigest()
                rec["segment_stream_id"] = seg.stream_id
                rec["segment_acq_id"] = seg.acq_id
            with self.lock:
                stalled = self._stalled
            if stalled:
                c.held.append(rec)
            else:
                self._answer_append(c, rec)
        elif op == "seal_segment":
            sid = int(msg["segment_id"])
            with self.lock:
                seg = self.segments.get(sid)
                if seg is not None:
                    seg.sealed_reason = str(msg.get("reason"))
                    self.sealed.append({"segment_id": sid, "stream_id": seg.stream_id,
                                        "acq_id": seg.acq_id, "frames": seg.frames,
                                        "reason": seg.sealed_reason})
            # A test double has no products: product_id is deliberately absent.
            self._reply(c, {"req_id": req, "ok": seg is not None,
                            **({} if seg else {"err": "E_NOENT"})})
        else:
            self._reply(c, {"req_id": req, "ok": False, "err": "E_PERM"})

    def _answer_append(self, c: _Conn, rec: dict[str, Any]) -> None:
        ok = "error" not in rec
        with self.lock:
            self.frames.append(rec)
            seg = self.segments.get(int(rec["segment_id"]))
            if seg is not None:
                seg.frames += 1
        self._reply(c, {"req_id": rec["req_id"], "ok": ok, **({} if ok else {"err": rec["error"]})})


class FrameSubscriber:
    """Live subscriber on an adapter socket (BRIEF §6.3). Thread-driven."""

    def __init__(self, path: str, hold: bool = False) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.sock.connect(path)
        hello, fds = _recv(self.sock)
        if not hello or hello.get("t") != "HELLO" or not fds:
            raise RuntimeError(f"bad HELLO from adapter: {hello}")
        self.hello = hello
        self.mm = mmap.mmap(fds[0], 0, prot=mmap.PROT_READ)
        for fd in fds:
            os.close(fd)
        self.hold = hold
        self.frames: list[dict[str, Any]] = []
        self.revoked: list[dict[str, Any]] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="frame-sub", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            ready, _, _ = select.select([self.sock], [], [], 0.05)
            if not ready:
                continue
            try:
                msg, fds = _recv(self.sock)
            except OSError:
                return
            for fd in fds:
                os.close(fd)
            if msg is None:
                return
            if msg.get("t") == "FRAME":
                fh = FrameHeader.unpack(bytes(msg["frame"]))
                off, ln = int(msg["offset"]), int(msg["len"])
                self.frames.append({**_frame_dict(fh), "seq": msg["seq"],
                                    "sha256": hashlib.sha256(self.mm[off:off + ln]).hexdigest()})
                if not self.hold:
                    self.sock.send(cbor2.dumps({"t": "RELEASE", "ring_slot": fh.ring_slot,
                                                "seq": msg["seq"]}))
            elif msg.get("t") == "REVOKED":
                self.revoked.append(msg)

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)
        self.sock.close()
        self.mm.close()


def main() -> int:
    ap = argparse.ArgumentParser(prog="oe-frame-sink", description=__doc__.split("\n")[0])
    ap.add_argument("--socket", required=True, help="UDS path to serve (adapter L0 socket)")
    args = ap.parse_args()
    sink = FrameSink(args.socket).start()
    seen = 0
    try:
        while True:
            time.sleep(0.5)
            frames, sealed = sink.snapshot()
            for f in frames[seen:]:
                sys.stdout.write(json.dumps({"event": "sink_frame", **f}) + "\n")
            seen = len(frames)
            sys.stdout.flush()
    except KeyboardInterrupt:
        pass
    finally:
        sink.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
