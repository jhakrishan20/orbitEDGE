"""M6 harness: oe-sim-fc + oe-stored + oe-downlink + oe-sim-link + oe-ground-gw, each a real
process with an isolated config (ports, sockets, store root, keys, policy, state files).
Products are committed through the real store API (plugin role), so the downlink sees
exactly what a pipeline would leave. Linux only; needs `make build`.
"""
from __future__ import annotations

import hashlib
import json
import os
import signal
import sys
import time
from pathlib import Path
from typing import Any

import cbor2
from chain import BIN_DIR, Chain
from store_harness import base_policy, store_prereq

from orbitedge.common.config import deep_merge
from orbitedge.sdk.store_client import StoreClient
from orbitedge.tools import sign_policy
from orbitedge.tools.fsck import Report, fsck, read_journal

MiB = 1 << 20


def m6_prereq() -> str | None:
    return store_prereq()


class M6Rig:
    def __init__(self, tmp: Path, overrides: dict[str, Any] | None = None,
                 policy: dict[str, Any] | None = None, time_accel: float = 5.0) -> None:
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
                          "initial_policy": str(bundle)},
                "fc_sim": {"time_accel": time_accel},
                "ground": {"onboard_pubkey": str(self.key) + ".pub"}}
        self.ch = Chain(tmp, deep_merge(base, overrides or {}))
        self.catalogue = Path(self.ch.overrides["ground"]["catalogue_dir"])
        self.written: dict[int, bytes] = {}   # product_id -> sha256 of what was committed

    # ------------------------------------------------------------------ lifecycle
    @property
    def run_dir(self) -> Path:
        return self.ch.run_dir

    def start(self) -> M6Rig:
        ch = self.ch
        ch._spawn("oe-sim-fc", [sys.executable, "-m", "orbitedge.sim.fc"])
        ch._spawn("oe-stored", [str(BIN_DIR / "oe-stored")])
        ch.wait_for(lambda: (self.run_dir / "stored-console_ro.sock").exists(), 20, "store up")
        ch._spawn("oe-sim-link", [sys.executable, "-m", "orbitedge.sim.link"])
        ch._spawn("oe-ground-gw", [sys.executable, "-m", "orbitedge.ground.gateway"])
        self.start_downlink()
        ch.wait_for(lambda: self.hk("oe-sim-link").get("time_valid") is True, 20, "link has time")
        ch.wait_for(lambda: "verified" in self.hk("oe-ground-gw"), 20, "gateway up")
        return self

    def start_downlink(self) -> None:
        self.ch._spawn("oe-downlink", [sys.executable, "-m", "orbitedge.downlink"])
        # _spawn truncates the log; keep earlier runs readable
        self.ch.wait_for(lambda: self.hk("oe-downlink").get("store_connected") is True
                         and self.hk("oe-downlink").get("time_valid") is True, 20,
                         "downlink connected")

    def kill9_downlink(self) -> None:
        p = self.ch.procs["oe-downlink"]
        log = self.ch.logs["oe-downlink"]
        p.send_signal(signal.SIGKILL)
        p.wait()
        log.rename(log.with_name(f"oe-downlink.{time.monotonic_ns()}.log"))
        self.ch.hk.latest.pop("oe-downlink", None)

    def hk(self, name: str) -> dict[str, Any]:
        p = self.ch.procs.get(name)
        if p is not None and p.poll() is not None:
            raise RuntimeError(f"{name} exited rc={p.returncode}:\n{self.tail(name)}")
        return self.ch.hk.fields(name)

    def tail(self, name: str, n: int = 40) -> str:
        return "\n".join(self.ch.log_text(name).splitlines()[-n:])

    def events(self, name: str, event: str) -> list[dict[str, Any]]:
        return self.ch.events(name, event)

    def stop(self) -> dict[str, int | None]:
        return self.ch.stop()

    def fsck(self) -> Report:
        return fsck(self.store_root, Path(str(self.key) + ".pub").read_bytes())

    def client(self, role: str) -> StoreClient:
        return StoreClient(self.run_dir, role, timeout=30.0, connect_timeout=5.0)

    # ------------------------------------------------------------------ products
    def commit(self, type: str, level: str, data: bytes, acq_id: int = 1,
               priority: float | None = None) -> int:
        with self.client("plugin") as st:
            h, fd = st.begin_product(type, level, acq_id, component="test:m6")
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            sha = hashlib.sha256(data).digest()
            pid = st.commit(h, sha, {})
        self.written[pid] = sha
        if priority is not None:
            with self.client("pipeline") as p:
                p.set_priority(pid, priority, "test")
        return pid

    def alert(self, n_chips: int = 6, px: int = 64) -> bytes:
        chips = [os.urandom(px * px) for _ in range(n_chips)]
        return cbor2.dumps({"detections": [{"i": i} for i in range(n_chips)],
                            "n_detections": n_chips, "chip_px": px, "chip_dtype": "uint8",
                            "chips": chips})

    # ------------------------------------------------------------------ sim control
    def add_pass(self, in_s: float, duration_s: float, rate: float,
                 uplink_latency_ms: float = 20.0) -> dict[str, Any]:
        r = self.ch.ctrl(self.ch.fc_ctrl, {"t": "SIM_ADD_PASS", "in_s": in_s,
                                           "duration_s": duration_s, "rate_bytes_per_s": rate,
                                           "uplink_latency_ms": uplink_latency_ms})
        assert r.get("t") == "SIM_ADD_PASS_OK", r
        return r

    def link(self, **msg: Any) -> dict[str, Any]:
        r = self.ch.ctrl(self.ch.link_ctrl, msg)
        assert r.get("t") == "SIM_LINK_OK", r
        return r

    def mission_now(self) -> int:
        return int(self.ch.ctrl(self.ch.fc_ctrl, {"t": "SIM_STATUS"})["mission_time_ns"])

    def wait_passes(self, n: int, timeout: float) -> None:
        self.ch.wait_for(lambda: self.hk("oe-downlink").get("passes_completed", 0) >= n,
                         timeout, f"{n} passes completed")

    # ------------------------------------------------------------------ ground side
    def verified(self) -> list[dict[str, Any]]:
        return self.events("oe-ground-gw", "gw_product_verified")

    def verified_ids(self) -> list[int]:
        return [int(e["product_id"]) for e in self.verified()]

    def item(self, pid: int) -> tuple[dict[str, Any], Path]:
        for line in (self.catalogue / "index.jsonl").read_text().splitlines():
            rec = json.loads(line)
            if rec["product_id"] == pid:
                d = self.catalogue / rec["path"]
                return json.loads((d / "item.json").read_text()), d
        raise KeyError(pid)

    def ground_sha(self, pid: int) -> bytes:
        item, d = self.item(pid)
        return hashlib.sha256((d / item["assets"]["data"]["href"]).read_bytes()).digest()

    def states(self) -> dict[int, str]:
        with self.client("console_ro") as ro:
            return {int(r["product_id"]): r["state"] for r in ro.query(limit=500)}

    def history(self, pid: int) -> list[str]:
        """The product's states in journal order (from the store's own log)."""
        out = []
        for rec in read_journal(self.store_root, Report()):
            if rec.get("r") == "STATE" and int(rec.get("product_id", -1)) == pid:
                out.append(str(rec["to"]))
        return out


def wait(pred: Any, timeout: float, what: str, every: float = 0.05) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return
        time.sleep(every)
    raise TimeoutError(f"timed out waiting for {what}")

