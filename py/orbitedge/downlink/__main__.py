"""oe-downlink — pass planner, chunker, transfer with bitmap resume, ACK/NAK (BRIEF §6.10).

* Mission time from FC TIME; passes from FC CONTACT_PLAN; link lock from LINK_STATUS (the
  sim link's radio status, relayed by the FC).
* At AOS the planner (planner.py) orders eligible products (STORED / QUEUED) and packs them
  into rate x (los - aos) x pass_fill. Packets go to the FC (fc.dl_rx_addr), paced by a
  token bucket at the pass rate in *mission* time, only while the link reports lock.
* Lifecycle (§6.7, downlink role): planned -> QUEUED; first chunk/EOF -> TRANSMITTING;
  EOF sent -> TRANSMITTED. At LOS: TRANSMITTING -> QUEUED (resumes from the bitmap next
  pass); QUEUED with nothing sent -> STORED.
* Chunk bitmaps, retries and ack bookkeeping persist in downlink.state_path (state.py), so
  transfers resume across passes and restarts.
* TC bridge (§6.11 "TC -> ground_cmd bridge"): HMAC-verified telecommands from the uplink.
  ACK -> set_state ACKED with the product hash (ground_cmd role; the store checks the hash).
  NAK -> mark the missing chunks unsent, TRANSMITTED -> QUEUED. PIN / UNPIN / DELETE /
  POLICY -> the ground_cmd store ops.
* Ack timeout: no ACK within ack_timeout_passes (signed policy, via `usage`) -> QUEUED as a
  probe (MANIFEST + EOF; the ground answers ACK or NAK with exactly what it lacks); after
  max_retries -> kept and flagged in HK. Never deleted.
"""
from __future__ import annotations

import os
import select
import socket
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from orbitedge.common import cmdauth
from orbitedge.common.config import get_service_config, repo_root
from orbitedge.common.fc import FcListener, TimeModel
from orbitedge.common.hk import parse_endpoint
from orbitedge.common.service import Service
from orbitedge.contracts import ids
from orbitedge.sdk.store_client import StoreClient, StoreError

from . import protocol as P
from .planner import Candidate, Item, Plan, pass_budget, plan_pass
from .state import DownlinkState, Tx

TC_TYPES = (ids.TC_ACK, ids.TC_NAK, ids.TC_PIN, ids.TC_UNPIN, ids.TC_DELETE, ids.TC_POLICY)


@dataclass
class PassInfo:
    pass_id: int
    aos_ns: int
    los_ns: int
    rate: float
    uplink_latency_ms: float

    @classmethod
    def of(cls, d: dict[str, Any], reserve: float = 0.0) -> PassInfo:
        """`rate` is what payload data may use: the pass rate minus the HK reserve (never
        below half the pass rate)."""
        link = float(d["rate_bytes_per_s"])
        return cls(int(d["pass_id"]), int(d["aos_ns"]), int(d["los_ns"]),
                   max(link - reserve, link / 2), float(d.get("uplink_latency_ms", 0)))


@dataclass
class Cursor:
    """Progress through one plan item."""
    item: Item
    tx: Tx
    phase: str = "manifest"        # manifest | chunks | eof | done
    todo: list[int] = field(default_factory=list)
    pos: int = 0
    serial: int = 0                # unique per cursor (keys the pending datagram)


@dataclass
class PassRun:
    info: PassInfo
    budget: int
    bytes_sent: int = 0
    tokens: float = 0.0
    last_mission: int = 0
    plan: Plan | None = None
    queue: list[Item] = field(default_factory=list)
    cursor: Cursor | None = None
    planned: set[int] = field(default_factory=set)
    order: list[int] = field(default_factory=list)   # products in first-send order
    replan_at: float = 0.0
    pending: tuple[tuple[int, str, int], bytes] | None = None  # built, not yet sent


