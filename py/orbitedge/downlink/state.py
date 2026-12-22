"""oe-downlink's own persisted state (BRIEF §6.10 "Resume"): per-product chunk bitmaps,
retries and ack bookkeeping, in a CBOR file outside the store. Written atomically
(temp file + fsync + rename + directory fsync), so a crash leaves the previous checkpoint.

A chunk is marked sent after its datagram left; a crash before the next checkpoint only
re-sends the chunks since then (the ground drops duplicates).
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import cbor2

from .protocol import Bitmap, n_chunks

VERSION = 1


@dataclass
class Tx:
    product_id: int
    size: int
    chunk_bytes: int
    sha256: bytes
    sent: Bitmap
    retries: int = 0
    transmitted_pass: int | None = None  # passes_completed when the EOF went out
    probe: bool = False       # ack timeout: send MANIFEST + EOF, the ground ACKs or NAKs
    resend: bool = False      # NAK'd chunks pending
    flagged: bool = False     # max_retries reached without an ACK (kept, flagged in HK)
    chunks_sent: int = 0      # every CHUNK datagram, re-sends included

    @property
    def total(self) -> int:
        return self.sent.n

    @classmethod
    def new(cls, product_id: int, size: int, chunk_bytes: int, sha256: bytes) -> Tx:
        return cls(product_id, size, chunk_bytes, sha256, Bitmap(n_chunks(size, chunk_bytes)))

    def unsent(self) -> list[int]:
        return self.sent.missing()

    def to_cbor(self) -> dict[str, Any]:
        return {"size": self.size, "chunk_bytes": self.chunk_bytes, "sha256": self.sha256,
                "sent": self.sent.raw(), "retries": self.retries,
                "transmitted_pass": self.transmitted_pass, "probe": self.probe,
                "resend": self.resend, "flagged": self.flagged,
                "chunks_sent": self.chunks_sent}

    @classmethod
    def from_cbor(cls, pid: int, d: dict[str, Any]) -> Tx:
        size, cb = int(d["size"]), int(d["chunk_bytes"])
        return cls(pid, size, cb, bytes(d["sha256"]), Bitmap(n_chunks(size, cb), d["sent"]),
                   int(d["retries"]), d.get("transmitted_pass"), bool(d["probe"]),
                   bool(d["resend"]), bool(d["flagged"]), int(d.get("chunks_sent", 0)))


@dataclass
class DownlinkState:
    passes_completed: int = 0
    last_closed_pass: int = 0     # highest pass_id whose LOS has been processed
    tx: dict[int, Tx] = field(default_factory=dict)

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        data = cbor2.dumps({"v": VERSION, "passes_completed": self.passes_completed,
                            "last_closed_pass": self.last_closed_pass,
                            "tx": {pid: t.to_cbor() for pid, t in self.tx.items()}})
        tmp = path.with_name(path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
        dfd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)

    @classmethod
    def load(cls, path: Path) -> DownlinkState:
        if not path.exists():
            return cls()
        d = cbor2.loads(path.read_bytes())
        if d.get("v") != VERSION:
            raise ValueError(f"{path}: unsupported downlink state version {d.get('v')}")
        return cls(int(d["passes_completed"]), int(d["last_closed_pass"]),
                   {int(pid): Tx.from_cbor(int(pid), t) for pid, t in d["tx"].items()})
