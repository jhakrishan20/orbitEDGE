"""live_stats: live frames (frame:sar0, frame:msi0) -> per-stream stats in oe-pipeline HK.

Subscribes to each adapter's live-subscriber socket (BRIEF §6.3): HELLO carries a
read-only ring fd; every FRAME is counted (rate, bytes, gaps, CRC errors, hold latency)
and released. `slow_ms` > 0 holds each frame that long before releasing it — a
deliberately slow consumer: past the adapter's frame_deadline_ms the adapter revokes the
reference (REVOKED, logged OE-ADPT-REVOKE) and must keep going without waiting for us.
"""
from __future__ import annotations

import mmap
import os
import select
import socket
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

import cbor2

from orbitedge.contracts import ids
from orbitedge.contracts.frame import FrameHeader
from orbitedge.sdk.live import LiveContext

_MAX = 65536


@dataclass
class Stream:
    name: str
    path: str
    sock: socket.socket | None = None
    mm: mmap.mmap | None = None
    next_try: float = 0.0
    frames: int = 0
    bytes: int = 0
    gaps: int = 0
    crc_errors: int = 0
    revoked: int = 0
    connects: int = 0
    held: deque[tuple[float, int, int, float]] = field(default_factory=deque)
    window: deque[tuple[float, int]] = field(default_factory=deque)
    last_hold_ms: float = 0.0

    def stats(self, window_s: float) -> dict[str, Any]:
        now = time.monotonic()
        while self.window and self.window[0][0] < now - window_s:
            self.window.popleft()
        n = len(self.window)
        b = sum(x for _, x in self.window)
        return {"connected": self.sock is not None, "frames": self.frames, "bytes": self.bytes,
                "gaps": self.gaps, "crc_errors": self.crc_errors, "revoked": self.revoked,
                "held": len(self.held), "frame_rate_hz": round(n / window_s, 2),
                "byte_rate_mbps": round(b * 8 / window_s / 1e6, 2),
                "hold_latency_ms": round(self.last_hold_ms, 1), "connects": self.connects}


def _recv(sock: socket.socket) -> tuple[dict[str, Any] | None, list[int]]:
    data, fds, _f, _a = socket.recv_fds(sock, _MAX, 4)
    if not data:
        return None, list(fds)
    return cbor2.loads(data), list(fds)


def _connect(ctx: LiveContext, s: Stream) -> None:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    try:
        sock.connect(s.path)
        hello, fds = _recv(sock)
    except OSError:
        sock.close()
        s.next_try = time.monotonic() + 1.0
        return
    if not hello or hello.get("t") != "HELLO" or not fds:
        for fd in fds:
            os.close(fd)
        sock.close()
        s.next_try = time.monotonic() + 1.0
        return
    s.mm = mmap.mmap(fds[0], 0, prot=mmap.PROT_READ)
    for fd in fds:
        os.close(fd)
    s.sock = sock
    s.connects += 1
    ctx.log.info("live_subscribed", stream=s.name,
                 frame_deadline_ms=hello.get("frame_deadline_ms"))


def _drop(ctx: LiveContext, s: Stream, why: str) -> None:
    if s.sock is not None:
        s.sock.close()
    if s.mm is not None:
        s.mm.close()
    s.sock, s.mm = None, None
    s.held.clear()
    s.next_try = time.monotonic() + 1.0
    ctx.log.warn("live_unsubscribed", stream=s.name, reason=why)


def _release(s: Stream, slot: int, seq: int) -> None:
    if s.sock is not None:
        try:
            s.sock.send(cbor2.dumps({"t": "RELEASE", "ring_slot": slot, "seq": seq}))
        except OSError:
            pass


def _on_msg(ctx: LiveContext, s: Stream, msg: dict[str, Any], slow_s: float) -> None:
    now = time.monotonic()
    if msg.get("t") == "FRAME":
        fh = FrameHeader.unpack(bytes(msg["frame"]))
        s.frames += 1
        s.bytes += int(msg["len"])
        s.window.append((now, int(msg["len"])))
        if fh.quality_flags & ids.OE_QF_GAP_BEFORE:
            s.gaps += 1
        if fh.quality_flags & ids.OE_QF_CRC_ERROR:
            s.crc_errors += 1
        s.held.append((now + slow_s, fh.ring_slot, int(msg["seq"]), now))
    elif msg.get("t") == "REVOKED":
        s.revoked += 1
        seq = int(msg.get("seq", -1))
        s.held = deque(h for h in s.held if h[2] != seq)  # its reference is gone
        ctx.log.warn("live_frame_revoked", stream=s.name, seq=seq,
                     ring_slot=msg.get("ring_slot"), code="OE-LIVE-REVOKED")


def run_live(ctx: LiveContext, emit: Any) -> None:
    cfg = ctx.config
    slow_s = float(cfg.get("slow_ms", 0)) / 1000.0
    window_s = float(cfg["window_s"])
    streams = [Stream(name, str(ctx.run_dir / sock)) for name, sock in cfg["streams"].items()]
    next_emit = time.monotonic()
    while not ctx.stopping:
        now = time.monotonic()
        for s in streams:
            if s.sock is None and now >= s.next_try:
                _connect(ctx, s)
            while s.held and s.held[0][0] <= now:          # release what is due
                _due, slot, seq, t_rx = s.held.popleft()
                s.last_hold_ms = (now - t_rx) * 1000.0
                _release(s, slot, seq)
        socks = {s.sock: s for s in streams if s.sock is not None}
        wait = 0.05
        due = [s.held[0][0] for s in streams if s.held]
        if due:
            wait = max(0.0, min(wait, min(due) - now))
        ready = select.select(list(socks), [], [], wait)[0] if socks else []
        if not socks:
            ctx.wait(wait)
        for sock in ready:
            s = socks[sock]
            try:
                msg, fds = _recv(sock)
            except OSError as e:
                _drop(ctx, s, str(e))
                continue
            for fd in fds:
                os.close(fd)
            if msg is None:
                _drop(ctx, s, "adapter closed")
                continue
            _on_msg(ctx, s, msg, slow_s)
        if time.monotonic() >= next_emit:
            emit({s.name: s.stats(window_s) for s in streams} | {"slow_ms": cfg.get("slow_ms", 0)})
            next_emit = time.monotonic() + float(cfg["emit_period_s"])
    for s in streams:
        if s.sock is not None:
            _drop(ctx, s, "stopping")
