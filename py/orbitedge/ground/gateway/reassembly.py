"""Ground-side reassembly and verification of downlinked products (BRIEF §6.10).

`Receiver.on_packet(msg)` takes decoded MANIFEST / CHUNK / EOF packets and returns what to
do next:

* ("verify", Incoming) — every chunk and the manifest are here: check SHA-256 and the
  manifest signature (`verify`), then catalogue and ACK.
* ("nak", product_id, ranges) — EOF arrived with chunks missing (or no usable manifest:
  ranges = [], which asks for MANIFEST + EOF again).
* ("ack", product_id, sha256) — EOF for a product already verified (the ACK was lost).

Chunks are written into a sparse part file at idx * chunk_bytes as they arrive; a chunk
whose CRC32C fails is dropped (and so is NAK'd later). Duplicates are ignored.
"""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from orbitedge.common.crc32c_np import crc32c
from orbitedge.contracts import ids
from orbitedge.downlink.protocol import chunk_span, n_chunks, to_ranges
from orbitedge.tools.fsck import verify_manifest

ALL = 1 << 31   # "everything" when the total is not known yet


@dataclass
class Incoming:
    product_id: int
    path: Path
    total: int | None = None
    have: set[int] = field(default_factory=set)
    manifest_raw: bytes | None = None
    manifest: dict[str, Any] | None = None
    pass_ids: set[int] = field(default_factory=set)
    verifying: bool = False

    @property
    def size(self) -> int | None:
        return int(self.manifest["size"]) if self.manifest else None

    def missing(self) -> list[int]:
        if self.total is None:
            return []
        return [i for i in range(self.total) if i not in self.have]


@dataclass
class Verified:
    product_id: int
    sha256: bytes
    manifest: dict[str, Any]
    manifest_raw: bytes
    data_path: Path


class VerifyError(Exception):
    def __init__(self, kind: str, msg: str) -> None:
        super().__init__(f"{kind}: {msg}")
        self.kind = kind   # signature | hash | size


