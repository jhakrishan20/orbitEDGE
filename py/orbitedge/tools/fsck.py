"""Offline store consistency check: invariants I1–I5 (BRIEF §12) over a stopped store.

Independent of oe-stored by design: it re-reads the journal, manifests, objects, segments
and index.db from disk with its own code (Python mirrors of the formats in §6.5–6.6) and
reports every violation. Run it on a store that is not being written (after a clean stop,
or after a restart has completed recovery).

  I1  every COMMIT has an object and a manifest; SHA-256, size and signature verify
  I2  no object, manifest or segment file exists without a COMMIT (quarantine/ excepted)
  I3  index.db equals the rows rebuilt from manifests + journal (cache fields ignored)
  I4  every L0 segment's .idx matches its records (offsets, headers, CRCs, seq order, counts)
  I5  product ids unique; boot_count strictly increasing across BOOT records
  I6  nothing DELETED without an ACK, a journaled policy rule with its evidence, or a ground
      DELETE; no pinned product evicted by pressure
  I7  the `requires` parents of every non-deleted product are present (not deleted)
  plus: every STATE transition starts from the state the journal says the product was in

    python -m orbitedge.tools.fsck --root /tmp/orbitedge/store [--deep] [--json]
exit 0 = clean, 1 = violations, 2 = could not run.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import struct
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import cbor2

from orbitedge.contracts.crc32c import crc32c
from orbitedge.contracts.frame import FrameHeader

IDX = struct.Struct("<QQQQQIIII")  # offset seq_first seq_last t_start t_end len flags crc ecrc
assert IDX.size == 56
FRAME_HDR = 88
ALIGN = 4096
QF_GAP_BEFORE = 1
_CACHE_COLS: set[str] = set()  # every index column is derived from manifests + journal
_PRESSURE_RANK = {"green": 0, "amber": 1, "red": 2, "black": 3}
# policy rule -> minimum pressure at which it may evict (None: any level, other evidence)
_RULES = {"pressure_amber_r4": "amber", "pressure_red_r2": "red", "pressure_red_r1": "red",
          "pressure_red_r3": "red", "rejected_scene": None, "l1_acked_raw_optional": None}


@dataclass
class Life:
    """Journal-derived lifecycle of one product (mirror of Store::PState)."""
    state: str = "STORED"
    pinned: bool = False
    priority: float = 0.0
    drop_reason: str = ""
    state_mt: int = 0
    acked: bool = False
    acq_id: int = 0
    level: str = ""
    requires: list[int] = field(default_factory=list)
    parents: list[int] = field(default_factory=list)


def record_size(payload_len: int) -> int:
    return (FRAME_HDR + payload_len + ALIGN - 1) // ALIGN * ALIGN


def idx_for(rel: str) -> str:
    return rel[:-4] + ".idx"


@dataclass
class Report:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)

    def err(self, inv: str, msg: str) -> None:
        self.errors.append(f"{inv}: {msg}")

    @property
    def ok(self) -> bool:
        return not self.errors

    def to_json(self) -> dict[str, Any]:
        return {"ok": self.ok, "errors": self.errors, "warnings": self.warnings,
                "stats": self.stats}


def read_journal(root: Path, rep: Report) -> list[dict[str, Any]]:
    files = sorted((root / "journal").glob("wal-*.log"),
                   key=lambda p: int(p.stem.split("-")[1]))
    recs: list[dict[str, Any]] = []
    for i, path in enumerate(files):
        data = path.read_bytes()
        off = 0
        while off < len(data):
            if off + 8 > len(data):
                rep.err("journal", f"{path.name}: partial record header at {off}")
                return recs
            n, crc = struct.unpack_from("<II", data, off)
            body = data[off + 8: off + 8 + n]
            if len(body) != n or crc32c(body) != crc:
                rep.err("journal", f"{path.name}: bad record at {off} (store not recovered?)")
                return recs
            recs.append(cbor2.loads(body))
            off += 8 + n
        if i + 1 < len(files) and not data:
            rep.warnings.append(f"journal: empty file {path.name} before the last")
    rep.stats["journal_files"] = len(files)
    rep.stats["journal_records"] = len(recs)
    return recs


def verify_manifest(raw: bytes, pubkey: bytes | None) -> tuple[dict[str, Any], str | None]:
    m: dict[str, Any] = cbor2.loads(raw)
    if cbor2.dumps(m, canonical=True) != raw:
        return m, "manifest is not canonical CBOR"
    sig = m.get("signature")
    if not isinstance(sig, bytes) or len(sig) != 64:
        return m, "manifest has no 64-byte signature"
    if pubkey is not None:
        from nacl.exceptions import BadSignatureError
        from nacl.signing import VerifyKey
        body = cbor2.dumps({k: v for k, v in m.items() if k != "signature"}, canonical=True)
        try:
            VerifyKey(pubkey).verify(body, sig)
        except BadSignatureError:
            return m, "signature does not verify"
    return m, None


def expected_row(m: dict[str, Any], commit: dict[str, Any], life: Life) -> dict[str, Any]:
    """Mirror of ProductRow::from_manifest (cpp/stored/src/index_db.cpp)."""
    return {
        "product_id": m["product_id"], "acq_id": m["acq_id"], "type": m["type"],
        "level": m["level"], "state": life.state, "retention_class": m["retention_class"],
        "priority_initial": float(m["priority_initial"]),
        "size": m["size"], "sha256": m["sha256"].hex(),
        "start_ns": m["time"]["start_ns"], "end_ns": m["time"]["end_ns"],
        "time_base_version": m["time"]["time_base_version"],
        "created_mt": m["created"]["mission_time_ns"], "boot_count": m["created"]["boot_count"],
        "object": commit["object"], "manifest": commit["manifest"],
        "quality_flags": m["quality_flags"], "parents": m["parents"],
        "priority_current": float(life.priority), "pinned": int(life.pinned),
        "drop_reason": life.drop_reason, "state_mt": life.state_mt,
    }


def check_segment(root: Path, rel: str, m: dict[str, Any], rep: Report, deep: bool) -> None:
    pid = m["product_id"]
    bin_path, idx_path = root / rel, root / idx_for(rel)
    if not idx_path.exists():
        rep.err("I4", f"{pid:#x}: missing {idx_for(rel)}")
        return
    raw = idx_path.read_bytes()
    if len(raw) % IDX.size:
        rep.err("I4", f"{pid:#x}: .idx size {len(raw)} not a multiple of 56")
        return
    data = bin_path.read_bytes()
    extra = m.get("extra", {})
    expect_off, prev_seq, gaps = 0, -1, 0
    n = len(raw) // IDX.size
    for i in range(n):
        e = IDX.unpack_from(raw, i * IDX.size)
        off, seq_first, seq_last, t0, t1, ln, flags, pcrc, ecrc = e
        if crc32c(raw[i * IDX.size: i * IDX.size + 52]) != ecrc:
            rep.err("I4", f"{pid:#x}: idx entry {i} CRC")
            return
        if off != expect_off:
            rep.err("I4", f"{pid:#x}: idx entry {i} offset {off} != {expect_off}")
            return
        rec = data[off: off + record_size(ln)]
        if len(rec) != record_size(ln):
            rep.err("I4", f"{pid:#x}: record {i} runs past the end of the segment")
            return
        fh = FrameHeader.unpack(rec[:FRAME_HDR])
        if (fh.seq_first, fh.seq_last, fh.payload_bytes) != (seq_first, seq_last, ln) or \
                (fh.t_start_ns, fh.t_end_ns, fh.quality_flags) != (t0, t1, flags):
            rep.err("I4", f"{pid:#x}: record {i} header does not match its idx entry")
        if fh.stream_id != extra.get("stream_id") or fh.acq_id != m["acq_id"]:
            rep.err("I4", f"{pid:#x}: record {i} stream/acq differs from the manifest")
        if seq_first <= prev_seq or seq_last < seq_first:
            rep.err("I4", f"{pid:#x}: record {i} seq {seq_first} not increasing")
        if deep:
            if crc32c(rec[FRAME_HDR: FRAME_HDR + ln]) != pcrc:
                rep.err("I4", f"{pid:#x}: record {i} payload CRC32C")
            if any(rec[FRAME_HDR + ln:]):
                rep.err("I4", f"{pid:#x}: record {i} padding not zero")
        gaps += 1 if flags & QF_GAP_BEFORE else 0
        prev_seq = seq_last
        expect_off += record_size(ln)
    if expect_off != len(data):
        rep.err("I4", f"{pid:#x}: records cover {expect_off} B of {len(data)} B")
    if extra.get("frames") != n:
        rep.err("I4", f"{pid:#x}: manifest frames {extra.get('frames')} != idx entries {n}")
    if extra.get("gaps") != gaps:
        rep.err("I4", f"{pid:#x}: manifest gaps {extra.get('gaps')} != flagged {gaps}")
    rep.stats["l0_frames"] = rep.stats.get("l0_frames", 0) + n


def fsck(root: Path, pubkey: bytes | None, deep: bool = False,
         allow_unsealed: bool = False) -> Report:
    rep = Report()
    if not (root / "journal").is_dir():
        rep.err("store", f"{root} has no journal/ (not a store?)")
        return rep
    recs = read_journal(root, rep)

    # --- replay (I5 checks inline) ---
    committed: dict[int, dict[str, Any]] = {}
    seg_open: dict[int, dict[str, Any]] = {}
    quarantined: set[int] = set()
    boots: list[int] = []
    life: dict[int, Life] = {}
    tags: dict[int, dict[str, int]] = {}
    pressure = "green"
    policies: list[int] = []
    for r in recs:
        kind = r.get("r")
        if kind == "TAG":
            for t in r["tags"]:
                tags.setdefault(r["acq_id"], {}).setdefault(t, r.get("mt", 0))
            continue
        if kind == "PRESSURE":
            pressure = r["level"]
            continue
        if kind == "POLICY":
            if policies and r["policy_version"] <= policies[-1]:
                rep.err("policy", f"POLICY version {r['policy_version']} after {policies[-1]}")
            policies.append(r["policy_version"])
            continue
        if kind == "BOOT":
            if boots and r["boot_count"] <= boots[-1]:
                rep.err("I5", f"boot_count {r['boot_count']} after {boots[-1]}")
            boots.append(r["boot_count"])
            continue
        pid = r["product_id"]
        cur = boots[-1] if boots else 0
        if kind == "SEG_OPEN":
            if pid in seg_open or pid in committed:
                rep.err("I5", f"SEG_OPEN reuses product id {pid:#x}")
            if (pid >> 32) & 0xFFFF != cur & 0xFFFF:
                rep.err("I5", f"SEG_OPEN {pid:#x} carries boot {(pid >> 32) & 0xFFFF}, "
                              f"current boot is {cur}")
            seg_open[pid] = r
        elif kind == "COMMIT":
            if pid in committed:
                rep.err("I5", f"product id {pid:#x} committed twice")
            if pid not in seg_open and (pid >> 32) & 0xFFFF != cur & 0xFFFF:
                rep.err("I5", f"COMMIT {pid:#x} carries boot {(pid >> 32) & 0xFFFF}, "
                              f"current boot is {cur}")
            seg_open.pop(pid, None)
            committed[pid] = r
            req = list(r.get("requires", []))
            life[pid] = Life(priority=float(r.get("priority", 0.0)),
                             state_mt=r.get("created_mt", 0),
                             acq_id=r["acq_id"], level=r["level"], requires=req,
                             parents=req + list(r.get("derived_from", [])))
            for par in req:
                if par not in life or life[par].state == "DELETED":
                    rep.err("I7", f"{pid:#x} committed requiring absent parent {par:#x}")
        elif kind == "STATE":
            lf = life.get(pid)
            if lf is None:
                rep.err("journal", f"STATE for unknown product {pid:#x}")
                continue
            if r["from"] != lf.state:
                rep.err("journal", f"{pid:#x}: STATE from {r['from']} but it was {lf.state}")
            to, why = r["to"], str(r.get("reason", ""))
            if to == "EVICTABLE" and why.startswith("policy:"):
                rule = why[7:]
                need = _RULES.get(rule, "?")
                if need == "?":
                    rep.err("I6", f"{pid:#x}: unknown eviction rule {rule!r}")
                elif need and _PRESSURE_RANK[pressure] < _PRESSURE_RANK[need]:
                    rep.err("I6", f"{pid:#x}: {rule} at pressure {pressure}")
                if lf.pinned:
                    rep.err("I6", f"{pid:#x}: pinned product evicted by {rule}")
                if rule == "rejected_scene" and "rejected_scene" not in tags.get(lf.acq_id, {}):
                    rep.err("I6", f"{pid:#x}: rejected_scene eviction without the tag")
                if rule == "l1_acked_raw_optional" and not any(
                        pid in ch.parents and ch.acked and ch.level == "L1"
                        for ch in life.values()):
                    rep.err("I6", f"{pid:#x}: raw_optional eviction without an acked L1 child")
                lf.drop_reason = rule
            elif to == "EVICTABLE" and why != "acked":
                rep.err("I6", f"{pid:#x}: EVICTABLE with reason {why!r}")
            elif to == "EVICTABLE" and not lf.acked:
                rep.err("I6", f"{pid:#x}: EVICTABLE 'acked' but never ACKED")
            if to == "DELETED":
                ok = (lf.state == "EVICTABLE" and why == "gc") or \
                     (why.startswith("ground_delete") and r.get("by") == "ground_cmd")
                if not ok:
                    rep.err("I6", f"{pid:#x}: DELETED from {lf.state} by {r.get('by')} ({why})")
                for c_pid, ch in life.items():
                    if pid in ch.requires and ch.state != "DELETED":
                        rep.err("I7", f"{pid:#x} deleted while live {c_pid:#x} requires it")
            lf.state = to
            lf.state_mt = r.get("mt", 0)
            if to == "ACKED":
                lf.acked = True
        elif kind == "PIN":
            if pid in life:
                life[pid].pinned = bool(r["pinned"])
        elif kind == "PRIORITY":
            if pid in life:
                life[pid].priority = float(r["priority"])
        elif kind == "SEG_DROP":
            seg_open.pop(pid, None)
        elif kind == "QUARANTINE":
            quarantined.add(pid)
            life.pop(pid, None)
        else:
            rep.warnings.append(f"journal: unknown record type {kind!r}")
    state_bc = root / "state" / "boot_count"
    if boots and state_bc.exists():
        if int(state_bc.read_text().strip()) < boots[-1]:
            rep.err("I5", f"state/boot_count {state_bc.read_text().strip()} "
                          f"< last BOOT {boots[-1]}")
    rep.stats.update(boots=len(boots), last_boot=boots[-1] if boots else None,
                     committed=len(committed) - len(quarantined & set(committed)),
                     quarantined=len(quarantined), policy_versions=policies,
                     deleted=sum(1 for lf in life.values() if lf.state == "DELETED"))
    if seg_open:
        msg = f"{len(seg_open)} unsealed segment(s) (store stopped without recovery/seal)"
        (rep.warnings.append if allow_unsealed else lambda s: rep.err("I2", s))(msg)

    # --- I1: objects + manifests ---
    live = {pid: r for pid, r in committed.items() if pid not in quarantined}
    rows: dict[int, dict[str, Any]] = {}
    for pid, c in live.items():
        obj, man = root / c["object"], root / c["manifest"]
        if life[pid].state == "DELETED":
            if obj.exists():
                rep.err("I1", f"{pid:#x}: DELETED but its object still exists")
            if not man.exists():
                rep.err("I1", f"{pid:#x}: DELETED product lost its manifest (tombstone)")
                continue
            m, problem = verify_manifest(man.read_bytes(), pubkey)
            if problem:
                rep.err("I1", f"{pid:#x}: {problem}")
            rows[pid] = expected_row(m, c, life[pid])
            continue
        for par in life[pid].requires:
            if par not in life or life[par].state == "DELETED":
                rep.err("I7", f"{pid:#x}: required parent {par:#x} is not present")
        if not obj.exists() or not man.exists():
            rep.err("I1", f"{pid:#x}: missing {'object' if not obj.exists() else 'manifest'}")
            continue
        raw = man.read_bytes()
        if len(raw) != c["manifest_size"]:
            rep.err("I1", f"{pid:#x}: manifest size {len(raw)} != {c['manifest_size']}")
        m, problem = verify_manifest(raw, pubkey)
        if problem:
            rep.err("I1", f"{pid:#x}: {problem}")
        h = hashlib.sha256()
        size = 0
        with open(obj, "rb") as f:
            while chunk := f.read(1 << 20):
                h.update(chunk)
                size += len(chunk)
        digest = h.digest()
        if size != c["size"] or size != m.get("size"):
            rep.err("I1", f"{pid:#x}: object size {size} != commit {c['size']} / "
                          f"manifest {m.get('size')}")
        if digest != c["sha256"] or digest != m.get("sha256"):
            rep.err("I1", f"{pid:#x}: object SHA-256 does not match")
        for k in ("product_id", "acq_id", "type", "level"):
            if m.get(k) != c.get(k):
                rep.err("I1", f"{pid:#x}: manifest {k}={m.get(k)!r} != commit {c.get(k)!r}")
        if "l0" in c:
            check_segment(root, c["object"], m, rep, deep)
        rows[pid] = expected_row(m, c, life[pid])

    # --- I2: nothing on disk without a COMMIT ---
    referenced: set[str] = set()
    for pid, c in live.items():
        referenced.add(c["manifest"])
        if life[pid].state == "DELETED":
            continue
        referenced.add(c["object"])
        if "l0" in c:
            referenced.add(idx_for(c["object"]))
    if allow_unsealed:
        for s in seg_open.values():
            referenced.update({s["bin"], idx_for(s["bin"])})
    for top in ("objects", "manifests", "segments"):
        base = root / top
        if not base.exists():
            continue
        for p in base.rglob("*"):
            if p.is_file():
                rel = p.relative_to(root).as_posix()
                if rel not in referenced:
                    rep.err("I2", f"{rel} has no COMMIT")
    staging = list((root / "staging").glob("*")) if (root / "staging").exists() else []
    if staging:
        rep.warnings.append(f"staging/ holds {len(staging)} file(s) (wiped at next boot)")

    # --- I3: index equals the rebuild ---
    db = root / "index" / "index.db"
    if not db.exists():
        rep.err("I3", "index/index.db missing")
    else:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            have = {r["product_id"]: dict(r) for r in con.execute("SELECT * FROM products")}
        finally:
            con.close()
        for pid in sorted(set(have) | set(rows)):
            if pid not in have:
                rep.err("I3", f"{pid:#x}: committed but not in index.db")
                continue
            if pid not in rows:
                if pid not in live:
                    rep.err("I3", f"{pid:#x}: in index.db without a live COMMIT")
                continue
            got = dict(have[pid])
            got["quality_flags"] = json.loads(got["quality_flags"])
            got["parents"] = json.loads(got["parents"])
            for k, v in rows[pid].items():
                if k in _CACHE_COLS:
                    continue
                if got.get(k) != v:
                    rep.err("I3", f"{pid:#x}: index {k}={got.get(k)!r} != rebuilt {v!r}")
        rep.stats["index_rows"] = len(have)
    return rep


def default_root_and_key() -> tuple[str, str]:
    import os

    from orbitedge.common.config import build_service_config, repo_root
    cfg = build_service_config("oe-stored", os.environ.get("OE_PROFILE", "dev"))
    key = Path(cfg["store"]["signing_key"])
    if not key.is_absolute():
        key = repo_root() / key
    return str(cfg["store"]["root"]), str(key) + ".pub"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="oe-fsck", description=__doc__.split("\n\n")[0])
    ap.add_argument("--root", help="store root (default: config/services/oe-stored.yaml)")
    ap.add_argument("--pubkey", help="Ed25519 public key (raw 32 B); default: <signing_key>.pub")
    ap.add_argument("--deep", action="store_true", help="also CRC every L0 payload (slow)")
    ap.add_argument("--allow-unsealed", action="store_true",
                    help="unsealed segments are warnings (a crashed, not yet recovered store)")
    ap.add_argument("--json", action="store_true", help="print the report as JSON")
    a = ap.parse_args(argv)
    root, pub = default_root_and_key() if not (a.root and a.pubkey) else (a.root, a.pubkey)
    root = a.root or root
    pub = a.pubkey or pub
    pubkey = Path(pub).read_bytes() if Path(pub).exists() else None
    if not Path(root).exists():
        print(f"fsck: no store at {root}", file=sys.stderr)
        return 2
    rep = fsck(Path(root), pubkey, deep=a.deep, allow_unsealed=a.allow_unsealed)
    if pubkey is None:
        rep.warnings.append(f"public key {pub} not found: signatures not verified")
    if a.json:
        print(json.dumps(rep.to_json(), indent=2))
    else:
        for e in rep.errors:
            print(f"ERROR {e}")
        for w in rep.warnings:
            print(f"warn  {w}")
        print(f"fsck {'CLEAN' if rep.ok else 'FAILED'} {json.dumps(rep.stats)}")
    return 0 if rep.ok else 1


if __name__ == "__main__":
    sys.exit(main())
