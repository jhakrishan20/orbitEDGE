"""Power-cut test tooling (BRIEF §11 M8; procedure: scripts/powercut-procedure.md).

The human pulls the power; this tool does everything around the pull:

  arm      before a pull: number the pull, note the store's boot_count, write armed.json
  ingest   keep acquisitions going (one after another) so the pull lands during ingest;
           a heartbeat file, fsynced every second, records how far ingest got
  check    after the reboot, BEFORE the services start (oe-powercut-check.service): if a pull
           is armed, start oe-stored alone so it recovers, record boot_count / recovery time
           / quarantined / segments recovered from its OE-STORE-RECOVERY line, stop it
           cleanly, run fsck I1-I7 on the stopped store, write pull-NN.json, disarm
  report   all pulls as a Markdown table (for docs/gates/M8.md)

    python -m orbitedge.tools.powercut arm [--note TEXT]
    python -m orbitedge.tools.powercut ingest [--scenes a,b] [--duration-s N]
    python -m orbitedge.tools.powercut check [--strict]
    python -m orbitedge.tools.powercut report [--out FILE]

Results live in powercut.dir (default /var/lib/orbitedge/powercut on the Jetson). Pass /
fail per pull: boot_count went up by exactly one, oe-stored recovered and reached READY,
and fsck reported no violation. `check` without an armed pull does nothing (normal boots).
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from orbitedge.common.config import build_service_config, repo_root

DEFAULT_SCENES = ["sar_maritime_12ships", "msi_coast_clear", "sar_empty_sea", "msi_coast_cloudy"]
STORE_START_TIMEOUT_S = 300.0   # recovery of a full 8 GiB store on the Jetson stays well under
STORE_STOP_TIMEOUT_S = 30.0


def _profile() -> str:
    return os.environ.get("OE_PROFILE", "dev")


def result_dir() -> Path:
    env = os.environ.get("OE_POWERCUT_DIR")
    if env:
        return Path(env)
    return Path("/var/lib/orbitedge/powercut") if _profile() == "jetson" else (
        Path("/tmp/orbitedge/powercut"))


def _store_cfg() -> dict[str, Any]:
    """oe-stored's config exactly as the supervisor would build it (profile + OE_OVERLAY)."""
    from orbitedge.supervisor.__main__ import load_overlay, service_config

    return service_config("oe-stored", _profile(), load_overlay())


def _store_paths() -> tuple[Path, Path]:
    cfg = _store_cfg()
    root = Path(cfg["store"]["root"])
    key = Path(cfg["store"]["signing_key"])
    if not key.is_absolute():
        key = repo_root() / key
    return root, Path(str(key) + ".pub")


def read_boot_count(root: Path) -> int | None:
    try:
        return int((root / "state" / "boot_count").read_text().strip())
    except (OSError, ValueError):
        return None


