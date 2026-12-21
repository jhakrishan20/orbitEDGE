"""M3: the real chain into the real store — sim FC + FPGA + C2 adapters + oe-stored.

Every block the FPGA produced is stored exactly once in L0/CAL products of its acquisition,
byte-identical to the scene payload (SHA-256 per block); fsck (I1–I5, deep) is clean after
a clean stop; restarting the store mid-acquisition loses nothing the adapters keep re-sending.
"""
from __future__ import annotations

import hashlib
import os
import struct
from pathlib import Path

import pytest
from chain import BIN_DIR, Chain, missing_prereqs, scene_blocks
from store_harness import base_policy, store_prereq

from orbitedge.sdk.store_client import StoreClient
from orbitedge.tools import sign_policy
from orbitedge.tools.fsck import fsck

SAR = "sar_maritime_12ships"
MSI = "msi_coast_clear"
_why = missing_prereqs((SAR, MSI)) or store_prereq()
pytestmark = pytest.mark.skipif(bool(_why), reason=_why or "")


def _stored_blocks(root: Path, c: StoreClient, acq: int) -> list[tuple[int, str]]:
    """(seq, sha256 of payload) of every frame stored for an acquisition."""
    out = []
    for row in c.query(acq_id=acq):
        if row["level"] not in ("L0", "CAL"):
            continue
        _m, _raw, fd = c.open(row["product_id"])
        path = os.readlink(f"/proc/self/fd/{fd}")
        os.close(fd)
        data = Path(path).read_bytes()
        idx = Path(path[:-4] + ".idx").read_bytes()
        for i in range(0, len(idx), 56):
            off, seq, _sl, _t0, _t1, ln = struct.unpack_from("<QQQQQI", idx, i)
            out.append((seq, hashlib.sha256(data[off + 88: off + 88 + ln]).hexdigest()))
    return sorted(out)


def _run(tmp: Path, restart_store: bool) -> None:
    key = tmp / "keys" / "k"
    key.parent.mkdir(parents=True)
    pkey = tmp / "keys" / "policy"
    (tmp / "policy.cbor").write_bytes(sign_policy.sign(base_policy(), sign_policy.load_key(pkey)))
    ch = Chain(tmp, {"store": {"root": str(tmp / "store"), "signing_key": str(key),
                               "dev_keygen": True, "policy_pubkey": str(pkey) + ".pub",
                               "initial_policy": str(tmp / "policy.cbor")}})
    ch._spawn("oe-stored", [str(BIN_DIR / "oe-stored")])
    ch.start()
    try:
        ch.wait_for(lambda: (tmp / "run" / "stored-console_ro.sock").exists(), 20, "store up")
        acqs = []
        for scene in (SAR, MSI):
            acqs.append((scene, ch.acquire(scene)["acq_id"]))
            if restart_store and scene == SAR:
                ch.wait_for(lambda: ch.hk.fields("oe-stored").get("frames", 0) > 5, 60,
                            "SAR frames stored")
                p = ch.procs["oe-stored"]
                p.kill()
                p.wait()
                ch._spawn("oe-stored", [str(BIN_DIR / "oe-stored")])
            ad = "oe-adapter-sar" if scene == SAR else "oe-adapter-msi"
            try:
                ch.wait_for(lambda a=ad, s=scene: len(ch.events(a, "segment_sealed")) >=
                            (3 if s == SAR else 1), 90, f"{scene} sealed")
            except TimeoutError:
                tail = lambda n: "\n".join(ch.log_text(n).splitlines()[-25:])  # noqa: E731
                raise AssertionError(f"{scene} not sealed\n--- {ad}\n{tail(ad)}\n"
                                     f"--- oe-stored\n{tail('oe-stored')}") from None
        f = ch.hk.fields("oe-sim-fpga")
        rings = f["rings"]  # FPGA HK is per ring (BRIEF §6.12); I8 for each
        for name in ("sar0", "msi0"):
            r = rings[name]
            assert r["blocks_dropped"] == 0, (name, r)
            assert r["blocks_produced"] == r["blocks_generated"] > 0, (name, r)
        with StoreClient(tmp / "run", "console_ro", connect_timeout=10) as c:
            for scene, acq in acqs:
                want = sorted(b["sha256"] for b in scene_blocks(scene))
                got = _stored_blocks(tmp / "store", c, acq)
                assert len({s for s, _ in got}) == len(got), "a block stored twice"
                assert sorted(h for _, h in got) == want, f"{scene}: stored blocks differ"
    finally:
        codes = ch.stop()
    assert codes.get("oe-stored") == 0, ch.log_text("oe-stored")[-3000:]
    rep = fsck(tmp / "store", Path(str(key) + ".pub").read_bytes(), deep=True)
    assert rep.ok, rep.errors[:10]


def test_chain_into_store(tmp_path: Path) -> None:
    _run(tmp_path, restart_store=False)


def test_chain_store_killed_mid_acquisition(tmp_path: Path) -> None:
    _run(tmp_path, restart_store=True)
