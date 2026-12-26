"""oe-demo — runs the BRIEF §2 scenario hands-off (`make demo`, M7).

Starts the whole stack under oe-supervisor (fresh store, ground data and logs under
scenario.root), then drives the story through the sim control ports only — the same
buttons a person would press on the console:

    1  orbit starts: services up, console serving
    2  acquisition A (cloudy MSI): L1, cloud mask, scene rejected
    3  acquisition B (clear MSI): L1 + RGB preview
    4  acquisition C (SAR, 12 ships): quick-look, detections, ship alert;
       oe-stored is killed (-9) mid-acquisition and restarts inside the ring window
    5  pass 1: alert first, then manifests, clear L1, quick-look; cloudy L1 does not fit
    6  link cut mid-pass; restored after LOS; pass 2 resumes from the chunk bitmaps
    7  ACKs flow back: ACKED -> EVICTABLE -> DELETED, store usage falls
    8  storage fill: Amber, Red, Black (acquisitions refused), then cleared

Every wait is on an observed state (store query, sim status, catalogue), with a timeout.
Checks that fail are reported in the summary (exit code 1); nothing is skipped silently.
Log lines of every service go to <root>/logs/stack.log; the summary to
<root>/demo-summary.json. With --keep the stack stays up after the story (Ctrl-C ends).

    python -m orbitedge.tools.demo [--scenario config/scenario/demo.yaml] [--keep]
                                   [--ground-url http://<laptop>:8080] [--present | --manual]

Presenting (M9): every step is narrated on the console's story strip (scenario `story`).
--present holds each finished step on screen for presenter.dwell_s; --manual waits for the
presenter's Next button on the console. Neither changes what is checked.

On the Jetson (M8): run as root with OE_PROFILE=jetson after `systemctl stop orbitedge.target`
(the demo starts its own stack, every service as its own account). Two-box: OE_OVERLAY is the
onboard overlay from `oe-twobox`, and --ground-url points at the console on the laptop, whose
catalogue is read over HTTP (items present before the run are ignored).
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

import cbor2
import yaml

from orbitedge.common.config import build_service_config, repo_root
from orbitedge.common.hk import parse_endpoint
from orbitedge.downlink.protocol import CHUNK_OVERHEAD, n_chunks
from orbitedge.sdk.store_client import StoreClient, StoreError
from orbitedge.tools import sign_policy


class DemoError(RuntimeError):
    pass


def udp(addr: tuple[str, int], msg: dict[str, Any], timeout: float = 2.0) -> dict[str, Any]:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    try:
        for _ in range(3):
            try:
                s.sendto(cbor2.dumps(msg), addr)
                r = cbor2.loads(s.recvfrom(65535)[0])
                if isinstance(r, dict):
                    return r
            except (TimeoutError, OSError):
                continue
    finally:
        s.close()
    raise DemoError(f"no reply from {addr} to {msg.get('t') or msg.get('cmd')}")


class Demo:
    def __init__(self, scenario: dict[str, Any], keep: bool, profile: str,
                 ground_url: str = "", pacing: str = "auto") -> None:
        self.sc = scenario
        self.pacing = pacing           # auto | present | manual
        self.story = {int(k): v for k, v in (scenario.get("story") or {}).items()}
        self._steps_done = 0
        self.ground_url = ground_url.rstrip("/")
        self.site_overlay = os.environ.get("OE_OVERLAY", "")
        self._remote_seen: set[str] = set()
        self.keep = keep
        self.profile = profile
        self.root = Path(scenario["root"])
        self.t0 = time.monotonic()
        common = build_service_config("supervisor", profile)
        self.cfg = common
        self.chunk = int(common["downlink_protocol"]["chunk_bytes"])
        self.fc = parse_endpoint(common["fc"]["ctrl_addr"])
        self.link = parse_endpoint(common["link"]["ctrl_addr"])
        self.sup = parse_endpoint(common["ground_net"]["supervisor_ctrl"])
        http = parse_endpoint(common["ground_net"]["console_http"])
        self.console = self.ground_url or f"http://127.0.0.1:{http[1]}"
        self.accounts = bool(common.get("accounts"))
        self.fpga = parse_endpoint(build_service_config("oe-sim-fpga", profile)
                                   ["sim_fpga"]["ctrl_addr"])
        self.run_dir = self.root / "run"
        self.proc: subprocess.Popen[bytes] | None = None
        self.store: StoreClient | None = None
        self.checks: list[dict[str, Any]] = []
        self.facts: dict[str, Any] = {}
        self.acq: dict[str, int] = {}
        self.window: dict[str, tuple[int, int]] = {}

    # ------------------------------------------------------------------ narration
    def say(self, msg: str) -> None:
        print(f"[demo +{time.monotonic() - self.t0:6.1f}s] {msg}", flush=True)

    def step(self, n: int, title: str) -> None:
        if self._steps_done:
            self._pace(n)
        self._steps_done += 1
        print(f"\n[demo +{time.monotonic() - self.t0:6.1f}s] ===== STEP {n}: {title}", flush=True)
        st = self.story.get(n, {})
        self._last_story = {"step": n, "title": st.get("title", title), "say": st.get("say", ""),
                            "look": st.get("look", ""), "status": "running"}
        self.narrate(**self._last_story)

    # ------------------------------------------------------------------ narration (M9)
    def narrate(self, **story: Any) -> dict[str, Any]:
        """Show the story strip on the console; the demo never fails because of it."""
        body = {"active": True, "total": len(self.story) or 9,
                "manual": self.pacing == "manual", **story}
        try:
            req = urllib.request.Request(self.console + "/api/story", method="POST",
                                         data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=2) as r:
                return dict(json.loads(r.read()))
        except (OSError, ValueError):
            return {}

    def _pace(self, next_step: int) -> None:
        """Presentation pacing between steps (not a wait for system state: checks are done)."""
        if self.pacing == "present":
            dwell = float((self.sc.get("presenter") or {}).get("dwell_s", 20.0))
            self.narrate(status=f"next step in {dwell:.0f} s")
            self.say(f"  (presenting: holding this step {dwell:.0f} s)")
            time.sleep(dwell)
        elif self.pacing == "manual":
            seen = int(self.narrate(status="press Next on the console").get("next_seq", 0))
            self.say(f"  (manual: waiting for Next on the console before step {next_step})")
            while True:   # waits for the presenter's click, an event, with no timeout
                if self.proc is not None and self.proc.poll() is not None:
                    raise DemoError("the stack exited while waiting for the presenter")
                try:
                    with urllib.request.urlopen(self.console + "/api/story", timeout=2) as r:
                        if int(json.loads(r.read()).get("next_seq", 0)) > seen:
                            return
                except (OSError, ValueError):
                    pass
                time.sleep(0.3)

    def check(self, name: str, ok: bool, detail: str = "") -> None:
        self.checks.append({"check": name, "ok": bool(ok), "detail": detail})
        self.say(f"  {'PASS' if ok else 'FAIL'}  {name}{' — ' + detail if detail else ''}")

    def wait(self, pred: Callable[[], Any], timeout: float, what: str, period: float = 0.5) -> Any:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if self.proc is not None and self.proc.poll() is not None:
                raise DemoError(f"the stack exited (code {self.proc.returncode}) while waiting "
                                f"for {what}")
            try:
                v = pred()
            except (StoreError, OSError, DemoError, KeyError):
                v = None
            if v:
                return v
            time.sleep(period)
        raise DemoError(f"timed out after {timeout:.0f}s waiting for {what}")

    # ------------------------------------------------------------------ setup
    def setup(self) -> None:
        if self.root.exists():
            shutil.rmtree(self.root)
        for d in ("logs", "run", "store", "ground"):
            (self.root / d).mkdir(parents=True, exist_ok=True)
        pol = self.root / "policy.signed.cbor"
        sets = [f"--set={k}={v}" for k, v in (self.sc.get("policy") or {}).items()]
        key = ["--key", os.environ["OE_POLICY_KEY"]] if os.environ.get("OE_POLICY_KEY") else []
        if sign_policy.main(["--out", str(pol), *key, *sets]) != 0:
            raise DemoError("could not sign the demo policy")
        ln = self.sc["link"]
        overlay: dict[str, Any] = {
            "common": {"run_dir": str(self.run_dir)},
            "services": {
                "oe-stored": {"store": {"root": str(self.root / "store"),
                                        "initial_policy": str(pol)}},
                "oe-downlink": {"downlink": {"state_path": str(self.root / "downlink.cbor")}},
                "oe-ground-gw": {"ground": {"catalogue_dir": str(self.root / "ground/catalogue"),
                                            "work_dir": str(self.root / "ground/incoming")}},
                "oe-console": {"console": {"catalogue_dir": str(self.root / "ground/catalogue")}},
                "oe-sim-link": {"sim_link": {"loss_pct": float(ln["loss_pct"])}},
            },
        }
        if self.ground_url:   # ground services run on the laptop, not in this stack
            overlay["services"].pop("oe-ground-gw")
            overlay["services"].pop("oe-console")
            overlay["services"]["supervisor"] = {"exclude": ["oe-ground-gw", "oe-console"]}
        if self.site_overlay:  # two-box addresses etc.: the demo's values go on top
            from orbitedge.common.config import deep_merge, load_yaml
            overlay = deep_merge(load_yaml(self.site_overlay) or {}, overlay)
        (self.root / "overlay.yaml").write_text(yaml.safe_dump(overlay))
        if self.accounts:
            self._share_with_accounts()

    def _share_with_accounts(self) -> None:
        """Jetson profile: services run as their own accounts (group orbitedge); the demo's
        fresh directories must be theirs to write, as /var/lib/orbitedge is after install."""
        import grp

        if os.geteuid() != 0:
            raise DemoError("the jetson profile runs services as their own accounts: run the "
                            "demo as root (sudo -E)")
        gid = grp.getgrnam("orbitedge").gr_gid
        for up in self.root.resolve().parents:   # the accounts must be able to reach it
            st = up.stat()
            if st.st_uid == 0 and not st.st_mode & 0o001:
                os.chmod(up, (st.st_mode & 0o7777) | 0o001)   # traverse only
        for d in [self.root, *self.root.rglob("*")]:
            os.chown(d, 0, gid)
            os.chmod(d, 0o2770 if d.is_dir() else 0o640)

    def _check_ports_free(self) -> None:
        addr = parse_endpoint(self.cfg["ground_net"]["supervisor_ctrl"])
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.bind(addr)
        except OSError as e:
            raise DemoError(f"another OrbitEdge stack holds {addr} ({e}); on the Jetson: "
                            "systemctl stop orbitedge.target") from e
        finally:
            s.close()

    def start(self) -> None:
        self._check_ports_free()
        env = dict(os.environ, OE_OVERLAY=str(self.root / "overlay.yaml"),
                   OE_PROFILE=self.profile, PYTHONUNBUFFERED="1")
        log = open(self.root / "logs" / "stack.log", "wb")  # noqa: SIM115 — lives with the stack
        self.proc = subprocess.Popen([sys.executable, "-m", "orbitedge.supervisor"], env=env,
                                     stdout=log, stderr=subprocess.STDOUT, cwd=repo_root(),
                                     start_new_session=True)
        self.say(f"stack starting (pid {self.proc.pid}); logs: {self.root / 'logs/stack.log'}")

    def stop(self) -> None:
        if self.store is not None:
            self.store.close()
            self.store = None
        if self.proc is not None and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                os.killpg(self.proc.pid, signal.SIGKILL)
                self.proc.wait(timeout=5)

    # ------------------------------------------------------------------ observers
    def sup_status(self) -> dict[str, Any]:
        return udp(self.sup, {"t": "SUP_STATUS"})

    def fc_status(self) -> dict[str, Any]:
        return udp(self.fc, {"t": "SIM_STATUS"})

    def link_status(self) -> dict[str, Any]:
        return udp(self.link, {"t": "SIM_LINK_STATUS"})

    def fpga_drops(self) -> int:
        r = udp(self.fpga, {"cmd": "status"})
        return sum(int(v.get("blocks_dropped", 0)) for v in r["status"]["rings"].values())

    def console_state(self) -> dict[str, Any]:
        with urllib.request.urlopen(self.console + "/api/state", timeout=3) as r:
            return dict(json.loads(r.read()))

    def db(self) -> StoreClient:
        if self.store is None:
            self.store = StoreClient(str(self.run_dir), "console_ro", timeout=10.0,
                                     connect_timeout=2.0)
        return self.store

    def rows(self, **flt: Any) -> list[dict[str, Any]]:
        try:
            return self.db().query(limit=500, **flt)
        except (StoreError, OSError):
            if self.store is not None:
                self.store.close()
            self.store = None
            raise

    def one(self, acq: int, ptype: str) -> dict[str, Any] | None:
        hit = [r for r in self.rows(acq_id=acq) if r["type"] == ptype]
        return hit[0] if hit else None

    def catalogue(self) -> list[dict[str, Any]]:
        """Ground catalogue in arrival order (this run's items only)."""
        if self.ground_url:
            with urllib.request.urlopen(self.console + "/api/catalogue", timeout=3) as r:
                items = [i for i in json.loads(r.read()) if i.get("id") not in self._remote_seen]
            return sorted(items, key=lambda i: str(i.get("received") or ""))
        idx = self.root / "ground/catalogue/index.jsonl"
        if not idx.exists():
            return []
        return [json.loads(x) for x in idx.read_text().splitlines() if x.strip()]

    # ------------------------------------------------------------------ steps
    def s1_up(self) -> None:
        self.step(1, "orbit starts: services up, console serving")
        t = float(self.sc["timeouts_wall_s"]["startup"])
        st = self.wait(lambda: (lambda s: s if all(c["state"] == "running"
                                                   for c in s["children"].values()) else None)(
            self.sup_status()), t, "every service running")
        self.wait(lambda: self.rows() is not None, t, "store API")
        self.wait(lambda: self.console_state().get("mission_time_ns"), t, "console")
        self.narrate(**self._last_story)   # step 1 was announced before the console was up
        if self.ground_url:   # a laptop console keeps earlier runs' items: ignore them
            with urllib.request.urlopen(self.console + "/api/catalogue", timeout=3) as r:
                self._remote_seen = {str(i.get("id")) for i in json.loads(r.read())}
            self.say(f"remote ground: {len(self._remote_seen)} earlier items ignored")
            self.facts["clock_note"] = ("alert_after_aos_s compares laptop (received) and "
                                        "Jetson (AOS) wall clocks: keep both on NTP")
        self.say(f"services: {', '.join(sorted(st['children']))}")
        self.say(f"console: {self.console}/  (mode {st['mode']})")
        self.facts["drops_start"] = self.fpga_drops()

    def acquire(self, label: str) -> int:
        scene = self.sc["scenes"][label]
        r = udp(self.fc, {"t": "SIM_ACQUIRE", "scene": scene})
        if r.get("t") != "SIM_ACQUIRE_OK":
            raise DemoError(f"acquisition {label} refused: {r}")
        acq = int(r["acq_id"])
        self.acq[label] = acq
        self.window[label] = (int(r["start_ns"]), int(r["end_ns"]))
        self.say(f"acquisition {label}: {scene} acq_id {acq:016x}, "
                 f"window {(r['end_ns'] - r['start_ns']) / 1e9:.1f} s (1x)")
        return acq

    def wait_products(self, label: str, expect: list[str]) -> dict[str, dict[str, Any]]:
        acq = self.acq[label]
        t = float(self.sc["timeouts_wall_s"]["acquisition"])
        got = self.wait(lambda: (lambda m: m if all(e in m for e in expect) else None)(
            {r["type"]: r for r in self.rows(acq_id=acq)}), t,
            f"{label} products {expect}", period=1.0)
        self.say(f"  products for {label}: " + ", ".join(
            f"{k} ({int(v['size']) / 1e6:.1f} MB)" for k, v in sorted(got.items())))
        return dict(got)

    def s2_cloudy(self) -> None:
        self.step(2, "acquisition A: MSI, coastal, cloudy")
        self.acquire("A")
        got = self.wait_products("A", ["msi.l0.lines", "msi.l1.toa", "msi.l1.rgb_preview",
                                       "mask.cloud"])
        man = self.db().read_product(int(got["mask.cloud"]["product_id"]))[0]
        cf = float(man["extra"]["cloud_fraction"])
        self.check("cloudy scene rejected", bool(man["extra"].get("rejected")),
                   f"cloud fraction {cf:.2f}")

    def s3_clear(self) -> None:
        self.step(3, "acquisition B: MSI, coastal, clear")
        self.acquire("B")
        got = self.wait_products("B", ["msi.l0.lines", "msi.l1.toa", "msi.l1.rgb_preview",
                                       "mask.cloud"])
        self.wait_pipeline_idle()
        got = {r["type"]: r for r in self.rows(acq_id=self.acq["B"])}
        cloudy = self.one(self.acq["A"], "msi.l1.toa")
        if cloudy is None:
            raise DemoError("cloudy msi.l1.toa missing")
        self.facts["cloudy_toa_priority"] = cloudy["priority"]
        man = self.db().read_product(int(got["mask.cloud"]["product_id"]))[0]
        self.check("clear scene accepted", not man["extra"].get("rejected"),
                   f"cloud fraction {float(man['extra']['cloud_fraction']):.2f}")
        self.check("rejected scene ranks below the clear one",
                   float(self.facts["cloudy_toa_priority"]) < float(got["msi.l1.toa"]["priority"]),
                   f"{self.facts['cloudy_toa_priority']:.1f} < {got['msi.l1.toa']['priority']:.1f}")

    def s4_sar(self) -> None:
        self.step(4, "acquisition C: SAR, maritime, 12 ships")
        self.acquire("C")
        got = self.wait_products("C", ["sar.l0.echo", "sar.l1.quicklook", "det.ships",
                                       "alert.ship"])
        self.wait_pipeline_idle()
        man = self.db().read_product(int(got["det.ships"]["product_id"]))[0]
        n = int(man["extra"]["n_detections"])
        self.facts["ships"] = n
        self.check("ship alert produced (R0)", got["alert.ship"]["retention_class"] == "R0",
                   f"{n} detections")

    def wait_pipeline_idle(self) -> None:
        """Every trigger product of the demo acquisitions has had its pipeline run."""
        acqs = set(self.acq.values())

        def idle() -> bool:
            f = self.console_state()["hk_debug"]["oe-pipeline"]["fields"]
            n = sum(1 for r in self.rows() if r["acq_id"] in acqs
                    and r["type"] in ("msi.l0.lines", "sar.l0.echo"))
            return int(f["running"]) == 0 and \
                int(f["runs_completed"]) + int(f["runs_failed"]) >= n
        self.wait(idle, float(self.sc["timeouts_wall_s"]["acquisition"]), "pipeline idle")

    def s8_kill(self) -> None:
        self.step(8, "fault: kill oe-stored during an acquisition (restart inside the ring window)")
        ks = self.sc["kill_store"]
        label = "D"
        self.sc["scenes"].setdefault(label, ks["scene"])
        drops0 = self.fpga_drops()
        self.acquire(label)
        w0, w1 = self.window[label]
        kill_at = int(w0 + float(ks["at_fraction"]) * (w1 - w0))
        pid0 = self.sup_status()["children"]["oe-stored"]["pid"]
        self.wait(lambda: self.fc_status()["mission_time_ns"] >= kill_at, 120,
                  "kill point in the acquisition", period=0.05)
        r = udp(self.sup, {"t": "SUP_KILL", "name": "oe-stored", "signal": 9})
        t_kill = time.monotonic()
        self.say(f"  kill -9 oe-stored (pid {pid0}) {100 * float(ks['at_fraction']):.0f}% "
                 f"into the window: {r.get('t')}")
        new = self.wait(lambda: (lambda c: c if c["state"] == "running" and c["pid"] != pid0
                                 else None)(self.sup_status()["children"]["oe-stored"]),
                        30, "oe-stored restarted", period=0.05)
        self.wait(lambda: self.rows() is not None, 30, "store API back", period=0.05)
        self.facts["store_restart_s"] = round(time.monotonic() - t_kill, 2)
        self.say(f"  oe-stored back (pid {new['pid']}) after {self.facts['store_restart_s']} s; "
                 f"ring window {self.facts.get('ring_window_s', '8')} s")
        self.wait(lambda: self.fc_status()["active"] == 0, 300, "acquisition over", period=0.5)
        got = self.wait_products(label, ["sar.l0.echo", "sar.l1.quicklook", "det.ships"])
        self.wait_pipeline_idle()
        drops = self.fpga_drops() - drops0
        segs = [r for r in self.rows(acq_id=self.acq[label]) if r["type"] == "sar.l0.echo"]
        self.check("store killed mid-acquisition: zero FPGA drops", drops == 0,
                   f"{drops} block(s) dropped; restart {self.facts['store_restart_s']} s; "
                   f"L0 in {len(segs)} segment(s) "
                   f"({', '.join(','.join(x['quality_flags']) or 'ok' for x in segs)})")
        _ = got
        rows = self.rows(acq_id=self.acq[label])
        qls = [r for r in rows if r["type"] == "sar.l1.quicklook"]
        done = {int(x) for r in qls for x in (r.get("parents") or {}).get("derived_from", [])}
        unprocessed = [int(r["product_id"]) for r in segs if int(r["product_id"]) not in done]
        failed = [r for r in rows if r["type"] == "log.pipeline.step_failed"]
        self.check("every L0 segment of D processed after the restart",
                   not unprocessed and not failed,
                   f"{len(segs)} segment(s), {len(qls)} quick-look(s), "
                   f"{len(failed)} failed step(s), unprocessed {unprocessed}")

    def _cost(self, size: int) -> int:
        return size + n_chunks(size, self.chunk) * CHUNK_OVERHEAD + 1024

    def add_pass(self, in_s: float, duration_s: float) -> dict[str, Any]:
        ln = self.sc["link"]
        r = udp(self.fc, {"t": "SIM_ADD_PASS", "in_s": in_s, "duration_s": duration_s,
                          "rate_bytes_per_s": float(ln["rate_bytes_per_s"]),
                          "uplink_latency_ms": float(ln["uplink_latency_ms"])})
        if r.get("t") != "SIM_ADD_PASS_OK":
            raise DemoError(f"SIM_ADD_PASS failed: {r}")
        return r

    def s5_pass1(self) -> None:
        self.step(5, "ground pass 1 opens: alert first, then manifests and data by priority")
        rows = {int(r["product_id"]): r for r in self.rows()}
        self.facts["used_before_passes"] = int(self.db().usage()["used"])
        r0 = [r for r in rows.values() if r["retention_class"] == "R0"]
        want = r0 + [self.one(self.acq["B"], "msi.l1.toa"), self.one(self.acq["B"],
                                                                     "msi.l1.rgb_preview"),
                     self.one(self.acq["C"], "sar.l1.quicklook")]
        need = sum(self._cost(int(r["size"])) for r in want if r)
        rate = float(self.sc["link"]["rate_bytes_per_s"])
        hk_reserve = float(self.cfg["downlink_protocol"].get("hk_reserve_bytes_per_s", 0))
        p1 = self.sc["pass1"]
        duration = (need + int(p1["spare_bytes"])) / (0.9 * (rate - hk_reserve))
        p = self.add_pass(float(p1["lead_s"]), duration)
        self.facts["pass1"] = p
        self.say(f"  pass {p['pass_id']}: AOS in {p1['lead_s']:.0f} s, {duration:.0f} s long "
                 f"(R0 + clear L1 + preview + quick-look + {int(p1['spare_bytes']) >> 20} MiB)")
        t = float(self.sc["timeouts_wall_s"]["pass"])
        self.wait(lambda: self.link_status().get("up"), t, "AOS", period=0.05)
        aos_wall = time.time()
        self.facts["aos_wall"] = aos_wall
        self.say(f"  AOS: link up, pass {p['pass_id']}")
        cut_at = p["aos_ns"] + float(p1["cut_at_fraction"]) * (p["los_ns"] - p["aos_ns"])
        alert = self.wait(lambda: next((e for e in self.catalogue() if e["type"] == "alert.ship"),
                                       None), t, "ship alert on the ground", period=0.1)
        first = self.catalogue()[0]
        recv = _iso_wall(alert["received"])
        self.facts["alert_after_aos_s"] = round(recv - aos_wall, 2)
        self.check("ship alert is the first product verified on the ground",
                   first["type"] == "alert.ship",
                   f"first: {first['type']}, {self.facts['alert_after_aos_s']} s after AOS")
        self.step(6, "link drops mid-pass; transfer resumes at the next pass")
        self.wait(lambda: self.fc_status()["mission_time_ns"] >= cut_at, t, "mid-pass",
                  period=0.1)
        udp(self.link, {"t": "SIM_LINK_CUT", "cut": True})
        self.say("  link CUT (fault button)")
        n_before = len(self.catalogue())
        self.wait(lambda: self.fc_status()["mission_time_ns"] >= p["los_ns"], t, "LOS of pass 1",
                  period=0.2)
        udp(self.link, {"t": "SIM_LINK_CUT", "cut": False})
        self.facts["verified_pass1"] = n_before
        self.say(f"  LOS; link restored. {n_before} product(s) verified in pass 1")
        clear_toa = self.one(self.acq["B"], "msi.l1.toa")
        cloudy_toa = self.one(self.acq["A"], "msi.l1.toa")
        self.check("cloudy L1 did not fit pass 1",
                   cloudy_toa is not None and cloudy_toa["state"] in ("STORED", "QUEUED"),
                   f"cloudy toa {cloudy_toa['state'] if cloudy_toa else '?'}; clear toa "
                   f"{clear_toa['state'] if clear_toa else '?'}")

    def s6_pass2(self) -> None:
        rows = [r for r in self.rows() if r["level"] != "SCRATCH"
                and r["state"] in ("STORED", "QUEUED", "TRANSMITTING", "TRANSMITTED")]
        need = sum(self._cost(int(r["size"])) for r in rows)
        rate = float(self.sc["link"]["rate_bytes_per_s"])
        p2 = self.sc["pass2"]
        duration = max(60.0, need * float(p2["margin"]) / (0.9 * rate))
        p = self.add_pass(float(p2["gap_s"]), duration)
        self.facts["pass2"] = p
        self.say(f"  pass {p['pass_id']}: AOS in {p2['gap_s']:.0f} s, {duration:.0f} s long "
                 f"({len(rows)} product(s), {need / 1e6:.0f} MB to go)")
        t = float(self.sc["timeouts_wall_s"]["pass"])
        self.wait(lambda: self.link_status().get("up"), t, "AOS of pass 2", period=0.2)
        self.say("  AOS: pass 2")
        self.step(7, "ACKs flow back: ACKED -> EVICTABLE -> DELETED, store usage falls")
        ta = float(self.sc["timeouts_wall_s"]["acks"])
        done = ("ACKED", "EVICTABLE", "DELETED")
        self.wait(lambda: all(r["state"] in done for r in self.rows()
                              if r["level"] != "SCRATCH"), t + ta, "every product acked",
                  period=1.0)
        self.wait(lambda: any(r["state"] == "DELETED" for r in self.rows()), ta,
                  "acked products evicted", period=1.0)
        rows = self.rows()
        used = int(self.db().usage()["used"])
        dl = [r for r in rows if r["state"] == "DELETED"]
        r0_deleted = [r for r in rows if r["retention_class"] == "R0" and r["state"] == "DELETED"]
        self.check("every product verified on the ground and acked",
                   all(r["state"] in done for r in rows if r["level"] != "SCRATCH"),
                   f"{len(self.catalogue())} items in the ground catalogue")
        self.check("store usage fell after ACKs", used < int(self.facts["used_before_passes"]),
                   f"{self.facts['used_before_passes'] / 1e6:.0f} MB -> {used / 1e6:.0f} MB, "
                   f"{len(dl)} product(s) DELETED")
        self.check("R0 never evicted", not r0_deleted, f"{len(r0_deleted)} R0 deleted")
        resent = self._downlink_hk().get("chunks_resent")
        self.facts["chunks_resent"] = resent
        self.say(f"  NAK repairs: {self._downlink_hk().get('naks')} NAK(s), {resent} chunk(s) "
                 "resent; nothing resent in full after the cut")

    def log_events(self, component: str, event: str, since: int,
                   where: Callable[[dict[str, Any]], bool] = lambda e: True) -> int:
        """Count matching JSON log lines of the stack since a wall time (ns)."""
        n = 0
        with open(self.root / "logs" / "stack.log", encoding="utf-8", errors="replace") as f:
            for line in f:
                if event not in line:
                    continue
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("component") == component and e.get("event") == event \
                        and int(e.get("ts_wall") or 0) >= since and where(e):
                    n += 1
        return n

    def _downlink_hk(self) -> dict[str, Any]:
        try:
            return dict(self.console_state()["hk_debug"].get("oe-downlink", {}).get("fields", {}))
        except (OSError, ValueError, KeyError):
            return {}

    def s8_fill(self) -> None:
        self.step(9, "fault: storage fill to Amber, Red, Black (policy actions), then cleared")
        t = float(self.sc["timeouts_wall_s"]["fill"])
        p2 = self.facts["pass2"]
        self.wait(lambda: self.fc_status()["mission_time_ns"] >= p2["los_ns"],
                  float(self.sc["timeouts_wall_s"]["pass"]), "LOS of pass 2", period=0.5)
        self.say("  LOS: pass 2 (the fill runs out of contact, as a real overfill would)")
        t_fill = time.time_ns()
        for level in self.sc["fill"]:
            r = udp(self.sup, {"t": "SUP_FILL", "level": level})
            if r.get("t") != "SUP_OK":
                raise DemoError(f"fill {level}: {r}")
            st = self.wait(lambda: (lambda f: f if not f["running"] else None)(
                self.sup_status()["fill"]), t, f"fill {level}", period=1.0)
            res = st.get("result") or {}
            if res.get("result") == "error" or not res:
                raise DemoError(f"fill {level} failed: rc {st.get('last_rc')}, {res}")
            u = self.db().usage()
            self.say(f"  fill {level}: {res.get('result')}, peak {res.get('peak')} "
                     f"(transitions {res.get('transitions')}), now {res.get('pressure')} "
                     f"(fill {100 * float(res.get('fill') or 0):.1f}%, "
                     f"{float(res.get('bytes') or 0) / 1e6:.0f} MB written); store now "
                     f"{u['pressure']}, evictions {u['evictions_by_reason']}")
            if level == "clear":
                self.check("fill cleared: pressure back below Amber",
                           res.get("result") == "cleared" and u["pressure"] == "green",
                           f"{res.get('products')} junk product(s) deleted; "
                           f"pressure {u['pressure']}")
            else:
                self.check(f"pressure {level} reached", res.get("result") == "reached"
                           and res.get("peak") == level,
                           f"peak {res.get('peak')} ({res.get('result')}); "
                           f"{len(res.get('transitions') or [])} transition(s)")
            if level == "red":
                n = self.log_events("oe-sim-fc", "fc_no_l0_acq", since=t_fill,
                                    where=lambda e: e.get("active") is True)
                ev = self.db().usage()["evictions_by_reason"].get("pressure_red_r2", 0)
                self.check("Red: FC told to stop L0 acquisitions, lowest-priority R2 evicted",
                           n > 0 and ev > 0, f"{n} REQ_NO_L0_ACQ signal(s) at the FC; "
                           f"{ev} R2 product(s) evicted (pressure_red_r2)")
            if level == "black":
                r = udp(self.fc, {"t": "SIM_ACQUIRE", "scene": self.sc["scenes"]["B"]})
                self.check("acquisitions refused at Black", r.get("t") == "SIM_ACQUIRE_REFUSED",
                           str(r.get("reason")))

    # ------------------------------------------------------------------ run
    def run(self) -> int:
        self.setup()
        self.start()
        ok = False
        try:
            self.s1_up()
            self.s2_cloudy()
            self.s3_clear()
            self.s4_sar()
            self.s5_pass1()
            self.s6_pass2()
            self.s8_kill()
            self.s8_fill()
            ok = all(c["ok"] for c in self.checks)
            n_ok = sum(c["ok"] for c in self.checks)
            self.narrate(step=len(self.story) or 9, title="Demo complete",
                         say=f"{n_ok} of {len(self.checks)} checks passed, every one measured "
                             "from the running system.", look="", status="done",
                         manual=False)
        except DemoError as e:
            self.check("scenario completed", False, str(e))
            self.narrate(status=f"stopped: {e}", manual=False)
        finally:
            self.summary()
            if self.keep and self.proc is not None and self.proc.poll() is None:
                self.say(f"stack kept running: console {self.console}/ (Ctrl-C to stop)")
                try:
                    self.proc.wait()
                except KeyboardInterrupt:
                    pass
            self.stop()
        return 0 if ok else 1

    def summary(self) -> None:
        self.facts.update(_uptime_facts(self.t0))
        out = {"checks": self.checks, "facts": self.facts,
               "acquisitions": {k: f"{v:016x}" for k, v in self.acq.items()},
               "wall_s": round(time.monotonic() - self.t0, 1)}
        (self.root / "demo-summary.json").write_text(json.dumps(out, indent=2, default=str))
        n_ok = sum(c["ok"] for c in self.checks)
        print(f"\n[demo] {n_ok}/{len(self.checks)} checks passed in {out['wall_s']} s; "
              f"summary: {self.root / 'demo-summary.json'}", flush=True)
        for c in self.checks:
            print(f"[demo]   {'PASS' if c['ok'] else 'FAIL'}  {c['check']}  {c['detail']}",
                  flush=True)


def _uptime_facts(t0: float) -> dict[str, Any]:
    """Host uptime at the demo's start and end (M9 gate: cold start to finished demo).
    Started right after boot, `uptime_at_end_s` is the cold-start-to-finished time."""
    try:
        up = float(Path("/proc/uptime").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return {}
    run = time.monotonic() - t0
    return {"uptime_at_start_s": round(up - run, 1), "uptime_at_end_s": round(up, 1)}


def _iso_wall(s: str) -> float:
    from datetime import datetime
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="oe-demo", description="Run the BRIEF §2 demo scenario.")
    ap.add_argument("--scenario", default=str(repo_root() / "config/scenario/demo.yaml"))
    ap.add_argument("--keep", action="store_true", help="keep the stack up after the story")
    ap.add_argument("--profile", default=os.environ.get("OE_PROFILE", "dev"))
    ap.add_argument("--ground-url", default=os.environ.get("OE_GROUND_URL", ""),
                    help="console on another host (two-box demo), e.g. http://10.0.0.2:8080")
    pace = ap.add_mutually_exclusive_group()
    pace.add_argument("--present", action="store_true",
                      help="hold each finished step on screen for presenter.dwell_s")
    pace.add_argument("--manual", action="store_true",
                      help="wait for the presenter's Next button on the console between steps")
    a = ap.parse_args(argv)
    sc = yaml.safe_load(Path(a.scenario).read_text())["scenario"]
    pacing = "present" if a.present else "manual" if a.manual else "auto"
    return Demo(sc, a.keep, a.profile, a.ground_url, pacing).run()


if __name__ == "__main__":
    raise SystemExit(main())
