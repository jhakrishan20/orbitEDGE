"""M8: the power-cut tooling end to end on a dev box, with kill -9 standing in for the pull.

arm -> ingest into a live store -> kill -9 mid-segment -> check (store recovers alone, fsck)
-> pull-01.json PASS -> report. Then a pull that must FAIL (a corrupted manifest) shows the
check does not pass blindly.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
import yaml
from tests.integration.store_harness import (
    BIN_DIR,
    FakeRing,
    StoreProc,
    open_segment,
    store_prereq,
)

from orbitedge.tools import powercut

pytestmark = pytest.mark.skipif(store_prereq() is not None, reason=str(store_prereq()))

ACQ = (1 << 48) | (1 << 24) | 9


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> StoreProc:
    st = StoreProc(tmp_path)
    overlay = {"services": {"oe-stored": {
        "run_dir": st.config["run_dir"], "fc": st.config["fc"],
        "store": {k: st.config["store"][k] for k in (
            "root", "signing_key", "dev_keygen", "policy_pubkey", "initial_policy")}}}}
    (tmp_path / "overlay.yaml").write_text(yaml.safe_dump(overlay))
    monkeypatch.setenv("OE_OVERLAY", str(tmp_path / "overlay.yaml"))
    monkeypatch.setenv("OE_BIN_DIR", str(BIN_DIR))
    monkeypatch.setenv("OE_POWERCUT_DIR", str(tmp_path / "powercut"))
    monkeypatch.setenv("OE_PROFILE", "dev")
    monkeypatch.setenv("OE_HK_ADDR", "127.0.0.1:9")   # discard
    return st


def test_pull_passes_after_kill9_mid_segment(env: StoreProc, tmp_path: Path) -> None:
    st = env
    ring = FakeRing(tmp_path / "ring.bin")
    d = tmp_path / "powercut"
    st.start()                                  # boot 1: the running system
    assert powercut.cmd_arm("dry run") == 0
    armed = json.loads((d / "armed.json").read_text())
    assert armed["pull"] == 1 and armed["boot_count_before"] == 1
    assert powercut.cmd_arm("again") == 1       # one pull at a time
    a = st.client("adapter")                    # ingest
    sid = open_segment(a, ring, 1, ACQ)
    for s in range(12):
        hdr, off, _ = ring.frame(1, ACQ, s, 4096)
        assert a.append_frame(sid, hdr, off, 4096)
    st.kill9()                                  # the "power pull": no seal, no clean stop
    assert powercut.cmd_check(strict=True) == 0
    res = json.loads((d / "pull-01.json").read_text())
    assert res["ok"], res["why"]
    assert res["boot_count_after"] == 2
    assert res["recovery"]["segments_recovered"] >= 1
    assert res["fsck"]["ok"] and not res["fsck"]["errors"]
    assert not (d / "armed.json").exists()
    assert (d / "pull-01.stored.log").stat().st_size > 0
    # A normal boot (nothing armed) is a no-op.
    assert powercut.cmd_check(strict=True) == 0
    assert not (d / "pull-02.json").exists()
    md = powercut.report_markdown(powercut._pulls(d))
    assert "| 1 | PASS |" in md and "1/1 pulls passed" in md


def test_pull_fails_on_a_corrupted_manifest(env: StoreProc, tmp_path: Path) -> None:
    st = env
    ring = FakeRing(tmp_path / "ring.bin")
    st.start()
    a = st.client("adapter")
    sid = open_segment(a, ring, 1, ACQ)
    for s in range(12):
        hdr, off, _ = ring.frame(1, ACQ, s, 4096)
        assert a.append_frame(sid, hdr, off, 4096)
    a.seal_segment(sid, "eoa")
    assert st.stop() == 0
    assert powercut.cmd_arm("corrupt") == 0
    # Damage a manifest behind the store's back: its signature must fail fsck (I1).
    objs = [p for p in (st.root / "manifests").rglob("*") if p.is_file()]
    assert objs
    with open(objs[0], "r+b") as f:
        f.seek(20)
        b = f.read(1)
        f.seek(20)
        f.write(bytes([b[0] ^ 0xFF]))
        f.flush()
        os.fsync(f.fileno())
    assert powercut.cmd_check(strict=True) == 1
    res = json.loads((tmp_path / "powercut" / "pull-01.json").read_text())
    assert not res["ok"]
    assert any(w.startswith("fsck") for w in res["why"]), res["why"]
    assert "FAIL" in powercut.report_markdown(powercut._pulls(tmp_path / "powercut"))


def test_evaluate_boot_count_rule() -> None:
    store = {"recovered": {"boot_count": 5}, "ready": True, "stopped_rc": 0}
    ok, why = powercut.evaluate({"boot_count_before": 4}, store, {"ok": True}, 5)
    assert ok and not why
    ok, why = powercut.evaluate({"boot_count_before": 4}, store, {"ok": True}, 6)
    assert not ok and "boot_count" in why[0]
    ok, why = powercut.evaluate({"boot_count_before": 4}, {**store, "ready": False},
                                {"ok": True}, 5)
    assert not ok and "READY" in why[0]