class Receiver:
    def __init__(self, work_dir: Path, chunk_bytes: int, max_ranges: int) -> None:
        self.work = work_dir
        self.work.mkdir(parents=True, exist_ok=True)
        self.chunk_bytes = chunk_bytes
        self.max_ranges = max_ranges
        self.inc: dict[int, Incoming] = {}
        self.done: dict[int, bytes] = {}   # product_id -> verified sha256
        self.c = {k: 0 for k in ("packets", "chunks", "dup_chunks", "crc_errors",
                                 "bad_chunks", "manifests", "eofs", "malformed")}

    def get(self, pid: int) -> Incoming:
        inc = self.inc.get(pid)
        if inc is None:
            inc = Incoming(pid, self.work / f"{pid}.part")
            self.inc[pid] = inc
        return inc

    def on_packet(self, msg: dict[str, Any]) -> list[tuple[Any, ...]]:
        self.c["packets"] += 1
        try:
            t = msg["t"]
            pid = int(msg["product_id"])
        except (KeyError, TypeError, ValueError):
            self.c["malformed"] += 1
            return []
        if t == ids.PKT_CHUNK:
            self._chunk(pid, msg)
            return []
        if t == ids.PKT_MANIFEST:
            self._manifest(pid, msg)
            return []
        if t == ids.PKT_EOF:
            return self._eof(pid, msg)
        self.c["malformed"] += 1
        return []

    def _chunk(self, pid: int, m: dict[str, Any]) -> None:
        if pid in self.done:
            self.c["dup_chunks"] += 1
            return
        try:
            idx, total, data = int(m["idx"]), int(m["total"]), bytes(m["data"])
            ok_len = int(m["len"]) == len(data)
            crc = int(m["crc32c"])
        except (KeyError, TypeError, ValueError):
            self.c["malformed"] += 1
            return
        inc = self.get(pid)
        if inc.verifying:
            return
        if not ok_len or not 0 <= idx < total or (inc.total is not None and total != inc.total):
            self.c["bad_chunks"] += 1
            return
        if crc32c(data) != crc:
            self.c["crc_errors"] += 1
            return
        size = inc.size
        if (idx < total - 1 and len(data) != self.chunk_bytes) or \
                (size is not None and len(data) != chunk_span(idx, size, self.chunk_bytes)[1]):
            self.c["bad_chunks"] += 1
            return
        inc.total = total
        if "pass_id" in m:
            inc.pass_ids.add(int(m["pass_id"]))
        if idx in inc.have:
            self.c["dup_chunks"] += 1
            return
        mode = "r+b" if inc.path.exists() else "w+b"
        with open(inc.path, mode) as f:
            f.seek(idx * self.chunk_bytes)
            f.write(data)
        inc.have.add(idx)
        self.c["chunks"] += 1

    def _manifest(self, pid: int, m: dict[str, Any]) -> None:
        self.c["manifests"] += 1
        if pid in self.done:
            return
        inc = self.get(pid)
        if inc.manifest_raw is not None or inc.verifying:
            return
        try:
            raw = bytes(m["manifest_cbor"])
            import cbor2
            man = cbor2.loads(raw)
            size = int(man["size"])
        except Exception:  # noqa: BLE001 — unusable manifest: asked for again at EOF
            self.c["malformed"] += 1
            return
        total = n_chunks(size, self.chunk_bytes)
        if inc.total is not None and inc.total != total:
            self.c["malformed"] += 1
            return
        inc.manifest_raw, inc.manifest, inc.total = raw, man, total

    def _eof(self, pid: int, m: dict[str, Any]) -> list[tuple[Any, ...]]:
        self.c["eofs"] += 1
        if pid in self.done:
            return [("ack", pid, self.done[pid])]
        inc = self.get(pid)
        if inc.verifying:
            return []
        if inc.total is None:
            return [("nak", pid, [[0, ALL]])]
        missing = inc.missing()
        if missing:
            return [("nak", pid, to_ranges(missing)[: self.max_ranges])]
        if inc.manifest_raw is None:
            return [("nak", pid, [])]
        inc.verifying = True
        return [("verify", inc, bytes(m.get("sha256", b"")))]

    # ------------------------------------------------------------------ verification
    def verify(self, inc: Incoming, eof_sha: bytes, pubkey: bytes) -> Verified:
        """Raises VerifyError; on success the product moves to `done`."""
        assert inc.manifest_raw is not None and inc.manifest is not None
        man, err = verify_manifest(inc.manifest_raw, pubkey)
        if err is not None:
            raise VerifyError("signature", err)
        size = int(man["size"])
        if not inc.path.exists():
            inc.path.write_bytes(b"")
        if inc.path.stat().st_size < size:
            with open(inc.path, "r+b") as f:
                f.truncate(size)
        h = hashlib.sha256()
        with open(inc.path, "rb") as f:
            left = size
            while left > 0:
                b = f.read(min(left, 8 << 20))
                if not b:
                    break
                h.update(b)
                left -= len(b)
        sha = h.digest()
        if sha != bytes(man["sha256"]) or (eof_sha and sha != eof_sha):
            raise VerifyError("hash", f"sha256 {sha.hex()[:16]} != manifest "
                              f"{bytes(man['sha256']).hex()[:16]}")
        if inc.path.stat().st_size != size:
            with open(inc.path, "r+b") as f:
                f.truncate(size)
        return Verified(inc.product_id, sha, man, inc.manifest_raw, inc.path)

    def verified(self, v: Verified) -> None:
        self.done[v.product_id] = v.sha256
        self.inc.pop(v.product_id, None)

    def failed(self, inc: Incoming, kind: str) -> list[tuple[Any, ...]]:
        """After a VerifyError: a bad signature asks for the manifest again; a bad hash
        discards every chunk and asks for all of them."""
        inc.verifying = False
        if kind == "signature":
            inc.manifest_raw = inc.manifest = None
            return [("nak", inc.product_id, [])]
        inc.have.clear()
        try:
            os.unlink(inc.path)
        except FileNotFoundError:
            pass
        total = inc.total or 1
        return [("nak", inc.product_id, [[0, total - 1]])]
