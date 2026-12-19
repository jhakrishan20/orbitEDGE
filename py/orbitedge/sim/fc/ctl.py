"""oe-sim-fc control CLI (dev): trigger an acquisition or read the FC status.

    python -m orbitedge.sim.fc.ctl acquire sar_maritime_12ships
    python -m orbitedge.sim.fc.ctl status

Talks to the FC's sim-only control port (fc.ctrl_addr in config/services/common.yaml).
"""
from __future__ import annotations

import argparse
import json
import socket
import sys

import cbor2

from orbitedge.common.config import build_service_config
from orbitedge.common.hk import parse_endpoint


def request(addr: str, msg: dict, timeout: float = 5.0) -> dict:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    try:
        s.sendto(cbor2.dumps(msg), parse_endpoint(addr))
        reply = cbor2.loads(s.recvfrom(65535)[0])
    finally:
        s.close()
    return reply if isinstance(reply, dict) else {"t": "SIM_ERROR", "err": "bad reply"}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="oe-sim-fc-ctl")
    ap.add_argument("--profile", default="dev")
    sub = ap.add_subparsers(dest="cmd", required=True)
    acq = sub.add_parser("acquire", help="command an acquisition now (after the FC lead time)")
    acq.add_argument("scene")
    sub.add_parser("status", help="mission time, clock rate, active acquisitions")
    args = ap.parse_args(argv)

    addr = build_service_config("oe-sim-fc", args.profile)["fc"]["ctrl_addr"]
    msg = {"t": "SIM_ACQUIRE", "scene": args.scene} if args.cmd == "acquire" else {
        "t": "SIM_STATUS"}
    try:
        reply = request(addr, msg)
    except TimeoutError:
        sys.stderr.write(f"no answer from oe-sim-fc at {addr} (is the chain up?)\n")
        return 1
    print(json.dumps(reply, sort_keys=True))
    return 0 if not str(reply.get("t", "")).endswith("ERROR") else 1


if __name__ == "__main__":
    raise SystemExit(main())
