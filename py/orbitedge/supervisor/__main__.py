"""oe-supervisor — starts and watches the service set, mode manager, FC bridge (BRIEF §5.1).

* Launches every enabled service from `services:` as a subprocess with OE_COMPONENT,
  OE_HK_ADDR, OE_PROFILE and OE_CONFIG_JSON (common.yaml + <name>.yaml + overlay).
* Restart with back-off (children.py): an unexpected exit restarts after
  min(initial * factor^(k-1), max) seconds; more than max_restarts in window_s gives up.
  A `critical` service that gives up puts the payload in SAFE.
* Heartbeat watch: the FC forwards every HK frame ({t: HK, hk}); a running child whose
  heartbeat is older than heartbeat_timeout_s is killed (hung) and restarted.
* Mode manager (modes.py): IDLE / IMAGING / PROCESSING / DOWNLINK / SAFE from ACQ_CMD
  windows, the CONTACT_PLAN, pipeline HK and SAFE latches; MODE goes to the FC (fc.rx_addr)
  on every change and once a second.
* FC bridge (fc_bridge.py): ORBIT/ATTITUDE recorded into anc.orbit / anc.attitude for
  each acquisition +-margin_s (put_ancillary, supervisor role).

Config overlay: OE_OVERLAY names a YAML file {common: {...}, services: {<name>: {...}}}
merged over the built config of every service (`common`) or one service; the demo and
the M7 tests use it for ports, directories and the demo policy.

Sim fault port (ground_net.supervisor_ctrl, CBOR/UDP; the console's fault buttons):
    {t: SUP_STATUS}                   -> {t: SUP_STATUS_OK, mode, reason, children, fill, bridge}
    {t: SUP_KILL, name, signal?: 9}   -> {t: SUP_OK} (the exit then takes the restart path)
    {t: SUP_SAFE, on: bool, reason?}  -> {t: SUP_OK} (clearing SAFE also resets FAILED children)
    {t: SUP_FILL, level}              -> {t: SUP_OK} | {t: SUP_ERROR, err}  (oe-sim-fill run)
"""
from __future__ import annotations

import json
import os
import select
import signal
import socket
import subprocess
import sys
import time
from typing import Any

import cbor2

from orbitedge.common.config import build_service_config, deep_merge, load_yaml
from orbitedge.common.fc import FcListener, TimeModel, encode
from orbitedge.common.hk import parse_endpoint
from orbitedge.common.service import Service
from orbitedge.common.sysstat import SysStat
from orbitedge.contracts import ids
from orbitedge.sdk.store_client import StoreClient, StoreError

from .accounts import check_can_switch, child_env, load_accounts, popen_kwargs
from .children import BACKOFF, FAILED, RUNNING, ChildState, RestartPolicy
from .fc_bridge import ANC_TYPES, FcBridge
from .modes import ModeInputs, ModeManager


def _resolve_tokens(cmd: list[str], variables: dict[str, str]) -> list[str]:
    out = []
    for tok in cmd:
        for key, val in variables.items():
            tok = tok.replace("${" + key + "}", val)
        # Route "python"/"python3" to the interpreter running the supervisor (venv-safe).
        if tok in ("python", "python3"):
            tok = sys.executable
        out.append(tok)
    return out


def load_overlay() -> dict[str, Any]:
    path = os.environ.get("OE_OVERLAY", "")
    if not path:
        return {}
    data = load_yaml(path) or {}
    unknown = set(data) - {"common", "services"}
    if unknown:
        raise ValueError(f"{path}: unknown overlay keys {sorted(unknown)}")
    return data


def service_config(name: str, profile: str, overlay: dict[str, Any]) -> dict[str, Any]:
    cfg = build_service_config(name, profile)
    if name == "oe-stored" and os.environ.get("OE_IMAGE_HASH"):  # set by deploy/jetson
        cfg = deep_merge(cfg, {"store": {"image_hash": os.environ["OE_IMAGE_HASH"]}})
    cfg = deep_merge(cfg, overlay.get("common") or {})
    return deep_merge(cfg, (overlay.get("services") or {}).get(name) or {})


