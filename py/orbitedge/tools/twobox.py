"""oe-twobox — overlays for the two-box demo (BRIEF §11 M8): onboard on the Jetson, ground
(oe-ground-gw + oe-console) on the laptop.

Every UDP endpoint in config is one "host:port" string: the receiver binds it, the sender
sends to it. Across two boxes the two sides need different values, so this writes one
overlay per box from the two IP addresses:

  onboard.yaml (Jetson)  binds what the laptop sends to on 0.0.0.0; sends to the laptop IP
  ground.yaml  (laptop)  binds what the Jetson sends to on 0.0.0.0; sends to the Jetson IP

    python -m orbitedge.tools.twobox --jetson 192.168.1.50 --laptop 192.168.1.20 --out DIR
        [--keys DIR]   where the laptop keeps the Jetson's onboard_ed25519.pub + cmd_hmac.key
                       (deploy/jetson/export-ground-keys.sh); default: DIR/keys

Ports crossing the network (open them in any firewall):
  Jetson in : UDP 52021 (uplink TCs), 52002 / 52022 / 52023 / 52024 (sim control ports)
  laptop in : UDP 52030 (downlink datagrams), 52040 (FC debug HK); TCP 8080 (console)
The space link itself stays simulated by oe-sim-link on the Jetson (rate cap, loss, passes);
only its two ends are on different machines.
"""
from __future__ import annotations

import argparse
import ipaddress
from pathlib import Path
from typing import Any

import yaml

from orbitedge.common.config import build_service_config
from orbitedge.common.hk import parse_endpoint

ONBOARD_ONLY = ["oe-ground-gw", "oe-console"]


def _port(addr: str) -> int:
    return int(parse_endpoint(addr)[1])


def overlays(jetson: str, laptop: str, keys_dir: str) -> tuple[dict[str, Any], dict[str, Any]]:
    for ip in (jetson, laptop):
        ipaddress.ip_address(ip)   # raises on a typo
    c = build_service_config("supervisor", "dev")
    lk, fc, gn = c["link"], c["fc"], c["ground_net"]
    fpga = build_service_config("oe-sim-fpga", "dev")["sim_fpga"]["ctrl_addr"]
    dbg = build_service_config("oe-sim-fc", "dev")["fc_sim"]["hk_debug_addr"]

    def on(addr: str, host: str) -> str:
        return f"{host}:{_port(addr)}"

    onboard = {
        "common": {
            "link": {"ground_rx": on(lk["ground_rx"], "0.0.0.0"),
                     "ctrl_addr": on(lk["ctrl_addr"], "0.0.0.0"),
                     "gw_addr": on(lk["gw_addr"], laptop)},
            "fc": {"ctrl_addr": on(fc["ctrl_addr"], "0.0.0.0")},
            "ground_net": {"supervisor_ctrl": on(gn["supervisor_ctrl"], "0.0.0.0")},
        },
        "services": {
            "supervisor": {"exclude": ONBOARD_ONLY},
            "oe-sim-fpga": {"sim_fpga": {"ctrl_addr": on(fpga, "0.0.0.0")}},
            "oe-sim-fc": {"fc_sim": {"hk_debug_addr": on(dbg, laptop)}},
        },
    }
    ground = {
        "common": {
            "link": {"gw_addr": on(lk["gw_addr"], "0.0.0.0"),
                     "ground_rx": on(lk["ground_rx"], jetson),
                     "ctrl_addr": on(lk["ctrl_addr"], jetson)},
            "fc": {"ctrl_addr": on(fc["ctrl_addr"], jetson)},
            "ground_net": {"supervisor_ctrl": on(gn["supervisor_ctrl"], jetson)},
            "cmd_auth": {"hmac_key": f"{keys_dir}/cmd_hmac.key", "dev_keygen": False},
        },
        "services": {
            "oe-ground-gw": {"ground": {"onboard_pubkey": f"{keys_dir}/onboard_ed25519.pub"}},
            "oe-console": {"console": {"fpga_ctrl": on(fpga, jetson)},
                           "fc_sim": {"hk_debug_addr": on(dbg, "0.0.0.0")}},
        },
    }
    return onboard, ground


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="oe-twobox", description=__doc__.split("\n\n")[0])
    ap.add_argument("--jetson", required=True, help="Jetson IP address (as the laptop sees it)")
    ap.add_argument("--laptop", required=True, help="laptop IP address (as the Jetson sees it)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--keys", help="laptop-side key directory (default: <out>/keys)")
    a = ap.parse_args(argv)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    keys = a.keys or str((out / "keys").resolve().as_posix())
    onboard, ground = overlays(a.jetson, a.laptop, keys)
    head = f"# oe-twobox: Jetson {a.jetson}, laptop {a.laptop}\n"
    (out / "onboard.yaml").write_text(head + yaml.safe_dump(onboard, sort_keys=True))
    (out / "ground.yaml").write_text(head + yaml.safe_dump(ground, sort_keys=True))
    print(f"wrote {out / 'onboard.yaml'} (Jetson: /etc/orbitedge/overlay.yaml) and "
          f"{out / 'ground.yaml'} (laptop: OE_OVERLAY for scripts/ground-up.sh)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