class Downlink(Service):
    def __init__(self) -> None:
        super().__init__(os.environ.get("OE_COMPONENT", "oe-downlink"))
        self.cfg = get_service_config(self.component)
        d = self.cfg["downlink"]
        self.chunk_bytes = int(self.cfg["downlink_protocol"]["chunk_bytes"])
        P.check_chunk_bytes(self.chunk_bytes)
        self.hk_reserve = float(self.cfg["downlink_protocol"].get("hk_reserve_bytes_per_s", 0))
        self.state_path = Path(d["state_path"])
        self.pass_fill = float(d["pass_fill"])
        self.burst = int(d["burst_chunks"]) * (self.chunk_bytes + P.CHUNK_OVERHEAD)
        self.first_types = tuple(d["first_types"])
        self.exclude_levels = set(d["exclude_levels"])
        self.checkpoint_s = float(d["checkpoint_ms"]) / 1000.0
        self.link_timeout_s = float(d["link_status_timeout_ms"]) / 1000.0
        self.replan_s = float(d["replan_ms"]) / 1000.0
        self.store_retry_s = float(d["store_retry_s"])
        h = d["hold_raw"]
        self.hold_on = bool(h["enabled"])
        self.hold_triggers = set(h["trigger_types"])
        self.hold_levels = set(h["levels"])
        self.hold_max_ns = int(float(h["max_hold_s"]) * 1e9)
        self.hold_settle_ns = int(float(h["settle_s"]) * 1e9)
        self.acq_end: dict[int, int] = {}   # acq_id -> window end (mission ns), from ACQ_CMD
        self.pipe_active: set[int] = set()  # acquisitions with pipeline runs (pipeline HK)
        self.pipe_active_mono = 0.0
        self.hold_hk_stale_s = float(h["hk_stale_s"])
        self.run_dir = Path(self.cfg["run_dir"])
        auth = self.cfg["cmd_auth"]
        key_path = Path(auth["hmac_key"])
        if not key_path.is_absolute():
            key_path = repo_root() / key_path
        self.key = cmdauth.load_key(key_path, create=bool(auth["dev_keygen"]))

        self.tm = TimeModel(int(self.cfg["mission_epoch_ns"]))
        self.fc = FcListener(self.cfg["fc"]["endpoints"][self.component])
        self.out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.out.setblocking(False)
        self.dl_addr = parse_endpoint(self.cfg["fc"]["dl_rx_addr"])

        self.state = DownlinkState.load(self.state_path)
        self.dirty = False
        self.last_save = 0.0
        self.passes: dict[int, PassInfo] = {}
        self.link_up = False
        self.link_rx = 0.0
        self.prun: PassRun | None = None
        self.st: StoreClient | None = None
        self.gc: StoreClient | None = None
        self.next_connect = 0.0
        self.serial = 0
        self.ack_timeout_passes = 0
        self.max_retries = 0
        self.fds: dict[int, tuple[bytes, int]] = {}   # product -> (manifest_cbor, fd)
        self.c = {k: 0 for k in ("packets_sent", "bytes_sent_total", "chunks_sent",
                                 "chunks_resent", "manifests_sent", "eofs_sent", "acks",
                                 "naks", "tc_rejected", "tc_errors", "tc_applied",
                                 "ack_timeouts", "send_blocked", "store_errors", "tc_held",
                                 "held")}
        self.held_tcs: deque[dict[str, Any]] = deque(maxlen=256)
        self.log.info("downlink_ready", chunk_bytes=self.chunk_bytes, state=str(self.state_path),
                      tx=len(self.state.tx), passes_completed=self.state.passes_completed)

    # ------------------------------------------------------------------ service hooks
    def mission_time_ns(self) -> int | None:
        return self.tm.mission_now()

    def on_poll(self, budget_s: float) -> None:
        end = time.monotonic() + budget_s
        while not self.stopping:
            self._rx_fc()
            self._ensure_store()
            try:
                self._tick_passes()
                sent = self._send_some()
            except (StoreError, OSError, ConnectionError) as e:
                self._drop_store(f"{type(e).__name__}: {e}")
                sent = False
            self._checkpoint()
            remaining = end - time.monotonic()
            if remaining <= 0:
                return
            wait = 0.0005 if sent else 0.01
            select.select([self.fc.sock], [], [], min(remaining, wait))

    def hk_fields(self) -> dict[str, Any]:
        r = self.prun
        overdue = sorted(p for p, t in self.state.tx.items() if t.flagged)
        return {**self.c,
                "pass_id": r.info.pass_id if r else None, "in_pass": r is not None,
                "link_up": self._link_ok(), "bytes_sent": r.bytes_sent if r else 0,
                "budget": r.budget if r else 0,
                "queue_depth": len(r.queue) + (1 if r.cursor else 0) if r else 0,
                "waiting": len(r.plan.waiting) if r and r.plan else 0,
                "passes_completed": self.state.passes_completed,
                "passes_known": len(self.passes), "tx_tracked": len(self.state.tx),
                "ack_overdue": overdue, "store_connected": self.st is not None,
                "time_valid": self.tm.valid}

    def on_stop(self) -> None:
        self._save()
        for _m, fd in self.fds.values():
            os.close(fd)
        for c in (self.st, self.gc):
            if c is not None:
                c.close()
        self.fc.close()
        self.out.close()

    # ------------------------------------------------------------------ inputs
    def _rx_fc(self) -> None:
        for msg, _addr in self.fc.recv_all():
            t = msg.get("t")
            if t == ids.FC_TIME:
                self.tm.on_time(msg)
            elif t == ids.FC_ACQ_CMD:   # hold: an acquisition still recording is held
                self.acq_end[int(msg["acq_id"])] = int(msg["end_ns"])
            elif t == "HK":             # forwarded by the FC: the pipeline's busy acquisitions
                hk = msg.get("hk") or {}
                if hk.get("component") == "oe-pipeline":
                    acqs = (hk.get("fields") or {}).get("active_acqs") or []
                    self.pipe_active = {int(a) for a in acqs}
                    self.pipe_active_mono = time.monotonic()
            elif t == ids.FC_CONTACT_PLAN:
                self.passes = {}
                for p in msg.get("passes", []):
                    info = PassInfo.of(p, self.hk_reserve)
                    self.passes[info.pass_id] = info
            elif t == "LINK_STATUS":
                up = bool(msg.get("up"))
                if up != self.link_up:
                    self.log.info("link_status", up=up, pass_id=msg.get("pass_id"))
                self.link_up, self.link_rx = up, time.monotonic()
            elif t == ids.FC_TC:
                tc = msg.get("tc")
                if isinstance(tc, dict):
                    self._on_tc(tc)

    def _link_ok(self) -> bool:
        return self.link_up and time.monotonic() - self.link_rx < self.link_timeout_s

    def _ensure_store(self) -> None:
        if self.st is not None or time.monotonic() < self.next_connect:
            return
        try:
            self.st = StoreClient(self.run_dir, "downlink", timeout=10.0)
            self.gc = StoreClient(self.run_dir, "ground_cmd", timeout=10.0)
            u = self.st.usage()["downlink"]
            self.ack_timeout_passes = int(u["ack_timeout_passes"])
            self.max_retries = int(u["max_retries"])
            self.log.info("store_connected", ack_timeout_passes=self.ack_timeout_passes,
                          max_retries=self.max_retries)
            self._reconcile()
            self._replay_held()
        except (OSError, StoreError, KeyError) as e:
            self._drop_store(f"connect: {e}")

    def _drop_store(self, why: str) -> None:
        for c in (self.st, self.gc):
            if c is not None:
                c.close()
        if self.st is not None:
            self.log.warn("store_lost", reason=why)
        self.st = self.gc = None
        self.next_connect = time.monotonic() + self.store_retry_s
        self._close_fds()
        if self.prun is not None:  # replan after reconnecting (reconcile re-queues)
            self.prun.cursor, self.prun.queue = None, []

    def _reconcile(self) -> None:
        """After a (re)start or reconnect: nothing is mid-transfer any more."""
        assert self.st is not None
        for row in self.st.query(state="TRANSMITTING"):
            self._set_state(int(row["product_id"]), "QUEUED", "downlink restart: resume")

    # ------------------------------------------------------------------ store helpers
    def _set_state(self, pid: int, to: str, reason: str) -> bool:
        if self.st is None:
            return False
        try:
            self.st.set_state(pid, to, reason)
            return True
        except StoreError as e:
            if e.code == "E_STATE" and self._gone(pid):
                # A signed-policy rule evicted it mid-transfer (e.g. raw L0 once its L1 is
                # acked): nothing left to send or to be acked.
                self.state.tx.pop(pid, None)
                self.log.info("product_gone", code="OE-DL-GONE", product_id=pid, to=to)
                return False
            self.c["store_errors"] += 1
            self.log.warn("set_state_failed", product_id=pid, to=to, error=str(e))
            return False
        except (OSError, ConnectionError) as e:
            self._drop_store(str(e))
            return False

    def _states(self) -> dict[int, str]:
        try:
            return {int(r["product_id"]): str(r["state"]) for r in self._query()}
        except StoreError:
            return {}

    def _query(self, **flt: Any) -> list[dict[str, Any]]:
        assert self.st is not None
        return self.st.query(**flt)

    def _open(self, pid: int) -> tuple[bytes, int] | None:
        if pid in self.fds:
            return self.fds[pid]
        if self.st is None:
            return None
        try:
            _m, raw, fd = self.st.open(pid)
        except StoreError as e:
            self.log.warn("open_failed", product_id=pid, error=str(e))
            return None
        self.fds[pid] = (raw, fd)
        return self.fds[pid]

    def _close_fds(self) -> None:
        for _m, fd in self.fds.values():
            os.close(fd)
        self.fds.clear()

    def _tx_for(self, row: dict[str, Any]) -> Tx:
        pid = int(row["product_id"])
        tx = self.state.tx.get(pid)
        if tx is None:
            tx = Tx.new(pid, int(row["size"]), self.chunk_bytes, bytes.fromhex(row["sha256"]))
            self.state.tx[pid] = tx
            self.dirty = True
        return tx

    # ------------------------------------------------------------------ passes
    def _tick_passes(self) -> None:
        now = self.tm.mission_now()
        if now is None:
            return
        # LOS for every pass that has ended and was not yet closed (also passes missed while
        # this process was down: they still count for ack timeouts).
        ended = [p for p in self.passes.values()
                 if p.los_ns <= now and p.pass_id > self.state.last_closed_pass]
        for p in sorted(ended, key=lambda p: p.pass_id):
            self._close_pass(p)
        if self.prun is None:
            cur = [p for p in self.passes.values()
                   if p.aos_ns <= now < p.los_ns and p.pass_id > self.state.last_closed_pass]
            if cur:
                self._open_pass(cur[0], now)

    def _open_pass(self, info: PassInfo, now: int) -> None:
        total = pass_budget(info.rate, info.aos_ns, info.los_ns, self.pass_fill)
        # Joining late (restart mid-pass): only what is left of the window.
        budget = pass_budget(info.rate, max(info.aos_ns, now), info.los_ns, self.pass_fill)
        self.prun = PassRun(info, min(budget, total), last_mission=now)
        self.log.info("pass_start", code="OE-DL-PASS", pass_id=info.pass_id,
                      budget=self.prun.budget,
                      rate=info.rate, duration_s=round((info.los_ns - info.aos_ns) / 1e9, 1))

    def _close_pass(self, info: PassInfo) -> None:
        r = self.prun if self.prun and self.prun.info.pass_id == info.pass_id else None
        if r is not None and self.st is not None:
            states = self._states()
            for pid in sorted(r.planned):
                st = states.get(pid)
                tx = self.state.tx.get(pid)
                if st == "TRANSMITTING":
                    self._set_state(pid, "QUEUED", f"los pass {info.pass_id}: resume from bitmap")
                elif st == "QUEUED" and tx is not None and tx.sent.count() == 0 \
                        and not tx.probe and not tx.resend:
                    self._set_state(pid, "STORED", f"los pass {info.pass_id}: not sent")
        self.state.passes_completed += 1
        self.state.last_closed_pass = max(self.state.last_closed_pass, info.pass_id)
        self._ack_timeouts()
        if r is not None:
            capacity = int(info.rate * (info.los_ns - info.aos_ns) / 1e9)
            self.log.info("pass_end", code="OE-DL-PASS", pass_id=info.pass_id,
                          bytes_sent=r.bytes_sent, budget=r.budget, capacity=capacity,
                          order=r.order,
                          waiting=r.plan.waiting if r.plan else [])
            self.prun = None
        self._close_fds()
        self._save()

    def _ack_timeouts(self) -> None:
        if self.st is None:
            return
        transmitted = {int(r["product_id"]) for r in self._query(state="TRANSMITTED")}
        for pid, tx in self.state.tx.items():
            if tx.transmitted_pass is None or pid not in transmitted or tx.flagged:
                continue
            if self.state.passes_completed - tx.transmitted_pass < self.ack_timeout_passes:
                continue
            if tx.retries >= self.max_retries:
                tx.flagged = True
                self.log.warn("ack_overdue", code="OE-DL-ACK-OVERDUE", product_id=pid,
                              retries=tx.retries)
                continue
            tx.retries += 1
            tx.probe, tx.transmitted_pass = True, None
            self.c["ack_timeouts"] += 1
            self._set_state(pid, "QUEUED", f"ack timeout, retry {tx.retries}")
            self.log.warn("ack_timeout", code="OE-DL-ACK-TIMEOUT", product_id=pid,
                          retry=tx.retries)
        self.dirty = True

    def _held_acqs(self) -> set[int]:
        """Acquisitions whose products (all but R0) wait for onboard processing to finish.

        Once acked, a product with no live children becomes evictable, so sending it while
        a pipeline run still needs it (raw L0 / CAL, or an L1 a later step reads) can delete
        that run's input under it; it would also go out with the priority it had before
        the prioritiser ran. An acquisition is held while it is still recording (ACQ_CMD
        window end + `settle_s`: a later segment needs the same CAL / ANC), while the
        pipeline reports runs for it (HK `active_acqs`, fresh within `hk_stale_s`), while a
        trigger product (pipeline `trigger` types) has nothing derived from it yet (a
        failure LOG counts; this covers the second before the HK shows the run), or, with
        no trigger and no ACQ_CMD seen, while its raw data is younger than `settle_s`.
        `max_hold_s` bounds every case, so a stopped pipeline never strands data."""
        if not self.hold_on:
            return set()
        now = self.tm.mission_now()
        if now is None:
            return set()
        live = [r for r in self._query() if r["state"] not in ("DELETED", "QUARANTINED")]
        derived: set[int] = set()
        for r in live:
            derived.update(int(x) for x in (r.get("parents") or {}).get("derived_from", []))
        by_acq: dict[int, list[dict[str, Any]]] = {}
        for r in live:
            by_acq.setdefault(int(r["acq_id"]), []).append(r)
        held: set[int] = set()
        busy = self.pipe_active if time.monotonic() - self.pipe_active_mono \
            <= self.hold_hk_stale_s else set()
        for acq, rows in by_acq.items():
            first = min((int(r.get("end_ns") or 0) for r in rows if r.get("end_ns")),
                        default=0)
            if first and now - first >= self.hold_max_ns:
                continue    # bounded: never hold longer than max_hold_s
            if acq in busy:
                held.add(acq)
                continue
            end = self.acq_end.get(acq)
            if end is not None and now < end + min(self.hold_settle_ns, self.hold_max_ns):
                held.add(acq)
                continue
            trig = [r for r in rows if r["type"] in self.hold_triggers]
            if trig:
                pending = [r for r in trig if int(r["product_id"]) not in derived
                           and now - int(r.get("end_ns") or 0) < self.hold_max_ns]
                if pending:
                    held.add(acq)
            else:
                raw_end = max((int(r.get("end_ns") or 0) for r in rows
                               if r["level"] in self.hold_levels), default=0)
                if raw_end and now - raw_end < min(self.hold_settle_ns, self.hold_max_ns):
                    held.add(acq)
        return held

    def _replan(self, r: PassRun) -> None:
        assert self.st is not None
        rows = self._query(state="STORED") + self._query(state="QUEUED")
        held = self._held_acqs()
        cands: list[Candidate] = []
        for row in rows:
            if row["level"] in self.exclude_levels:
                continue
            if row["retention_class"] != "R0" and int(row["acq_id"]) in held \
                    and row["state"] == "STORED":
                self.c["held"] += 1   # still being processed onboard: next replan
                continue
            pid = int(row["product_id"])
            if r.cursor is not None and r.cursor.tx.product_id == pid:
                continue
            if any(i.product_id == pid for i in r.queue):
                continue
            tx = self._tx_for(row)
            unsent = 0 if tx.probe else len(tx.unsent())
            if unsent == 0 and not tx.probe and not tx.resend:
                tx.resend = True   # all chunks out but no EOF reached the ground: EOF again
            m = self.fds.get(pid)
            cands.append(Candidate(pid, row["retention_class"], float(row["priority"]),
                                   row["type"], self.chunk_bytes, tx.size, unsent,
                                   len(m[0]) + 64 if m else 512,
                                   resend=tx.resend or tx.probe))
        left = max(0, r.budget - r.bytes_sent)
        total = pass_budget(r.info.rate, r.info.aos_ns, r.info.los_ns, self.pass_fill)
        plan = plan_pass(cands, left, total, self.first_types)
        for pid in plan.products:
            if pid not in r.planned:
                r.planned.add(pid)
            row_state = next((x["state"] for x in rows if int(x["product_id"]) == pid), None)
            if row_state == "STORED":
                self._set_state(pid, "QUEUED", f"pass {r.info.pass_id} plan")
        if plan.items:
            self.log.info("pass_plan", code="OE-DL-PLAN", pass_id=r.info.pass_id,
                          items=[[i.kind, i.product_id, i.max_chunks] for i in plan.items],
                          planned_bytes=plan.planned_bytes, left=left, waiting=plan.waiting)
        if plan.items or r.plan is None:
            r.plan = plan
        r.queue.extend(plan.items)

    # ------------------------------------------------------------------ sending
    def _send_some(self) -> bool:
        r = self.prun
        if r is None or self.st is None or not self._link_ok():
            return False
        now = self.tm.mission_now()
        if now is None:
            return False
        if now >= r.info.los_ns:
            return False
        gained = r.info.rate * max(0, now - r.last_mission) / 1e9
        r.tokens = min(float(self.burst), r.tokens + gained)
        r.last_mission = now
        sent_any = False
        deadline = time.monotonic() + 0.02
        while time.monotonic() < deadline:
            if r.cursor is None:
                if not r.queue:
                    if time.monotonic() < r.replan_at:
                        break
                    r.replan_at = time.monotonic() + self.replan_s
                    try:
                        self._replan(r)
                    except (StoreError, OSError, ConnectionError) as e:
                        self._drop_store(f"plan: {e}")
                        return sent_any
                    if not r.queue:
                        break
                item = r.queue.pop(0)
                tx = self.state.tx.get(item.product_id)
                if tx is None:
                    continue
                r.cursor = self._start_item(item, tx)
                if item.product_id not in r.order:
                    r.order.append(item.product_id)
            key = (r.cursor.serial, r.cursor.phase, r.cursor.pos)
            if r.pending is not None and r.pending[0] == key:
                pkt: bytes | None = r.pending[1]
            else:
                pkt = self._next_packet(r)
                if pkt is None:
                    continue
                if r.cursor is None:   # the item ended while building (no packet)
                    continue
                key = (r.cursor.serial, r.cursor.phase, r.cursor.pos)
                r.pending = (key, pkt)
            assert pkt is not None
            if r.tokens < len(pkt):    # never ahead of the pass rate, not even by a packet
                break
            try:  # on failure nothing advances: the same datagram goes next time
                self.out.sendto(pkt, self.dl_addr)
            except (BlockingIOError, InterruptedError):
                self.c["send_blocked"] += 1
                break
            except OSError as e:
                self.log.warn("send_failed", error=str(e))
                break
            r.pending = None
            r.tokens -= len(pkt)
            r.bytes_sent += len(pkt)
            self.c["packets_sent"] += 1
            self.c["bytes_sent_total"] += len(pkt)
            self._after_send(r)
            sent_any = True
        return sent_any

    def _start_item(self, item: Item, tx: Tx) -> Cursor:
        self.serial += 1
        cur = Cursor(item, tx, serial=self.serial)
        if item.kind == "data":
            cur.phase = "chunks"
        if item.kind != "manifest":
            todo = [] if tx.probe else tx.unsent()
            if item.max_chunks is not None:
                todo = todo[: item.max_chunks]
            cur.todo = todo
        return cur

    def _next_packet(self, r: PassRun) -> bytes | None:
        """The cursor's next datagram; None when the item is finished (cursor cleared)."""
        cur = r.cursor
        assert cur is not None
        pid = cur.tx.product_id
        opened = self._open(pid)
        if opened is None:   # gone (evicted, deleted) or store trouble: skip the item
            r.cursor = None
            return None
        raw, fd = opened
        if cur.phase == "manifest":
            return P.manifest_pkt(pid, raw)
        if cur.phase == "chunks":
            if cur.pos >= len(cur.todo):
                partial = cur.item.max_chunks is not None and \
                    len(cur.tx.unsent()) > 0
                cur.phase = "done" if partial else "eof"
                if partial:
                    r.cursor = None
                    return None
                return self._next_packet(r)
            idx = cur.todo[cur.pos]
            off, ln = P.chunk_span(idx, cur.tx.size, cur.tx.chunk_bytes)
            data = os.pread(fd, ln, off)
            return P.chunk_pkt(pid, r.info.pass_id, idx, cur.tx.total, data)
        if cur.phase == "eof":
            return P.eof_pkt(pid, cur.tx.sha256)
        r.cursor = None
        return None

    def _after_send(self, r: PassRun) -> None:
        cur = r.cursor
        assert cur is not None
        tx, pid = cur.tx, cur.tx.product_id
        if cur.phase == "manifest":
            self.c["manifests_sent"] += 1
            if cur.item.kind == "manifest":
                r.cursor = None
                return
            cur.phase = "chunks"
            self._move(pid, "TRANSMITTING", f"pass {r.info.pass_id}")
            return
        if cur.phase == "chunks":
            if cur.pos == 0 and cur.item.kind == "data":
                self._move(pid, "TRANSMITTING", f"pass {r.info.pass_id}")
            idx = cur.todo[cur.pos]
            if idx in tx.sent or tx.resend:   # a NAK clears the bits before the repair
                self.c["chunks_resent"] += 1
            tx.sent.set(idx)
            tx.chunks_sent += 1
            self.c["chunks_sent"] += 1
            cur.pos += 1
            self.dirty = True
            return
        if cur.phase == "eof":
            self.c["eofs_sent"] += 1
            tx.transmitted_pass = self.state.passes_completed
            was_probe = tx.probe
            tx.probe = tx.resend = False
            self._set_state(pid, "TRANSMITTED", f"pass {r.info.pass_id}: all chunks sent")
            self.log.info("product_transmitted", code="OE-DL-TX", product_id=pid,
                          pass_id=r.info.pass_id, total=tx.total, chunks_sent=tx.chunks_sent,
                          probe=was_probe, retries=tx.retries)
            r.cursor = None
            self._save()

    def _gone(self, pid: int) -> bool:
        try:
            rows = [r for r in self._query() if int(r["product_id"]) == pid]
        except (StoreError, OSError):
            return False
        return not rows or rows[0]["state"] in ("EVICTABLE", "DELETED", "QUARANTINED")

    def _move(self, pid: int, to: str, reason: str) -> None:
        """Move to `to`; a product already there (or past it, E_STATE) is left alone."""
        try:
            if self.st is not None:
                self.st.set_state(pid, to, reason)
        except StoreError as e:
            if e.code != "E_STATE":
                self.log.warn("set_state_failed", product_id=pid, to=to, error=str(e))
        except (OSError, ConnectionError) as e:
            self._drop_store(str(e))

    # ------------------------------------------------------------------ telecommands
    def _on_tc(self, tc: dict[str, Any]) -> None:
        t = tc.get("t")
        if t not in TC_TYPES or not cmdauth.verify(self.key, tc):
            self.c["tc_rejected"] += 1
            self.log.warn("tc_rejected", code="OE-DL-TC-AUTH", tc_type=t,
                          product_id=tc.get("product_id"),
                          reason="unknown type" if t not in TC_TYPES else "bad hmac")
            return
        self._apply_tc(tc)

    def _hold_tc(self, tc: dict[str, Any]) -> None:
        """Store unreachable (restarting): keep the authenticated TC for the reconnect."""
        if len(self.held_tcs) == self.held_tcs.maxlen:
            self.c["tc_errors"] += 1
            self.log.warn("tc_dropped", code="OE-DL-TC", tc_type=tc.get("t"),
                          reason="store not connected, hold queue full")
        self.held_tcs.append(tc)
        self.c["tc_held"] += 1

    def _replay_held(self) -> None:
        while self.held_tcs and self.st is not None:
            tc = self.held_tcs.popleft()
            self.log.info("tc_replayed", code="OE-DL-TC", tc_type=tc.get("t"),
                          product_id=tc.get("product_id"))
            self._apply_tc(tc)

    def _apply_tc(self, tc: dict[str, Any]) -> None:
        t = tc.get("t")
        if self.st is None or self.gc is None:
            self._hold_tc(tc)
            return
        try:
            if t == ids.TC_ACK:
                self._on_ack(tc)
            elif t == ids.TC_NAK:
                self._on_nak(tc)
            elif t in (ids.TC_PIN, ids.TC_UNPIN, ids.TC_DELETE):
                fn = {ids.TC_PIN: self.gc.pin, ids.TC_UNPIN: self.gc.unpin,
                      ids.TC_DELETE: self.gc.delete}[t]
                pid_, acq_ = tc.get("product_id"), tc.get("acq_id")
                done = fn(product_id=int(pid_) if pid_ is not None else None,
                          acq_id=int(acq_) if acq_ is not None else None,
                          reason=f"ground {t}: {tc.get('reason', '')}")
                if t == ids.TC_DELETE:
                    for pid in done:
                        self.state.tx.pop(pid, None)
                self.c["tc_applied"] += 1
                self.log.info("tc_applied", code="OE-DL-TC", tc_type=t, products=done)
            elif t == ids.TC_POLICY:
                v = self.gc.apply_policy(policy_cbor=bytes(tc["policy_cbor"]),
                                         signature=bytes(tc["signature"]))
                self.c["tc_applied"] += 1
                self.log.info("tc_applied", code="OE-DL-TC", tc_type=t, policy_version=v)
                u = self.st.usage()["downlink"]
                self.ack_timeout_passes = int(u["ack_timeout_passes"])
                self.max_retries = int(u["max_retries"])
        except StoreError as e:
            self.c["tc_errors"] += 1
            self.log.warn("tc_failed", code="OE-DL-TC", tc_type=t,
                          product_id=tc.get("product_id"), error=str(e))
        except (OSError, ConnectionError) as e:
            self._drop_store(str(e))
            self._hold_tc(tc)
        self.dirty = True

    def _on_ack(self, tc: dict[str, Any]) -> None:
        assert self.gc is not None
        pid = int(tc["product_id"])
        try:
            self.gc.set_state(pid, "ACKED", f"ground ACK (pass {self._pass_id()})",
                              sha256=bytes(tc["sha256"]))
        except StoreError as e:
            if e.code != "E_STATE":
                raise
            # EVICTABLE / DELETED: already acked earlier (a repeated ACK).
            self.log.info("ack_repeat", code="OE-DL-ACK", product_id=pid, error=e.msg)
        self.state.tx.pop(pid, None)
        if self.prun and self.prun.cursor and self.prun.cursor.tx.product_id == pid:
            self.prun.cursor = None
        if self.prun:
            self.prun.queue = [i for i in self.prun.queue if i.product_id != pid]
        self.c["acks"] += 1
        self.log.info("product_acked", code="OE-DL-ACK", product_id=pid)

    def _on_nak(self, tc: dict[str, Any]) -> None:
        assert self.st is not None
        pid = int(tc["product_id"])
        tx = self.state.tx.get(pid)
        if tx is None:
            rows = [r for r in self._query() if int(r["product_id"]) == pid]
            if not rows:
                raise StoreError("E_NOENT", f"NAK for unknown product {pid}")
            tx = self._tx_for(rows[0])
            for i in range(tx.total):
                tx.sent.set(i)
        missing = P.from_ranges(tc.get("missing"), tx.total)
        for i in missing:
            tx.sent.clear(i)
        tx.resend, tx.probe, tx.transmitted_pass = True, False, None
        self.c["naks"] += 1
        busy = self.prun is not None and (
            (self.prun.cursor is not None and self.prun.cursor.tx.product_id == pid)
            or any(i.product_id == pid for i in self.prun.queue))
        if not busy:
            self._move(pid, "QUEUED", f"NAK: {len(missing)} chunks")
            if self.prun is not None:
                # Repairs go next: small, and they let the ground ACK (and free) the product.
                self.prun.queue.insert(0, Item("full", pid))
                self.prun.planned.add(pid)
        self.log.info("product_naked", code="OE-DL-NAK", product_id=pid, missing=len(missing),
                      ranges=len(tc.get("missing") or []))

    def _pass_id(self) -> int | None:
        return self.prun.info.pass_id if self.prun else None

    # ------------------------------------------------------------------ persistence
    def _checkpoint(self) -> None:
        if self.dirty and time.monotonic() - self.last_save >= self.checkpoint_s:
            self._save()

    def _save(self) -> None:
        try:
            self.state.save(self.state_path)
            self.dirty = False
            self.last_save = time.monotonic()
        except OSError as e:
            self.log.error("state_save_failed", code="OE-DL-STATE", error=str(e))


def main() -> int:
    return Downlink().run()


if __name__ == "__main__":
    raise SystemExit(main())