class Supervisor(Service):
    def __init__(self) -> None:
        super().__init__(os.environ.get("OE_COMPONENT", "oe-supervisor"))
        self._profile = os.environ.get("OE_PROFILE", "dev")
        self.overlay = load_overlay()
        self.cfg = service_config("supervisor", self._profile, self.overlay)
        self._hk_addr = os.environ.get("OE_HK_ADDR", self.cfg.get("hk_addr", "127.0.0.1:52001"))
        self._bin_dir = os.environ.get("OE_BIN_DIR", self.cfg.get("bin_dir", "build/bin"))
        self._stagger_s = float(self.cfg.get("startup_stagger_ms", 300)) / 1000.0
        self.policy = RestartPolicy.from_config(self.cfg.get("restart"))
        self.sysstat = SysStat()   # RAM / CPU / temperatures in HK (M8)
        self.accounts = load_accounts(self.cfg.get("accounts"))
        check_can_switch(self.accounts)
        self.specs: dict[str, dict[str, Any]] = {}
        self.order: list[str] = []
        self.kids: dict[str, ChildState] = {}
        self.procs: dict[str, subprocess.Popen[bytes]] = {}
        exclude = {str(x) for x in self.cfg.get("exclude") or []}
        unknown = exclude - {str(s["name"]) for s in self.cfg.get("services", [])}
        if unknown:
            raise ValueError(f"supervisor.exclude names unknown services {sorted(unknown)}")
        for svc in self.cfg.get("services", []):
            name = str(svc["name"])
            self.specs[name] = svc
            if not svc.get("enabled", True) or name in exclude:
                continue
            self.order.append(name)
            self.kids[name] = ChildState(name, critical=bool(svc.get("critical", False)),
                                         restart=bool(svc.get("restart", True)))

        fc = self.cfg["fc"]
        self.fc = FcListener(fc["endpoints"]["oe-supervisor"])
        self.fc_rx = parse_endpoint(fc["rx_addr"])
        self.out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.ctrl = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.ctrl.bind(parse_endpoint(self.cfg["ground_net"]["supervisor_ctrl"]))
        self.ctrl.setblocking(False)
        self.tm = TimeModel(int(self.cfg["mission_epoch_ns"]))
        self.modes = ModeManager()
        self.acq_windows: dict[int, tuple[int, int]] = {}
        self.passes: list[tuple[int, int]] = []
        self.pipeline_running = 0
        self._next_mode_pub = 0.0
        br = self.cfg["fc_bridge"]
        self.bridge = FcBridge(float(br["margin_s"]), float(br["buffer_s"]),
                               int(br["max_message_bytes"]))
        self.bridge_retry_s = float(br["retry_s"])
        self.bridge_give_up_s = float(br["give_up_s"])
        self.run_dir = str(self.cfg["run_dir"])
        self.store: StoreClient | None = None
        self._next_store_try = 0.0
        self.fill_proc: subprocess.Popen[bytes] | None = None
        self.fill: dict[str, Any] = {"running": False, "level": None, "runs": 0, "last_rc": None}
        self.c = {"restarts": 0, "hung_kills": 0, "gave_up": 0, "fault_kills": 0,
                  "mode_changes": 0, "ctrl_rx": 0}

    # ------------------------------------------------------------------ service hooks
    def mission_time_ns(self) -> int | None:
        return self.tm.mission_now()

    def on_start(self) -> None:
        for name in self.order:
            self._start(name, time.monotonic())
            if self._stagger_s:
                time.sleep(self._stagger_s)
        self.log.info("supervisor_ready", children=self.order, mode=self.modes.mode,
                      restart=self.policy.__dict__)

    def on_poll(self, budget_s: float) -> None:
        end = time.monotonic() + budget_s
        while not self.stopping:
            self._rx_fc()
            self._rx_ctrl()
            self._watch_children()
            self._watch_fill()
            self._update_mode()
            remaining = end - time.monotonic()
            if remaining <= 0:
                return
            select.select([self.fc.sock, self.ctrl], [], [], min(remaining, 0.05))

    def on_tick(self, heartbeat: int) -> None:
        self._bridge_write()

    def hk_fields(self) -> dict[str, Any]:
        return {**self.c, "mode": self.modes.mode, "mode_reason": self.modes.reason,
                "safe_reason": self.modes.safe_reason,
                "children": {n: k.summary() for n, k in self.kids.items()},
                "fill": dict(self.fill), "bridge": dict(self.bridge.c),
                "store_connected": self.store is not None,
                "time_valid": self.tm.mission_now() is not None,
                "sys": self.sysstat.sample()}

    def on_stop(self) -> None:
        self.log.info("shutdown_begin", children=len(self.procs))
        if self.fill_proc is not None and self.fill_proc.poll() is None:
            self.fill_proc.kill()
        for name in reversed(self.order):
            p = self.procs.get(name)
            if p is not None and p.poll() is None:
                p.terminate()
        for name in reversed(self.order):
            p = self.procs.get(name)
            if p is None:
                continue
            try:
                p.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                self.log.warn("child_kill", name=name, pid=p.pid)
                p.kill()
                p.wait(timeout=2.0)
        if self.store is not None:
            self.store.close()
        self.fc.close()
        self.ctrl.close()
        self.out.close()
        self.log.info("shutdown_done")

    # ------------------------------------------------------------------ children
    def _start(self, name: str, now: float) -> None:
        svc = self.specs[name]
        variables = {"bin_dir": self._bin_dir, "hk_addr": self._hk_addr}
        cmd = _resolve_tokens(list(svc["cmd"]), variables)
        env = dict(os.environ)
        env.update(OE_COMPONENT=name, OE_HK_ADDR=self._hk_addr, OE_PROFILE=self._profile,
                   OE_CONFIG_JSON=json.dumps(service_config(name, self._profile, self.overlay),
                                             separators=(",", ":")))
        kid = self.kids[name]
        account = self.accounts.get(name)
        try:
            proc = subprocess.Popen(cmd, env=child_env(account, env), **popen_kwargs(account))
        except (FileNotFoundError, KeyError, PermissionError) as e:
            reason = ("executable not found (built?)" if isinstance(e, FileNotFoundError)
                      else f"account {account}: {e}")
            self.log.error("child_start_failed", code="OE-SUP-START", name=name, cmd=cmd,
                           reason=reason)
            kid.on_started(now)
            kid.on_exit(now, None, self.policy)
            return
        self.procs[name] = proc
        first = kid.starts == 0
        kid.on_started(now)
        self.log.info("child_started" if first else "child_restarted",
                      code="OE-SUP-START" if first else "OE-SUP-RESTART", name=name,
                      pid=proc.pid, starts=kid.starts,
                      user=account.user if account else None)

    def _watch_children(self) -> None:
        now = time.monotonic()
        for name, kid in self.kids.items():
            p = self.procs.get(name)
            if kid.state == RUNNING and p is not None:
                rc = p.poll()
                if rc is None and kid.is_hung(now, self.policy):
                    kid.hung_kills += 1
                    self.c["hung_kills"] += 1
                    self.log.error("child_hung", code="OE-SUP-HUNG", name=name, pid=p.pid,
                                   heartbeat_age_s=round(now - (kid.last_heartbeat or now), 1))
                    p.kill()
                    rc = p.wait(timeout=5.0)
                if rc is not None:
                    state = kid.on_exit(now, rc, self.policy)
                    self.procs.pop(name, None)
                    if state == BACKOFF:
                        self.c["restarts"] += 1
                        self.log.warn("child_exited", code="OE-SUP-EXIT", name=name,
                                      returncode=rc, restart_in_s=round(kid.next_start_at - now, 2),
                                      consecutive_failures=kid.consecutive_failures)
                    elif state == FAILED:
                        self.c["gave_up"] += 1
                        self.log.error("child_gave_up", code="OE-SUP-GIVEUP", name=name,
                                       returncode=rc, restarts_in_window=len(kid.restart_times),
                                       critical=kid.critical)
                        if kid.critical:
                            self.modes.enter_safe(f"{name} failed (restart budget exhausted)")
                    else:
                        self.log.warn("child_exited", code="OE-SUP-EXIT", name=name,
                                      returncode=rc, restart=False)
            if kid.due(now):
                self._start(name, now)

    def _kill(self, name: str, sig: int) -> bool:
        p = self.procs.get(name)
        if p is None or p.poll() is not None:
            return False
        self.c["fault_kills"] += 1
        self.log.warn("fault_kill", code="OE-SUP-FAULT", name=name, pid=p.pid, signal=sig)
        os.kill(p.pid, sig)
        return True

    # ------------------------------------------------------------------ FC inputs
    def _rx_fc(self) -> None:
        now = time.monotonic()
        for msg, _addr in self.fc.recv_all():
            t = msg.get("t")
            if t == ids.FC_TIME:
                self.tm.on_time(msg)
                self.bridge.on_time(msg)
            elif t in ANC_TYPES:
                self.bridge.on_sample(str(t), msg)
            elif t == ids.FC_ACQ_CMD:
                try:
                    acq = int(msg["acq_id"])
                    self.acq_windows[acq] = (int(msg["start_ns"]), int(msg["end_ns"]))
                    self.bridge.on_acq_cmd(msg)
                except (KeyError, TypeError, ValueError):
                    self.log.warn("fc_bad_msg", t=t)
                if len(self.acq_windows) > 64:
                    for k in sorted(self.acq_windows)[:-64]:
                        self.acq_windows.pop(k)
            elif t == ids.FC_CONTACT_PLAN:
                self.passes = [(int(p["aos_ns"]), int(p["los_ns"]))
                               for p in msg.get("passes", []) if isinstance(p, dict)]
            elif t == ids.FC_HK:
                hk = msg.get("hk")
                if not isinstance(hk, dict):
                    continue
                comp = str(hk.get("component", ""))
                kid = self.kids.get(comp)
                if kid is not None:
                    p = self.procs.get(comp)
                    # Only frames from the current process count (a dead one's last frame
                    # could arrive after the restart).
                    if p is not None and hk.get("pid") == p.pid:
                        kid.on_heartbeat(now)
                if comp == "oe-pipeline":
                    f = hk.get("fields") or {}
                    self.pipeline_running = int(f.get("running") or 0)

    # ------------------------------------------------------------------ mode manager
    def _update_mode(self) -> None:
        now_ns = self.tm.mission_now()
        inp = ModeInputs(now_ns, list(self.acq_windows.values()), list(self.passes),
                         self.pipeline_running)
        changed = self.modes.update(inp)
        if changed:
            self.c["mode_changes"] += 1
            self.mode = self.modes.mode
            self.log.info("mode_changed", code="OE-SUP-MODE", mode=self.modes.mode,
                          reason=self.modes.reason)
        mono = time.monotonic()
        if changed or mono >= self._next_mode_pub:
            self._next_mode_pub = mono + 1.0
            try:
                self.out.sendto(encode({"t": ids.FC_MODE, "mode": self.modes.mode,
                                        "reason": self.modes.reason,
                                        "mission_time_ns": now_ns}), self.fc_rx)
            except OSError:
                pass

    # ------------------------------------------------------------------ FC bridge
    def _store_client(self) -> StoreClient | None:
        if self.store is None and time.monotonic() >= self._next_store_try:
            try:
                self.store = StoreClient(self.run_dir, "supervisor", timeout=10.0,
                                         connect_timeout=0.5)
            except (OSError, StoreError, TimeoutError):
                self._next_store_try = time.monotonic() + self.bridge_retry_s
        return self.store

    def _bridge_write(self) -> None:
        due = self.bridge.due(self.tm.mission_now())
        if not due:
            return
        st = self._store_client()
        if st is None:
            return
        mono = time.monotonic()
        for w in due:
            if w.first_try_mono is None:
                w.first_try_mono = mono
            for t, anc_type in ANC_TYPES.items():
                if t in w.done:
                    continue
                recs, step = self.bridge.select(t, w)
                if not recs:
                    self.bridge.c["anc_empty"] += 1
                    self.log.warn("anc_empty", code="OE-SUP-ANC", acq_id=w.acq_id, type=anc_type)
                    self.bridge.finish(w, t)
                    continue
                try:
                    pid = st.put_ancillary(w.acq_id, anc_type, recs)
                except (StoreError, OSError, ConnectionError, TimeoutError) as e:
                    if mono - w.first_try_mono > self.bridge_give_up_s:
                        self.bridge.c["anc_failed"] += 1
                        self.log.error("anc_failed", code="OE-SUP-ANC", acq_id=w.acq_id,
                                       type=anc_type, error=str(e))
                        self.bridge.finish(w, t)
                    if not isinstance(e, StoreError):
                        st.close()
                        self.store = None
                        return
                    continue
                self.bridge.c["anc_written"] += 1
                self.log.info("anc_recorded", code="OE-SUP-ANC", acq_id=w.acq_id, type=anc_type,
                              product_id=pid, records=len(recs), decimation=step)
                self.bridge.finish(w, t)

    # ------------------------------------------------------------------ fill injector
    def _start_fill(self, level: str) -> str | None:
        if self.fill_proc is not None and self.fill_proc.poll() is None:
            return "a fill is already running"
        if level not in ("amber", "red", "black", "clear"):
            return f"unknown level {level!r}"
        env = dict(os.environ)
        env["OE_COMPONENT"] = "oe-sim-fill"
        env["OE_CONFIG_JSON"] = json.dumps(service_config("oe-sim-fill", self._profile,
                                                          self.overlay))
        self.fill_proc = subprocess.Popen([sys.executable, "-m", "orbitedge.sim.fill",
                                           "--level", level], env=env,
                                          stdout=subprocess.PIPE)   # one JSON result line
        self.fill.update(running=True, level=level, result=None)
        self.fill["runs"] = int(self.fill["runs"] or 0) + 1
        self.log.warn("fault_fill", code="OE-SUP-FAULT", fill_level=level, pid=self.fill_proc.pid)
        return None

    def _watch_fill(self) -> None:
        if self.fill_proc is not None and self.fill["running"]:
            rc = self.fill_proc.poll()
            if rc is not None:
                out = self.fill_proc.stdout.read() if self.fill_proc.stdout else b""
                result = None
                for line in out.decode(errors="replace").splitlines():
                    try:
                        result = json.loads(line)
                    except ValueError:
                        continue
                self.fill.update(running=False, last_rc=rc, result=result)
                self.log.info("fault_fill_done", code="OE-SUP-FAULT", fill_level=self.fill["level"],
                              returncode=rc)

    # ------------------------------------------------------------------ fault port
    def status(self) -> dict[str, Any]:
        return {"t": "SUP_STATUS_OK", "mode": self.modes.mode, "reason": self.modes.reason,
                "safe_reason": self.modes.safe_reason,
                "children": {n: {**k.summary(), "pid": (self.procs[n].pid if n in self.procs
                                                        else None)}
                             for n, k in self.kids.items()},
                "fill": dict(self.fill), "bridge": dict(self.bridge.c), **self.c}

    def _rx_ctrl(self) -> None:
        while True:
            try:
                data, addr = self.ctrl.recvfrom(65535)
            except (BlockingIOError, InterruptedError):
                return
            self.c["ctrl_rx"] += 1
            try:
                msg = cbor2.loads(data)
                t = msg.get("t")
                reply: dict[str, Any]
                if t == "SUP_STATUS":
                    reply = self.status()
                elif t == "SUP_KILL":
                    name = str(msg["name"])
                    if name not in self.kids:
                        reply = {"t": "SUP_ERROR", "err": f"unknown service {name!r}"}
                    elif self._kill(name, int(msg.get("signal", signal.SIGKILL))):
                        reply = {"t": "SUP_OK", "name": name}
                    else:
                        reply = {"t": "SUP_ERROR", "err": f"{name} is not running"}
                elif t == "SUP_SAFE":
                    if bool(msg.get("on")):
                        self.modes.enter_safe(str(msg.get("reason") or "operator command"))
                    else:
                        self.modes.clear_safe()
                        for k in self.kids.values():
                            k.reset()
                    reply = {"t": "SUP_OK", "safe": self.modes.safe_reason is not None}
                elif t == "SUP_FILL":
                    err = self._start_fill(str(msg.get("level", "")))
                    reply = {"t": "SUP_ERROR", "err": err} if err else {"t": "SUP_OK"}
                else:
                    reply = {"t": "SUP_ERROR", "err": f"unknown request {t!r}"}
            except Exception as e:  # noqa: BLE001 — a bad request never kills the supervisor
                reply = {"t": "SUP_ERROR", "err": f"{type(e).__name__}: {e}"}
            try:
                self.ctrl.sendto(cbor2.dumps(reply), addr)
            except OSError:
                pass


def main() -> int:
    return Supervisor().run()


if __name__ == "__main__":
    raise SystemExit(main())
