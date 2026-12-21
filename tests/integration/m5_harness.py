"""M5 harness: the real chain into the real store with the real pipeline runtime.

oe-sim-fc + oe-sim-fpga + both adapters + oe-stored + oe-pipeline, each a process with an
isolated config (ports, shm names, sockets, store root, keys, signed policy). Linux only;
needs `make build` and `make scenes`.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from chain import BIN_DIR, Chain, missing_prereqs
from store_harness import base_policy, store_prereq

from orbitedge.common.config import deep_merge
from orbitedge.sdk.store_client import StoreClient
from orbitedge.tools import sign_policy
from orbitedge.tools.fsck import Report, fsck

SCENES = ("sar_maritime_12ships", "sar_empty_sea", "msi_coast_cloudy", "msi_coast_clear")


def m5_prereq(scenes: tuple[str, ...] = SCENES) -> str | None:
    return missing_prereqs(scenes) or store_prereq()


class M5Chain:
    def __init__(self, tmp: Path, overrides: dict[str, Any] | None = None,
                 policy: dict[str, Any] | None = None) -> None:
        self.tmp = tmp
        self.key = tmp / "keys" / "onboard_ed25519"
        self.key.parent.mkdir(parents=True, exist_ok=True)
        pkey = tmp / "keys" / "policy_ed25519"
        self.policy = deep_merge(base_policy(), policy or {})
        bundle = tmp / "policy.signed.cbor"
        bundle.write_bytes(sign_policy.sign(self.policy, sign_policy.load_key(pkey)))
        self.store_root = tmp / "store"
        base = {"store": {"root": str(self.store_root), "signing_key": str(self.key),
                          "dev_keygen": True, "policy_pubkey": str(pkey) + ".pub",
                          "initial_policy": str(bundle)}}
        self.ch = Chain(tmp, deep_merge(base, overrides or {}))

    @property
    def run_dir(self) -> Path:
        return self.ch.run_dir

    def start(self) -> M5Chain:
        self.ch._spawn("oe-stored", [str(BIN_DIR / "oe-stored")])
        self.ch.start()
        self.ch.wait_for(lambda: (self.run_dir / "stored-console_ro.sock").exists(), 20,
                         "store up")
        self.ch._spawn("oe-pipeline", [sys.executable, "-m", "orbitedge.pipeline"])
        self.ch.wait_for(lambda: self.pipe_hk().get("store_connected") is True, 30,
                         "pipeline connected to the store")
        return self

    def pipe_hk(self) -> dict[str, Any]:
        p = self.ch.procs.get("oe-pipeline")
        if p is not None and p.poll() is not None:
            raise RuntimeError("oe-pipeline exited:\n" + self.tail("oe-pipeline"))
        return self.ch.hk.fields("oe-pipeline")

    def tail(self, name: str, n: int = 40) -> str:
        return "\n".join(self.ch.log_text(name).splitlines()[-n:])

    def acquire(self, scene: str) -> int:
        """Acquire a scene and wait until its L0 (and CAL for SAR) is sealed."""
        ad = "oe-adapter-sar" if scene.startswith("sar") else "oe-adapter-msi"
        before = len(self.ch.events(ad, "segment_sealed"))
        acq = int(self.ch.acquire(scene)["acq_id"])
        want = 3 if scene.startswith("sar") else 1   # SAR: echo + CAL + NOISE
        try:
            self.ch.wait_for(lambda: len(self.ch.events(ad, "segment_sealed")) >= before + want,
                             120, f"{scene} sealed")
        except TimeoutError:
            raise AssertionError(f"{scene} not sealed\n--- {ad}\n{self.tail(ad)}\n"
                                 f"--- oe-stored\n{self.tail('oe-stored')}") from None
        return acq

    def wait_runs(self, n: int, timeout: float) -> dict[str, Any]:
        def done() -> bool:
            f = self.pipe_hk()
            return int(f.get("runs_completed", 0)) + int(f.get("runs_failed", 0)) >= n \
                and int(f.get("running", 1)) == 0
        try:
            self.ch.wait_for(done, timeout, f"{n} pipeline runs")
        except TimeoutError:
            raise AssertionError(f"pipeline runs not done: {self.pipe_hk()}\n"
                                 + self.tail("oe-pipeline", 60)) from None
        return self.pipe_hk()

    def client(self, role: str = "console_ro") -> StoreClient:
        return StoreClient(self.run_dir, role, timeout=60, connect_timeout=10)

    def stop(self) -> dict[str, int | None]:
        return self.ch.stop(timeout=30)

    def fsck(self) -> Report:
        return fsck(self.store_root, Path(str(self.key) + ".pub").read_bytes(), deep=True)
