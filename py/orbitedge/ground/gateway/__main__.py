"""oe-ground-gw — ground gateway (BRIEF §6.10): reassembly, verification, catalogue, ACK/NAK.

Downlink datagrams arrive from the link on link.gw_addr. Reassembly is in reassembly.py;
a complete product is verified (SHA-256 against the manifest and the EOF, Ed25519 manifest
signature with the onboard public key) and catalogued (catalogue.py) on a worker thread,
then ACKed. Missing chunks are NAKed with inclusive ranges. TCs are HMAC-signed
(common/cmdauth.py) and sent to the link's uplink port (link.ground_rx).

HK_FRAMEs from the FC (onboard HK that came down the link, M7) are passed to the console
unchanged on ground_net.console_rx, together with the gateway's own events as
{t: GW_EVENT, event, ts_wall_ns, ...} (manifest, verified, ack, nak, verify_failed).

Ground never talks to the store or the FC: only through the link.
"""
from __future__ import annotations

import os
import select
import socket
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any

import cbor2

from orbitedge.common import cmdauth
from orbitedge.common.config import get_service_config, repo_root
from orbitedge.common.hk import parse_endpoint
from orbitedge.common.service import Service
from orbitedge.contracts import ids

from .catalogue import write_item
from .reassembly import Incoming, Receiver, VerifyError


def _path(p: str) -> Path:
    q = Path(p)
    return q if q.is_absolute() else repo_root() / q


