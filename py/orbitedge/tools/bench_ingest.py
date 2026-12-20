"""Sustained L0 write rate of oe-stored (M3 gate; M8 repeats it on the Jetson).

Spawns oe-stored on a scratch store, then pushes frames through the real adapter-role
protocol (ring fd + offsets over SOCK_SEQPACKET) as fast as the store acknowledges them,
alternating SAR echo (1,064,960 B) and MSI line (3,670,016 B) blocks, sealing a segment
every --seal-mb. The rate includes the seal fsync + SHA + manifest + journal COMMIT.
Linux only.

    python -m orbitedge.tools.bench_ingest --bin build/bin --mb 2048 [--o-direct off]
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import subprocess
import tempfile
import time
from pathlib import Path

from orbitedge.common.config import build_service_config, deep_merge
from orbitedge.contracts import ids
from orbitedge.contracts.frame import FrameHeader
from orbitedge.sdk.store_client import StoreClient

SAR_BLOCK = 1_064_960
MSI_BLOCK = 3_670_016


def _port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    p = int(s.getsockname()[1])
    s.close()
    return p


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="oe-bench-ingest")
    ap.add_argument("--bin", default="build/bin")
    ap.add_argument("--mb", type=int, default=2048, help="payload MiB to write")
    ap.add_argument("--seal-mb", type=int, default=256, help="seal a segment every N MiB")
    ap.add_argument("--dir", help="scratch directory (default: a temp dir)")
    ap.add_argument("--o-direct", choices=["on", "off"], default="on")
    a = ap.parse_args(argv)

    work = Path(a.dir or tempfile.mkdtemp(prefix="oe_bench_"))
    work.mkdir(parents=True, exist_ok=True)
    import yaml

    from orbitedge.common.config import repo_root
    from orbitedge.tools import sign_policy
    pol = yaml.safe_load((repo_root() / "config/policy/mission-policy.yaml").read_text())
    (work / "policy.cbor").write_bytes(
        sign_policy.sign(pol, sign_policy.load_key(work / "policy_key")))
    cfg = deep_merge(build_service_config("oe-stored", "dev"), {
        "run_dir": str(work / "run"),
        "fc": {"endpoints": {"oe-stored": f"127.0.0.1:{_port()}"}},
        "store": {"root": str(work / "store"), "signing_key": str(work / "key"),
                  "dev_keygen": True, "o_direct": a.o_direct == "on",
                  "policy_pubkey": str(work / "policy_key.pub"),
                  "initial_policy": str(work / "policy.cbor")}})
    env = dict(os.environ, OE_CONFIG_JSON=json.dumps(cfg), OE_HK_ADDR=f"127.0.0.1:{_port()}")
    log = open(work / "oe-stored.log", "wb")  # noqa: SIM115
    proc = subprocess.Popen([str(Path(a.bin) / "oe-stored")], env=env, stdout=log,
                            stderr=subprocess.STDOUT)
    try:
        c = StoreClient(work / "run", "adapter", timeout=120, connect_timeout=20)
        ring = work / "ring"
        ring.write_bytes(os.urandom(SAR_BLOCK + MSI_BLOCK))
        fd = os.open(ring, os.O_RDONLY)
        total = a.mb << 20
        written, seq, acq, frames = 0, 0, 1, 0
        sids = {s: c.open_segment(s, acq, fd, "bench") for s in (1, 2)}
        since_seal = 0
        t0 = time.monotonic()
        while written < total:
            for stream, size, off in ((ids.OE_STREAM_SAR0, SAR_BLOCK, 0),
                                      (ids.OE_STREAM_MSI0, MSI_BLOCK, SAR_BLOCK)):
                seq += 1
                fh = FrameHeader(stream_id=stream, kind=1, sample_fmt=1, t_start_ns=seq,
                                 t_end_ns=seq, seq_first=seq, seq_last=seq, acq_id=acq,
                                 payload_bytes=size, time_base_version=1)
                c.append_frame(sids[stream], fh.pack(), off, size)
                written += size
                since_seal += size
                frames += 1
            if since_seal >= a.seal_mb << 20:
                for s in sids.values():
                    c.seal_segment(s, "eoa")
                acq += 1
                sids = {s: c.open_segment(s, acq, fd, "bench") for s in (1, 2)}
                since_seal = 0
        for s in sids.values():
            c.seal_segment(s, "eoa")
        dt = time.monotonic() - t0
        os.close(fd)
        c.close()
        mbps = written / dt / (1 << 20)
        need = (SAR_BLOCK * 5000 / 256 + MSI_BLOCK * 1960 / 128) / (1 << 20)
        print(json.dumps({"payload_mib": written >> 20, "frames": frames, "seconds": round(dt, 2),
                          "mib_per_s": round(mbps, 1), "o_direct": a.o_direct,
                          "required_at_rate_1_mib_per_s": round(need, 1),
                          "headroom_x": round(mbps / need, 2), "dir": str(work)}))
    finally:
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=60)
        log.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
