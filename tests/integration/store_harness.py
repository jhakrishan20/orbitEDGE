"""Harness for store tests: a real oe-stored process on a private root, run_dir, key and
FC port, plus a file-backed "ring" (the adapter role passes a ring fd and payload offsets;
the store only needs a mappable fd, so a regular file stands in for the shm ring).
Linux only (SOCK_SEQPACKET + SCM_RIGHTS); needs `make build`.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from orbitedge.common.config import build_service_config, deep_merge, repo_root
from orbitedge.contracts.frame import FrameHeader
from orbitedge.sdk.store_client import StoreClient
from orbitedge.tools import sign_policy

ROOT = repo_root()
BIN_DIR = Path(os.environ.get("OE_BIN_DIR", ROOT / "build" / "bin"))
STORED = BIN_DIR / "oe-stored"


def store_prereq() -> str | None:
    if sys.platform != "linux":
        return "needs Linux (SOCK_SEQPACKET + SCM_RIGHTS)"
    if not STORED.exists():
        return f"{STORED} not built (run `make build`)"
    return None


def _free_udp_port() -> int:
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    port = int(s.getsockname()[1])
    s.close()
    return port


class StoreProc:
    """oe-stored with an isolated config. start() waits for `store_ready` in its log."""

    def __init__(self, tmp: Path, overrides: dict[str, Any] | None = None,
                 policy: dict[str, Any] | None = None) -> None:
        self.tmp = tmp
        self.run_dir = tmp / "run"
        self.root = tmp / "store"
        self.key = tmp / "keys" / "onboard_ed25519"
        self.key.parent.mkdir(parents=True, exist_ok=True)
        # A private policy key and an initial signed policy (BRIEF §6.8).
        self.policy_key = tmp / "keys" / "policy_ed25519"
        self.policy_seed = sign_policy.load_key(self.policy_key)
        self.policy = deep_merge(base_policy(), policy or {})
        self.policy_bundle = tmp / "policy.signed.cbor"
        self.policy_bundle.write_bytes(sign_policy.sign(self.policy, self.policy_seed))
        base = {
            "run_dir": str(self.run_dir),
            "fc": {"endpoints": {"oe-stored": f"127.0.0.1:{_free_udp_port()}"}},
            "store": {"root": str(self.root), "signing_key": str(self.key), "dev_keygen": True,
                      "policy_pubkey": str(self.policy_key) + ".pub",
                      "initial_policy": str(self.policy_bundle)},
        }
        self.config = deep_merge(deep_merge(build_service_config("oe-stored", "dev"), base),
                                 overrides or {})
        self.proc: subprocess.Popen[bytes] | None = None
        self.starts = 0
        self.log_path = tmp / "oe-stored.log"

    @property
    def pubkey(self) -> bytes:
        return Path(str(self.key) + ".pub").read_bytes()

    def spawn(self, env_extra: dict[str, str] | None = None) -> None:
        env = dict(os.environ)
        env.update({"OE_COMPONENT": "oe-stored", "OE_CONFIG_JSON": json.dumps(self.config),
                    "OE_HK_ADDR": f"127.0.0.1:{_free_udp_port()}", "OE_HK_PERIOD_MS": "200"})
        env.pop("OE_FAULT_CRASH_POINT", None)
        env.pop("OE_FAULT_CRASH_NTH", None)
        env.update(env_extra or {})
        self.starts += 1
        log = open(self.log_path, "ab")  # noqa: SIM115 - owned by the child
        log.write(f'{{"event":"_harness_start","n":{self.starts}}}\n'.encode())
        log.flush()
        self.proc = subprocess.Popen([str(STORED)], env=env, stdout=log, stderr=subprocess.STDOUT)
        log.close()

    def wait_ready(self, timeout: float = 20.0) -> dict[str, Any]:
        """Wait for this start's store_ready; return its store_recovered report."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            ev = self.events_this_start()
            rec = [e for e in ev if e.get("event") == "store_recovered"]
            if any(e.get("event") == "store_ready" for e in ev):
                return rec[-1] if rec else {}
            assert self.proc is not None
            if self.proc.poll() is not None:
                raise RuntimeError(f"oe-stored exited rc={self.proc.returncode} before ready:\n"
                                   + self.log_tail())
            time.sleep(0.02)
        raise TimeoutError("oe-stored not ready:\n" + self.log_tail())

    def start(self, env_extra: dict[str, str] | None = None) -> dict[str, Any]:
        self.spawn(env_extra)
        return self.wait_ready()

    def events_this_start(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if not self.log_path.exists():
            return out
        for line in self.log_path.read_text(errors="replace").splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if rec.get("event") == "_harness_start":
                out = []
            out.append(rec)
        return out

    def log_tail(self, n: int = 40) -> str:
        if not self.log_path.exists():
            return ""
        return "\n".join(self.log_path.read_text(errors="replace").splitlines()[-n:])

    def kill9(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGKILL)
        if self.proc:
            self.proc.wait()

    def stop(self, timeout: float = 20.0) -> int | None:
        """SIGTERM; returns the exit code (None = hung and had to be killed)."""
        if not self.proc:
            return 0
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
        try:
            return self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
            return None

    def client(self, role: str, timeout: float = 30.0) -> StoreClient:
        return StoreClient(self.run_dir, role, timeout=timeout, connect_timeout=5.0)


def base_policy() -> dict[str, Any]:
    import yaml
    return dict(yaml.safe_load((ROOT / "config/policy/mission-policy.yaml").read_text()))


def signed(store: StoreProc, changes: dict[str, Any]) -> bytes:
    """A bundle of the store's current policy with `changes`, signed with its key."""
    return sign_policy.sign(deep_merge(store.policy, changes), store.policy_seed)


class FakeRing:
    """A file the adapter-role client passes as its ring fd; payloads live at offsets."""

    def __init__(self, path: Path, slots: int = 16, slot_size: int = 65536) -> None:
        self.path = path
        self.slots = slots
        self.slot_size = slot_size
        rnd = os.urandom(slots * slot_size)
        path.write_bytes(rnd)
        self.data = rnd

    def fd(self) -> int:
        return os.open(self.path, os.O_RDONLY)

    def frame(self, stream_id: int, acq_id: int, seq: int, length: int,
              flags: int = 0) -> tuple[bytes, int, bytes]:
        """(88-byte header, ring offset, payload bytes) for a frame at slot seq % slots."""
        off = (seq % self.slots) * self.slot_size
        fh = FrameHeader(stream_id=stream_id, kind=1, sample_fmt=1, t_start_ns=1_000 + seq * 100,
                         t_end_ns=1_000 + seq * 100 + 99, seq_first=seq, seq_last=seq,
                         dims=(length, 1, 1), acq_id=acq_id, quality_flags=flags,
                         payload_bytes=length, ring_slot=seq % self.slots, time_base_version=1)
        return fh.pack(), off, self.data[off: off + length]


def open_segment(c: StoreClient, ring: FakeRing, stream_id: int, acq_id: int) -> int:
    fd = ring.fd()
    try:
        return c.open_segment(stream_id, acq_id, fd, ring.path.name)
    finally:
        os.close(fd)


def product_idx_seqs(store_root: Path, c: StoreClient, product_id: int) -> list[int]:
    """Seq numbers stored in an L0 product (read from its .idx via the object path)."""
    import struct
    _m, _raw, fd = c.open(product_id)
    try:
        path = os.readlink(f"/proc/self/fd/{fd}")
    finally:
        os.close(fd)
    raw = Path(path[:-4] + ".idx").read_bytes()
    return [struct.unpack_from("<QQ", raw, i)[1] for i in range(0, len(raw), 56)]
