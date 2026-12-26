"""oe-bench — Jetson benchmarks for the M8 gate (BRIEF §11) -> docs/bench/<host>-<date>.md.

  sweep      ingest throughput: the real chain (oe-sim-fc, oe-sim-fpga, adapters, oe-stored)
             at rate_scale 1.0, 1.5, 2, 3, ... until the first FPGA drop or adapter seq gap;
             one SAR and one MSI acquisition per step, everything committed by oe-stored
  write      sustained L0 write rate of oe-stored (tools/bench_ingest, the M3 measurement)
  quicklook  sar_quicklook focusing time, NumPy vs CuPy (OE_GPU=on), on the SAR scene
  all        the three above, with RAM and temperatures sampled throughout (tegrastats on
             the Jetson, /proc + /sys/class/thermal elsewhere), and the Markdown report

    python -m orbitedge.tools.bench all [--rates 1,1.5,2,3,4,6] [--out docs/bench]
    python -m orbitedge.tools.bench sweep|write|quicklook [...]

Each number comes from a run in this process tree; a step that cannot run (no CuPy, no
scenes) is reported as not run with the reason, never estimated.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import platform
import re
import shutil
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import cbor2
import yaml

from orbitedge.common.config import build_service_config, repo_root
from orbitedge.common.hk import parse_endpoint
from orbitedge.common.sysstat import SysStat

SAR_SCENE = "sar_maritime_12ships"
MSI_SCENE = "msi_coast_clear"
INGEST_SERVICES = {"oe-sim-fc", "oe-sim-fpga", "oe-adapter-sar", "oe-adapter-msi", "oe-stored"}


def _profile() -> str:
    return os.environ.get("OE_PROFILE", "dev")


def _udp(addr: tuple[str, int], msg: dict[str, Any], timeout: float = 2.0) -> dict[str, Any]:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    try:
        s.sendto(cbor2.dumps(msg), addr)
        r = cbor2.loads(s.recvfrom(65535)[0])
        return r if isinstance(r, dict) else {}
    finally:
        s.close()


# ----------------------------------------------------------------- system monitor
class SysMonitor:
    """RAM and temperatures sampled once a second in the background; peak per phase."""

    def __init__(self) -> None:
        self.samples: list[dict[str, Any]] = []
        self.phase = "idle"
        self._stop = threading.Event()
        self._tegra: subprocess.Popen[str] | None = None
        self.source = "proc"
        if shutil.which("tegrastats"):
            self.source = "tegrastats"
        self._t = threading.Thread(target=self._run, daemon=True)

    def start(self) -> SysMonitor:
        self._t.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._tegra and self._tegra.poll() is None:
            self._tegra.terminate()
        self._t.join(timeout=3)

    def _run(self) -> None:
        if self.source == "tegrastats":
            self._tegra = subprocess.Popen(["tegrastats", "--interval", "1000"],
                                           stdout=subprocess.PIPE, text=True)
            assert self._tegra.stdout is not None
            for line in self._tegra.stdout:
                if self._stop.is_set():
                    break
                self.samples.append({"phase": self.phase, **parse_tegrastats(line)})
            return
        stat = SysStat()
        while not self._stop.wait(1.0):
            self.samples.append({"phase": self.phase, **stat.sample()})

    def summary(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for s in self.samples:
            p = out.setdefault(s["phase"], {"samples": 0, "ram_used_mb_peak": 0, "temps_peak": {},
                                            "cpu_pct_peak": 0.0})
            p["samples"] += 1
            p["ram_used_mb_peak"] = max(p["ram_used_mb_peak"], s.get("ram_used_mb", 0))
            p["cpu_pct_peak"] = max(p["cpu_pct_peak"], s.get("cpu_pct", 0.0))
            for k, v in s.get("temps", {}).items():
                p["temps_peak"][k] = max(p["temps_peak"].get(k, -273.0), v)
        return out


_TEGRA_RAM = re.compile(r"RAM (\d+)/(\d+)MB")
_TEGRA_TEMP = re.compile(r"(\w+)@(-?[\d.]+)C")
_TEGRA_CPU = re.compile(r"CPU \[([^\]]*)\]")


def parse_tegrastats(line: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    m = _TEGRA_RAM.search(line)
    if m:
        out["ram_used_mb"], out["ram_total_mb"] = int(m.group(1)), int(m.group(2))
    out["temps"] = {k.lower(): float(v) for k, v in _TEGRA_TEMP.findall(line)}
    m = _TEGRA_CPU.search(line)
    if m:
        loads = [int(x.split("%")[0]) for x in m.group(1).split(",") if "%" in x]
        out["cpu_pct"] = round(sum(loads) / len(loads), 1) if loads else 0.0
    return out


# ----------------------------------------------------------------- ingest sweep
class IngestStack:
    """The supervisor with only the ingest services, on a scratch store and run dir."""

    def __init__(self, work: Path, rate: float) -> None:
        self.work = work
        self.rate = rate
        sup = build_service_config("supervisor", _profile())
        names = [s["name"] for s in sup["services"]]
        self.cfg = sup
        self.fc = parse_endpoint(sup["fc"]["ctrl_addr"])
        self.fpga = parse_endpoint(build_service_config("oe-sim-fpga", _profile())
                                   ["sim_fpga"]["ctrl_addr"])
        self.sup_ctrl = parse_endpoint(sup["ground_net"]["supervisor_ctrl"])
        for d in ("run", "store", "logs"):
            (work / d).mkdir(parents=True, exist_ok=True)
        overlay = {"common": {"run_dir": str(work / "run"), "rate_scale": rate},
                   "services": {"supervisor": {"exclude": sorted(set(names) - INGEST_SERVICES)},
                                "oe-stored": {"store": {"root": str(work / "store")}}}}
        site = os.environ.get("OE_OVERLAY")
        if site:
            from orbitedge.common.config import deep_merge, load_yaml
            overlay = deep_merge(load_yaml(site) or {}, overlay)
        (work / "overlay.yaml").write_text(yaml.safe_dump(overlay))
        if sup.get("accounts"):
            import grp
            gid = grp.getgrnam("orbitedge").gr_gid
            for path in [work, *work.rglob("*")]:
                os.chown(path, 0, gid)
                os.chmod(path, 0o2770 if path.is_dir() else 0o640)
        self.proc: subprocess.Popen[bytes] | None = None

    def start(self, timeout: float = 120.0) -> None:
        env = dict(os.environ, OE_OVERLAY=str(self.work / "overlay.yaml"),
                   OE_PROFILE=_profile(), PYTHONUNBUFFERED="1")
        self.log = open(self.work / "logs" / "stack.log", "wb")  # noqa: SIM115
        self.proc = subprocess.Popen([sys.executable, "-m", "orbitedge.supervisor"], env=env,
                                     stdout=self.log, stderr=subprocess.STDOUT, cwd=repo_root(),
                                     start_new_session=True)
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if self.proc.poll() is not None:
                raise RuntimeError(f"stack exited rc={self.proc.returncode}; see {self.log.name}")
            try:
                st = _udp(self.sup_ctrl, {"t": "SUP_STATUS"}, timeout=1.0)
                kids = st.get("children", {})
                if kids and all(c["state"] == "running" for c in kids.values()) and \
                        _udp(self.fc, {"t": "SIM_STATUS"}).get("t") == "SIM_STATUS_OK":
                    return
            except (OSError, ValueError):
                pass
            time.sleep(0.5)
        raise RuntimeError("ingest stack not up in time")

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                os.killpg(self.proc.pid, signal.SIGKILL)
                self.proc.wait()
        self.log.close()

    def fpga_rings(self) -> dict[str, Any]:
        return dict(_udp(self.fpga, {"cmd": "status"})["status"]["rings"])

    def gaps(self) -> int:
        n = 0
        for line in (self.work / "logs" / "stack.log").read_text(errors="replace").splitlines():
            if '"OE-ADPT-GAP"' in line:
                n += 1
        return n

    def sustained(self, sustain_s: float, timeout: float) -> dict[str, Any]:
        """SAR and MSI acquisitions chained back to back (two parallel chains) for at least
        `sustain_s` mission seconds each: longer than the rings' buffer, so the store must
        keep up rather than the rings absorbing a burst."""
        from orbitedge.sdk.store_client import StoreClient
        acqs: list[dict[str, Any]] = []
        for scene in (SAR_SCENE, MSI_SCENE):
            after, covered = 0, 0.0
            while covered < sustain_s:
                r = _udp(self.fc, {"t": "SIM_ACQUIRE", "scene": scene, "after_ns": after})
                if r.get("t") != "SIM_ACQUIRE_OK":
                    raise RuntimeError(f"acquire {scene}: {r}")
                acqs.append(r)
                covered += (int(r["end_ns"]) - int(r["start_ns"])) / 1e9
                after = int(r["end_ns"]) + 1
        t_first = min(int(a["start_ns"]) for a in acqs)
        t_last = max(int(a["end_ns"]) for a in acqs)
        t0 = time.monotonic()
        end = t0 + timeout
        c = StoreClient(str(self.work / "run"), "console_ro", timeout=10.0)
        last: tuple[int, int] | None = None
        ids = {int(a["acq_id"]) for a in acqs}
        try:
            # Done when the FC windows are over and the committed L0 (count, bytes) stopped
            # changing over two polls: the adapters seal at end of each acquisition.
            while time.monotonic() < end:
                st = _udp(self.fc, {"t": "SIM_STATUS"})
                rows = [x for x in c.query(limit=5000) if ".l0." in x["type"]
                        and int(x["acq_id"]) in ids]
                now = (len(rows), sum(int(x["size"]) for x in rows))
                settled = int(st.get("active", 1)) == 0 and rows and now == last
                last = now
                if settled:
                    span_s = (t_last - t_first) / 1e9
                    return {"acquisitions": len(acqs), "span_s": round(span_s, 2),
                            "settle_wall_s": round(time.monotonic() - t0, 2),
                            "l0_bytes": now[1], "l0_products": now[0]}
                time.sleep(0.5)
        finally:
            c.close()
        raise RuntimeError(f"L0 not committed within {timeout:.0f} s")


def sweep(rates: list[float], sustain_s: float, mon: SysMonitor,
          keep: Path | None) -> list[dict[str, Any]]:
    out = []
    for rate in rates:
        work = Path(tempfile.mkdtemp(prefix=f"oe-bench-{rate}-"))
        mon.phase = f"ingest x{rate:g}"
        st = IngestStack(work, rate)
        row: dict[str, Any] = {"rate_scale": rate}
        try:
            st.start()
            before = st.fpga_rings()
            res = st.sustained(sustain_s, timeout=900.0)
            after = st.fpga_rings()
            drops = {k: int(after[k]["blocks_dropped"]) - int(before[k]["blocks_dropped"])
                     for k in after}
            row.update(res, drops=drops, gaps=st.gaps(),
                       slot_count={k: int(v["slot_count"]) for k, v in after.items()})
            row["ingest_mb_s"] = round(res["l0_bytes"] / 1e6 / max(res["span_s"], 1e-3), 1)
        except Exception as e:  # noqa: BLE001 — recorded in the report, the sweep stops
            row["error"] = str(e)
        finally:
            st.stop()
            if keep is None:
                shutil.rmtree(work, ignore_errors=True)
        out.append(row)
        print(f"[bench] ingest x{rate:g}: " + json.dumps(
            {k: row.get(k) for k in ("ingest_mb_s", "drops", "gaps", "error")}), flush=True)
        if row.get("error") or sum(row.get("drops", {}).values()) or row.get("gaps"):
            break
    return out


# ----------------------------------------------------------------- L0 write rate
def write_rate(mb: int, mon: SysMonitor) -> dict[str, Any]:
    mon.phase = "l0 write"
    sup = build_service_config("supervisor", _profile())
    bin_dir = os.environ.get("OE_BIN_DIR", sup.get("bin_dir", "build/bin"))
    root = build_service_config("oe-stored", _profile())["store"]["root"]
    # Same filesystem as the real store (the loopback ext4 mounted AT the store root on the
    # Jetson): a scratch dir inside it, removed afterwards; the store is stopped meanwhile.
    scratch = Path(root) / "bench-scratch" if _profile() == "jetson" else None
    args = [sys.executable, "-m", "orbitedge.tools.bench_ingest", "--bin", str(bin_dir),
            "--mb", str(mb)]
    if scratch is not None:
        scratch.mkdir(parents=True, exist_ok=True)
        args += ["--dir", str(scratch)]
    try:
        r = subprocess.run(args, capture_output=True, text=True)
    finally:
        if scratch is not None:
            shutil.rmtree(scratch, ignore_errors=True)
    try:
        res = json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"error": f"bench_ingest rc {r.returncode}: {(r.stderr or r.stdout)[-400:]}"}
    return dict(res)


# ----------------------------------------------------------------- sar_quicklook
def load_sar_scene(path: Path) -> tuple[Any, Any]:
    import numpy as np

    from orbitedge.contracts import ids
    from orbitedge.tools.scenegen.baq import decode_block
    from orbitedge.tools.scenegen.oescene import iter_blocks, read_header
    rows, replica = [], None
    with open(path, "rb") as fh:
        read_header(fh)
        for hdr, payload in iter_blocks(fh):
            if hdr.kind == ids.OE_BK_SAR_ECHO:
                rows.append(decode_block(payload, hdr.lines, hdr.samples_or_px))
            elif hdr.kind == ids.OE_BK_SAR_CAL and replica is None:
                replica = decode_block(payload, hdr.lines, hdr.samples_or_px)[0]
    if not rows or replica is None:
        raise ValueError(f"{path}: no echo or CAL blocks")
    return np.concatenate(rows).astype(np.complex64), replica


def quicklook(repeats: int, mon: SysMonitor) -> dict[str, Any]:
    plugin_dir = Path(build_service_config("oe-pipeline", _profile())["pipeline"]
                      ["plugin_dirs"][0])
    if not plugin_dir.is_absolute():
        plugin_dir = repo_root() / plugin_dir
    sys.path.insert(0, str(plugin_dir))
    from orbitedge.sdk import gpu
    from sar_quicklook.core import Instrument, focus, to_log8  # type: ignore[import-not-found]
    pcfg = yaml.safe_load((plugin_dir / "sar_quicklook" / "plugin.yaml").read_text())["config"]
    scenes = Path(build_service_config("oe-sim-fpga", _profile())["scenes_dir"])
    if not scenes.is_absolute():
        scenes = repo_root() / scenes
    cube0, replica = load_sar_scene(scenes / f"{SAR_SCENE}.oescene")
    ml = int(pcfg["ml_azimuth"])
    cube0 = cube0[: cube0.shape[0] // ml * ml]
    ins = Instrument.from_config(pcfg["instrument"])
    out: dict[str, Any] = {"shape": list(cube0.shape)}
    for mode in ("off", "on"):
        mon.phase = f"quicklook {'gpu' if mode == 'on' else 'cpu'}"
        try:
            be = gpu.select(mode)
        except Exception as e:  # noqa: BLE001 — no CuPy / no CUDA: reported, not estimated
            out[mode] = {"error": f"backend unavailable: {e}"}
            continue
        times = []
        for _ in range(repeats + 1):        # the first run warms caches / CUDA plans
            t0 = time.perf_counter()
            d = be.to_device(cube0.copy())
            mag = focus(be.xp, d, be.to_device(replica), ins, ml_az=ml,
                        doppler_fraction=float(pcfg["doppler_fraction"]),
                        chunk=int(pcfg["chunk"]))
            img, _ = to_log8(be.xp, mag, float(pcfg["dynamic_range_db"]),
                             float(pcfg["floor_percentile"]))
            be.to_host(img)
            be.synchronize()
            times.append(time.perf_counter() - t0)
            del d, mag, img
        out[mode] = {"backend": be.name, "reason": getattr(be, "reason", ""),
                     "first_s": round(times[0], 3),
                     "median_s": round(statistics.median(times[1:]), 3),
                     "runs": [round(t, 3) for t in times[1:]]}
    return out


# ----------------------------------------------------------------- report
def host_facts() -> dict[str, Any]:
    f: dict[str, Any] = {"host": platform.node(), "machine": platform.machine(),
                         "kernel": platform.release(), "python": platform.python_version(),
                         "profile": _profile()}
    for p in ("/proc/device-tree/model", "/etc/nv_tegra_release"):
        try:
            f[Path(p).name] = Path(p).read_text(errors="replace").strip("\x00\n ")[:120]
        except OSError:
            pass
    try:
        f["nvpmodel"] = subprocess.run(["nvpmodel", "-q"], capture_output=True, text=True,
                                       timeout=5).stdout.strip().replace("\n", " ")
    except (OSError, subprocess.TimeoutExpired):
        pass
    return f


def report(res: dict[str, Any]) -> str:
    h = res["host"]
    L = [f"# Benchmarks — {h['host']} ({h.get('model', h['machine'])}), {res['date']}", "",
         "Produced by `python -m orbitedge.tools.bench all` (M8). Raw numbers: the JSON beside "
         "this file.", "", "## Host", ""]
    L += [f"- **{k}**: {v}" for k, v in h.items()]
    L += ["", "## Ingest throughput (rate_scale sweep until first drops)", "",
          f"SAR and MSI acquired at once, each chained back to back for ≥ {res.get('sustain_s')}"
          " mission s (longer than the rings' buffer); ingest = committed L0 bytes / span.", "",
          "| rate_scale | acquisitions | span s | L0 MB | ingest MB/s | settle s | FPGA drops | "
          "adapter gaps | ring slots (sar0/msi0) | note |",
          "|---:|---:|---:|---:|---:|---:|---|---:|---|---|"]
    for r in res.get("sweep", []):
        L.append(f"| {r['rate_scale']:g} | {r.get('acquisitions', '—')} | {r.get('span_s', '—')}"
                 f" | {round(r.get('l0_bytes', 0) / 1e6, 1)} | {r.get('ingest_mb_s', '—')}"
                 f" | {r.get('settle_wall_s', '—')} | {r.get('drops', '—')} | {r.get('gaps', '—')}"
                 f" | {r.get('slot_count', {}).get('sar0', '—')}/"
                 f"{r.get('slot_count', {}).get('msi0', '—')} | {r.get('error', '')} |")
    w = res.get("write", {})
    L += ["", "## L0 write rate (oe-stored, sustained, seal + fsync included)", ""]
    L += [f"- {k}: {v}" for k, v in w.items()] or ["- not run"]
    q = res.get("quicklook", {})
    L += ["", f"## sar_quicklook: CPU vs GPU (cube {q.get('shape')})", "",
          "| backend | first run s | median s | runs |", "|---|---:|---:|---|"]
    for mode in ("off", "on"):
        e = q.get(mode, {})
        if "error" in e:
            L.append(f"| OE_GPU={mode} | — | — | not run: {e['error']} |")
        elif e:
            L.append(f"| {e['backend']} (OE_GPU={mode}) | {e['first_s']} | {e['median_s']} | "
                     f"{e['runs']} |")
    L += ["", f"## RAM and temperatures under load (source: {res.get('monitor_source')})", "",
          "| phase | samples | RAM used peak MB | CPU peak % | temperatures peak °C |",
          "|---|---:|---:|---:|---|"]
    for ph, s in res.get("system", {}).items():
        temps = ", ".join(f"{k} {v:.1f}" for k, v in sorted(s["temps_peak"].items()))
        L.append(f"| {ph} | {s['samples']} | {s['ram_used_mb_peak']} | {s['cpu_pct_peak']} | "
                 f"{temps or '—'} |")
    return "\n".join(L) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="oe-bench", description=__doc__.split("\n\n")[0])
    ap.add_argument("what", choices=["all", "sweep", "write", "quicklook"])
    ap.add_argument("--rates", default="1,1.5,2,3,4,6,8")
    ap.add_argument("--sustain-s", type=float, default=30.0,
                    help="mission seconds of back-to-back data per stream and rate")
    ap.add_argument("--write-mb", type=int, default=4096)
    ap.add_argument("--repeats", type=int, default=3)
    ap.add_argument("--out", default=str(repo_root() / "docs" / "bench"))
    ap.add_argument("--keep", help="keep sweep work dirs here (debug)")
    a = ap.parse_args(argv)
    mon = SysMonitor().start()
    res: dict[str, Any] = {"date": dt.date.today().isoformat(), "host": host_facts(),
                           "monitor_source": mon.source}
    try:
        if a.what in ("all", "sweep"):
            res["sustain_s"] = a.sustain_s
            res["sweep"] = sweep([float(x) for x in a.rates.split(",")], a.sustain_s, mon,
                                 Path(a.keep) if a.keep else None)
        if a.what in ("all", "write"):
            res["write"] = write_rate(a.write_mb, mon)
        if a.what in ("all", "quicklook"):
            res["quicklook"] = quicklook(a.repeats, mon)
    finally:
        mon.phase = "idle"
        mon.stop()
    res["system"] = mon.summary()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    stem = f"{res['host']['host']}-{res['date']}"
    (out / f"{stem}.json").write_text(json.dumps(res, indent=2, default=str))
    (out / f"{stem}.md").write_text(report(res))
    print(f"[bench] wrote {out / (stem + '.md')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