class GroundGateway(Service):
    def __init__(self) -> None:
        super().__init__(os.environ.get("OE_COMPONENT", "oe-ground-gw"))
        self.cfg = get_service_config(self.component)
        g, lk = self.cfg["ground"], self.cfg["link"]
        self.catalogue = Path(g["catalogue_dir"])
        self.catalogue.mkdir(parents=True, exist_ok=True)
        self.pubkey_path = _path(g["onboard_pubkey"])
        self.pubkey: bytes | None = None
        self.max_px = int(g["preview_max_px"])
        self.rgb = tuple(int(b) for b in g["toa_rgb_bands"])
        self.rx = Receiver(Path(g["work_dir"]), int(self.cfg["downlink_protocol"]["chunk_bytes"]),
                           int(g["max_nak_ranges"]))
        auth = self.cfg["cmd_auth"]
        self.key = cmdauth.load_key(_path(auth["hmac_key"]), create=bool(auth["dev_keygen"]))
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, int(g["socket_buffer_bytes"]))
        self.sock.bind(parse_endpoint(lk["gw_addr"]))
        self.sock.setblocking(False)
        self.uplink = parse_endpoint(lk["ground_rx"])
        gn = self.cfg.get("ground_net") or {}
        self.console = parse_endpoint(gn["console_rx"]) if gn.get("console_rx") else None
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="verify")
        self.jobs: list[tuple[Incoming, Future[Any]]] = []
        self.seq = 0
        self.c = {k: 0 for k in ("verified", "acks_sent", "naks_sent", "verify_failed",
                                 "sig_invalid", "preview_errors", "manifest_seen",
                                 "hk_frames_rx", "console_send_errors")}
        self.manifest_seen: set[int] = set()

    def mission_time_ns(self) -> int | None:
        return None   # ground: wall time only

    def hk_fields(self) -> dict[str, Any]:
        return {**self.c, **{f"rx_{k}": v for k, v in self.rx.c.items()},
                "incoming": len(self.rx.inc), "catalogued": len(self.rx.done),
                "verifying": len(self.jobs)}

    def on_poll(self, budget_s: float) -> None:
        end = time.monotonic() + budget_s
        while not self.stopping:
            self._drain()
            self._finish_jobs()
            remaining = end - time.monotonic()
            if remaining <= 0:
                return
            select.select([self.sock], [], [], min(remaining, 0.01))

    def on_stop(self) -> None:
        self.pool.shutdown(wait=True)
        self._finish_jobs()
        self.sock.close()

    # ------------------------------------------------------------------ rx
    def _drain(self) -> None:
        for _ in range(512):
            try:
                data = self.sock.recv(65535)
            except (BlockingIOError, InterruptedError):
                return
            try:
                msg = cbor2.loads(data)
            except Exception:  # noqa: BLE001 — malformed datagram: counted
                self.rx.c["malformed"] += 1
                continue
            if not isinstance(msg, dict):
                self.rx.c["malformed"] += 1
                continue
            if msg.get("t") == "HK_FRAME":
                self.c["hk_frames_rx"] += 1
                self._console_raw(data)
                continue
            self.seq += 1
            if msg.get("t") == ids.PKT_MANIFEST:
                pid = msg.get("product_id")
                if isinstance(pid, int) and pid not in self.manifest_seen:
                    self.manifest_seen.add(pid)
                    self.c["manifest_seen"] += 1
                    self.log.info("gw_manifest", code="OE-GW-MANIFEST", product_id=pid,
                                  seq=self.seq)
                    self._console_event("manifest", product_id=pid)
            for action in self.rx.on_packet(msg):
                self._act(action)

    def _act(self, action: tuple[Any, ...]) -> None:
        kind = action[0]
        if kind == "ack":
            self._send_tc({"t": ids.TC_ACK, "product_id": action[1], "sha256": action[2]})
            self.c["acks_sent"] += 1
            self.log.info("gw_ack_sent", code="OE-GW-ACK", product_id=action[1], repeat=True)
            self._console_event("ack", product_id=action[1], repeat=True)
        elif kind == "nak":
            self._send_tc({"t": ids.TC_NAK, "product_id": action[1], "missing": action[2]})
            self.c["naks_sent"] += 1
            n = sum(b - a + 1 for a, b in action[2]) if action[2] else 0
            self.log.info("gw_nak_sent", code="OE-GW-NAK", product_id=action[1],
                          ranges=len(action[2]), chunks=n)
            self._console_event("nak", product_id=action[1], chunks=n)
        elif kind == "verify":
            inc, eof_sha = action[1], action[2]
            self.jobs.append((inc, self.pool.submit(self._verify, inc, eof_sha)))

    def _console_raw(self, data: bytes) -> None:
        if self.console is None:
            return
        try:
            self.sock.sendto(data, self.console)
        except OSError:
            self.c["console_send_errors"] += 1

    def _console_event(self, event: str, **fields: Any) -> None:
        if self.console is not None:
            self._console_raw(cbor2.dumps({"t": "GW_EVENT", "event": event,
                                           "ts_wall_ns": time.time_ns(), **fields}))

    def _send_tc(self, msg: dict[str, Any]) -> None:
        try:
            self.sock.sendto(cbor2.dumps(cmdauth.sign(self.key, msg)), self.uplink)
        except OSError as e:
            self.log.warn("gw_uplink_send_failed", error=str(e))

    # ------------------------------------------------------------------ verification
    def _verify(self, inc: Incoming, eof_sha: bytes) -> dict[str, Any]:
        if self.pubkey is None:
            self.pubkey = self.pubkey_path.read_bytes()
        v = self.rx.verify(inc, eof_sha, self.pubkey)
        item, perr = write_item(self.catalogue, v.manifest, v.manifest_raw, v.data_path,
                                v.sha256, sorted(inc.pass_ids), self.max_px,
                                (self.rgb[0], self.rgb[1], self.rgb[2]))
        return {"v": v, "item": item, "preview_error": perr}

    def _finish_jobs(self) -> None:
        keep = []
        for inc, fut in self.jobs:
            if not fut.done():
                keep.append((inc, fut))
                continue
            try:
                r = fut.result()
            except VerifyError as e:
                self.c["verify_failed"] += 1
                if e.kind == "signature":
                    self.c["sig_invalid"] += 1
                self.log.warn("gw_verify_failed", code="OE-GW-VERIFY", product_id=inc.product_id,
                              kind=e.kind, error=str(e))
                self._console_event("verify_failed", product_id=inc.product_id, kind=e.kind)
                for a in self.rx.failed(inc, e.kind):
                    self._act(a)
                continue
            except Exception as e:  # noqa: BLE001 — e.g. disk trouble: ask again later
                self.c["verify_failed"] += 1
                self.log.error("gw_catalogue_failed", code="OE-GW-VERIFY",
                               product_id=inc.product_id, error=f"{type(e).__name__}: {e}")
                inc.verifying = False
                continue
            v = r["v"]
            self.rx.verified(v)
            self.c["verified"] += 1
            if r["preview_error"]:
                self.c["preview_errors"] += 1
                self.log.warn("gw_preview_failed", product_id=v.product_id,
                              error=r["preview_error"])
            self.log.info("gw_product_verified", code="OE-GW-VERIFIED", product_id=v.product_id,
                          type=v.manifest["type"], product_level=v.manifest["level"],
                          acq_id=v.manifest["acq_id"], size=v.manifest["size"], seq=self.seq,
                          passes=sorted(inc.pass_ids), preview="preview" in r["item"]["assets"])
            self._console_event("verified", product_id=v.product_id, type=v.manifest["type"],
                                level=v.manifest["level"], acq_id=v.manifest["acq_id"],
                                size=v.manifest["size"], passes=sorted(inc.pass_ids),
                                item_id=r["item"]["id"])
            self._send_tc({"t": ids.TC_ACK, "product_id": v.product_id, "sha256": v.sha256})
            self.c["acks_sent"] += 1
            self._console_event("ack", product_id=v.product_id, repeat=False)
        self.jobs = keep


def main() -> int:
    return GroundGateway().run()


if __name__ == "__main__":
    raise SystemExit(main())