def _write_json(path: Path, data: dict[str, Any]) -> None:
    """Durable write: this file must survive the very power cut it describes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, sort_keys=True)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _pulls(d: Path) -> list[dict[str, Any]]:
    out = []
    for p in sorted(d.glob("pull-*.json")):
        r = _read_json(p)
        if r is not None:
            out.append(r)
    return out


# ------------------------------------------------------------------------------- arm
def cmd_arm(note: str) -> int:
    d = result_dir()
    if _read_json(d / "armed.json"):
        print(f"powercut: a pull is already armed ({d / 'armed.json'}); run `check` first",
              file=sys.stderr)
        return 1
    root, _ = _store_paths()
    n = max([int(r.get("pull", 0)) for r in _pulls(d)] + [0]) + 1
    armed = {"pull": n, "armed_wall": time.time(), "boot_count_before": read_boot_count(root),
             "store_root": str(root), "note": note}
    _write_json(d / "armed.json", armed)
    print(json.dumps(armed, sort_keys=True))
    return 0


# ---------------------------------------------------------------------------- ingest
def cmd_ingest(scenes: list[str], duration_s: float) -> int:
    from orbitedge.sim.fc.ctl import request

    d = result_dir()
    armed = _read_json(d / "armed.json")
    if not armed:
        print("powercut: nothing armed (run `arm` first)", file=sys.stderr)
        return 1
    addr = build_service_config("oe-sim-fc", _profile())["fc"]["ctrl_addr"]
    hb_path = d / "ingest-heartbeat.json"
    t0 = time.time()
    issued = 0
    last: dict[str, Any] = {}
    i = 0
    print(f"powercut: ingest running for pull {armed['pull']}; pull the power any time",
          flush=True)
    while duration_s <= 0 or time.time() - t0 < duration_s:
        try:
            st = request(addr, {"t": "SIM_STATUS"}, timeout=2.0)
        except TimeoutError:
            st = {"t": "SIM_ERROR", "err": "fc not answering"}
        if st.get("t") == "SIM_STATUS_OK" and int(st.get("active", 0)) == 0:
            scene = scenes[i % len(scenes)]
            i += 1
            try:
                rep = request(addr, {"t": "SIM_ACQUIRE", "scene": scene}, timeout=2.0)
            except TimeoutError:
                rep = {"t": "SIM_ERROR", "err": "fc not answering"}
            if rep.get("t") == "SIM_ACQUIRE_OK":
                issued += 1
                last = {"scene": scene, "acq_id": rep.get("acq_id"), "wall": time.time()}
            else:
                print(f"powercut: acquire {scene}: {rep}", file=sys.stderr, flush=True)
        _write_json(hb_path, {"pull": armed["pull"], "wall": time.time(), "since": t0,
                              "issued": issued, "last_acq": last,
                              "fc_active": st.get("active"),
                              "mission_time_ns": st.get("mission_time_ns")})
        time.sleep(1.0)  # heartbeat period, not a wait for an event
    print(f"powercut: ingest stopped after {issued} acquisitions (duration reached)")
    return 0


# ----------------------------------------------------------------------------- check
def _run_store_once(log_path: Path) -> dict[str, Any]:
    """Start oe-stored alone, wait for READY (recovery done), stop it with SIGTERM.

    Runs as the store's account when invoked as root with the jetson accounts map, so the
    files recovery writes keep their owner."""
    from orbitedge.supervisor.accounts import child_env, load_accounts, popen_kwargs

    profile = _profile()
    sup = build_service_config("supervisor", profile)
    bin_dir = os.environ.get("OE_BIN_DIR", sup.get("bin_dir", "build/bin"))
    account = load_accounts(sup.get("accounts")).get("oe-stored") if os.geteuid() == 0 else None
    cfg = _store_cfg()
    env = dict(os.environ, OE_COMPONENT="oe-stored", OE_PROFILE=profile,
               OE_CONFIG_JSON=json.dumps(cfg, separators=(",", ":")))
    out: dict[str, Any] = {"recovered": None, "ready": False, "stopped_rc": None}
    Path(cfg["run_dir"]).mkdir(parents=True, exist_ok=True)
    t0 = time.monotonic()
    with open(log_path, "w", encoding="utf-8") as logf:
        proc = subprocess.Popen([str(Path(bin_dir) / "oe-stored")], env=child_env(account, env),
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                **popen_kwargs(account))
        lines: queue.Queue[str | None] = queue.Queue()

        def pump() -> None:
            assert proc.stdout is not None
            for ln in proc.stdout:
                lines.put(ln)
            lines.put(None)

        reader = threading.Thread(target=pump, daemon=True)
        reader.start()
        deadline = t0 + STORE_START_TIMEOUT_S
        while not out["ready"]:
            try:   # waits on the store's own output (event-driven), bounded by the deadline
                line = lines.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                out["error"] = f"no READY within {STORE_START_TIMEOUT_S:.0f} s"
                break
            if line is None:
                out["error"] = "oe-stored exited during recovery"
                break
            logf.write(line)
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if ev.get("event") == "store_recovered":
                out["recovered"] = ev
                out["recovery_wall_ms"] = round((time.monotonic() - t0) * 1000.0, 1)
            elif ev.get("event") == "store_ready":
                out["ready"] = True
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(timeout=STORE_STOP_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        reader.join(timeout=5.0)
        while True:
            try:
                line = lines.get_nowait()
            except queue.Empty:
                break
            if line is not None:
                logf.write(line)
        out["stopped_rc"] = proc.returncode
    return out


def _fsck(root: Path, pub: Path) -> dict[str, Any]:
    r = subprocess.run([sys.executable, "-m", "orbitedge.tools.fsck", "--root", str(root),
                        "--pubkey", str(pub), "--json"], capture_output=True, text=True)
    try:
        rep = json.loads(r.stdout)
    except ValueError:
        rep = {"ok": False, "errors": [f"fsck did not run (rc {r.returncode}): "
                                       f"{(r.stderr or r.stdout).strip()[-500:]}"]}
    rep["rc"] = r.returncode
    return rep


def evaluate(armed: dict[str, Any], store: dict[str, Any], fsck: dict[str, Any],
             boot_after: int | None) -> tuple[bool, list[str]]:
    """Pass/fail of one pull, with every reason it failed."""
    why = []
    before = armed.get("boot_count_before")
    if not store.get("recovered"):
        why.append("oe-stored did not log store_recovered")
    if not store.get("ready"):
        why.append("oe-stored did not reach READY")
    if store.get("error"):
        why.append(str(store["error"]))
    if store.get("stopped_rc") != 0:
        why.append(f"oe-stored stop rc {store.get('stopped_rc')}")
    # `arm` reads the boot_count of the store that is running when the power goes; this
    # recovery run is the next boot (I5: strictly increasing, by exactly one here).
    if before is None or boot_after is None:
        why.append("boot_count unreadable")
    elif boot_after != before + 1:
        why.append(f"boot_count {before} -> {boot_after} (expected {before + 1})")
    if not fsck.get("ok"):
        why.append(f"fsck: {len(fsck.get('errors', []))} violation(s)")
    return not why, why


def cmd_check(strict: bool) -> int:
    d = result_dir()
    armed = _read_json(d / "armed.json")
    if not armed:
        print("powercut: no pull armed; nothing to check")
        return 0
    n = int(armed["pull"])
    root, pub = _store_paths()
    hb = _read_json(d / "ingest-heartbeat.json")
    store = _run_store_once(d / f"pull-{n:02d}.stored.log")
    fsck = _fsck(root, pub)
    boot_after = read_boot_count(root)
    ok, why = evaluate(armed, store, fsck, boot_after)
    rec = store.get("recovered") or {}
    result = {
        "pull": n, "ok": ok, "why": why, "note": armed.get("note", ""),
        "armed_wall": armed.get("armed_wall"), "checked_wall": time.time(),
        "ingest": hb, "ingest_was_running": bool(hb and hb.get("pull") == n),
        "boot_count_before": armed.get("boot_count_before"), "boot_count_after": boot_after,
        "recovery": {k: rec.get(k) for k in (
            "duration_ms", "committed", "quarantined", "orphans_deleted", "segments_recovered",
            "segments_dropped", "frames_dropped", "journal_truncated", "journal_dropped_bytes",
            "index_rebuilt", "boot_count") if k in rec},
        "recovery_wall_ms": store.get("recovery_wall_ms"),
        "fsck": {"ok": fsck.get("ok"), "errors": fsck.get("errors", [])[:50],
                 "warnings": fsck.get("warnings", [])[:50], "stats": fsck.get("stats", {})},
    }
    _write_json(d / f"pull-{n:02d}.json", result)
    (d / "armed.json").unlink(missing_ok=True)
    (d / "ingest-heartbeat.json").unlink(missing_ok=True)
    print(json.dumps({"event": "powercut_checked", "code": "OE-PWR-CHECK", "pull": n,
                      "ok": ok, "why": why}, sort_keys=True), flush=True)
    return 1 if (strict and not ok) else 0


# ---------------------------------------------------------------------------- report
def report_markdown(pulls: list[dict[str, Any]]) -> str:
    lines = ["| Pull | Result | Ingest running | boot_count | Recovery (ms) | Quarantined | "
             "Segments recovered | fsck | Note |",
             "|---:|---|---|---|---:|---:|---:|---|---|"]
    for r in pulls:
        rec = r.get("recovery", {})
        lines.append(
            f"| {r.get('pull')} | {'PASS' if r.get('ok') else 'FAIL: ' + '; '.join(r['why'])} "
            f"| {'yes' if r.get('ingest_was_running') else 'no'} "
            f"| {r.get('boot_count_before')} → {r.get('boot_count_after')} "
            f"| {rec.get('duration_ms', '—')} | {rec.get('quarantined', '—')} "
            f"| {rec.get('segments_recovered', '—')} "
            f"| {'clean' if r.get('fsck', {}).get('ok') else 'VIOLATIONS'} | {r.get('note', '')} |")
    passed = sum(1 for r in pulls if r.get("ok"))
    during = sum(1 for r in pulls if r.get("ok") and r.get("ingest_was_running"))
    lines += ["", f"{passed}/{len(pulls)} pulls passed; {during} of them with ingest running "
                  "(the gate needs 20)."]
    return "\n".join(lines) + "\n"


def cmd_report(out: str | None) -> int:
    md = report_markdown(_pulls(result_dir()))
    if out:
        Path(out).write_text(md, encoding="utf-8")
    print(md, end="")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="oe-powercut", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("arm")
    a.add_argument("--note", default="")
    i = sub.add_parser("ingest")
    i.add_argument("--scenes", default=",".join(DEFAULT_SCENES))
    i.add_argument("--duration-s", type=float, default=0.0, help="0 = until the power goes")
    c = sub.add_parser("check")
    c.add_argument("--strict", action="store_true", help="exit 1 when the pull failed")
    r = sub.add_parser("report")
    r.add_argument("--out")
    args = ap.parse_args(argv)
    if args.cmd == "arm":
        return cmd_arm(args.note)
    if args.cmd == "ingest":
        return cmd_ingest([s for s in args.scenes.split(",") if s], args.duration_s)
    if args.cmd == "check":
        return cmd_check(args.strict)
    return cmd_report(args.out)


if __name__ == "__main__":
    raise SystemExit(main())
