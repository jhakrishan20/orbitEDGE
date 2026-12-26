"""Console state: everything the dashboard shows, gathered on the ground (M7).

Sources, and how each is labelled in the UI:

    link     HK_FRAMEs that came down the space link (via the gateway), gateway events
             and the catalogue: what a real ground segment has.
    debug    the FC's direct HK feed (fc_sim.hk_debug_addr) and the sim control ports
             (FC SIM_STATUS, link SIM_LINK_STATUS, supervisor SUP_STATUS): "debug, not
             over link".

Ground geometry (track, footprints, ship positions) comes from the orbit model and the
products' own times (geometry.py).
"""
from __future__ import annotations

import json
import socket
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

import cbor2

from orbitedge.sim.fc.orbit import OrbitModel

from . import geometry as geo


def _sensor(ptype: str) -> str:
    return "SAR" if ptype.startswith("sar.") or ptype.startswith(("det.", "alert.")) else (
        "MSI" if ptype.startswith(("msi.", "mask.")) else "OTHER")


def _iso_ns(s: str | None) -> int | None:
    if not s:
        return None
    from datetime import datetime
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return int(dt.timestamp() * 1e9)


def udp_request(addr: tuple[str, int], msg: dict[str, Any], timeout: float = 1.0
                ) -> dict[str, Any] | None:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    try:
        s.sendto(cbor2.dumps(msg), addr)
        data, _ = s.recvfrom(65535)
        r = cbor2.loads(data)
        return r if isinstance(r, dict) else None
    except (OSError, ValueError):
        return None
    finally:
        s.close()


class ConsoleState:
    def __init__(self, catalogue: Path, model: OrbitModel, epoch_ns: int,
                 cfg: dict[str, Any]) -> None:
        self.catalogue = catalogue
        self.model = model
        self.epoch_ns = epoch_ns
        self.cfg = cfg
        self.lock = threading.Lock()
        self.events: deque[dict[str, Any]] = deque(maxlen=int(cfg["events_kept"]))
        self.event_seq = 0
        self.link_hk: dict[str, Any] | None = None
        self.link_hk_rx = 0.0
        self.link_hk_frames = 0
        self.debug_hk: dict[str, tuple[float, dict[str, Any]]] = {}
        self.sim: dict[str, Any] = {}          # fc / link / supervisor status (debug)
        self.sim_rx: dict[str, float] = {}
        self.items: dict[str, dict[str, Any]] = {}       # id -> item summary
        self.acqs: dict[int, dict[str, Any]] = {}
        self.ships: dict[int, list[dict[str, Any]]] = {}
        self.alerts: list[dict[str, Any]] = []
        self._index_pos = 0
        self._prev_link: dict[str, Any] = {}
        self._prev_children: dict[str, int] = {}
        # Demo narration (M9): set by oe-demo, shown as the story strip. `next_seq` counts
        # the presenter's Next clicks (manual pacing); the demo waits for it to move.
        self.story: dict[str, Any] = {"active": False, "next_seq": 0}

    # ------------------------------------------------------------------ story (demo)
    STORY_KEYS = {"active", "step", "total", "title", "say", "look", "manual", "status"}

    def set_story(self, d: dict[str, Any]) -> dict[str, Any]:
        unknown = set(d) - self.STORY_KEYS
        if unknown:
            raise ValueError(f"unknown story keys {sorted(unknown)}")
        with self.lock:
            changed = d.get("step") != self.story.get("step") or d.get("title") != self.story.get(
                "title")
            self.story = {**self.story, **d, "ts_wall_ns": time.time_ns()}
            story = dict(self.story)
        if changed and d.get("title"):
            self.add_event("story", f"step {d.get('step')}: {d['title']}", "demo")
        return story

    def story_next(self) -> dict[str, Any]:
        with self.lock:
            self.story["next_seq"] = int(self.story.get("next_seq", 0)) + 1
            return dict(self.story)

    def get_story(self) -> dict[str, Any]:
        with self.lock:
            return dict(self.story)

    # ------------------------------------------------------------------ events
    def add_event(self, kind: str, text: str, source: str, **fields: Any) -> None:
        with self.lock:
            self.event_seq += 1
            self.events.append({"seq": self.event_seq, "ts_wall_ns": time.time_ns(),
                                "kind": kind, "text": text, "source": source, **fields})

    def events_since(self, seq: int) -> list[dict[str, Any]]:
        with self.lock:
            return [e for e in self.events if e["seq"] > seq]

    # ------------------------------------------------------------------ inputs
    def on_link_datagram(self, data: bytes) -> None:
        try:
            msg = cbor2.loads(data)
        except Exception:  # noqa: BLE001 — malformed: ignored
            return
        if not isinstance(msg, dict):
            return
        t = msg.get("t")
        if t == "HK_FRAME":
            with self.lock:
                first = self.link_hk is None or time.monotonic() - self.link_hk_rx > 30
                self.link_hk, self.link_hk_rx = msg, time.monotonic()
                self.link_hk_frames += 1
            if first:
                self.add_event("hk", f"HK over link (frame {msg.get('seq')})", "link")
        elif t == "GW_EVENT":
            self._gw_event(msg)

    def _gw_event(self, m: dict[str, Any]) -> None:
        ev, pid = m.get("event"), m.get("product_id")
        pid_s = f"{pid:016x}" if isinstance(pid, int) else "?"
        if ev == "verified":
            self.add_event("verified", f"verified {m.get('type')} {pid_s} "
                           f"({int(m.get('size') or 0) / 1e6:.1f} MB)", "link",
                           product_id=pid, type=m.get("type"))
            self.scan_catalogue()
        elif ev == "manifest":
            self.add_event("manifest", f"manifest {pid_s}", "link", product_id=pid)
        elif ev == "nak":
            self.add_event("nak", f"NAK {pid_s}: {m.get('chunks')} chunk(s) missing", "link",
                           product_id=pid)
        elif ev == "ack" and not m.get("repeat"):
            self.add_event("ack", f"ACK sent {pid_s}", "link", product_id=pid)
        elif ev == "verify_failed":
            self.add_event("error", f"verify failed {pid_s}: {m.get('kind')}", "link",
                           product_id=pid)

    def on_debug_datagram(self, data: bytes) -> None:
        try:
            msg = cbor2.loads(data)
        except Exception:  # noqa: BLE001
            return
        if isinstance(msg, dict) and msg.get("t") == "HK" and isinstance(msg.get("hk"), dict):
            hk = msg["hk"]
            with self.lock:
                self.debug_hk[str(hk.get("component"))] = (time.monotonic(), hk)

    def on_sim_status(self, key: str, status: dict[str, Any] | None) -> None:
        if status is None:
            return
        with self.lock:
            self.sim[key] = status
            self.sim_rx[key] = time.monotonic()
        if key == "link":
            prev = self._prev_link
            if prev and prev.get("cut") != status.get("cut"):
                self.add_event("fault" if status.get("cut") else "info",
                               "link CUT" if status.get("cut") else "link restored", "debug")
            if prev and prev.get("up") != status.get("up") and not status.get("cut"):
                self.add_event("pass", "link up (AOS)" if status.get("up") else "link down (LOS)",
                               "debug", pass_id=status.get("pass_id"))
            self._prev_link = dict(status)
        elif key == "fc":
            self._commanded(status.get("acquisitions") or [])
        elif key == "supervisor":
            for name, ch in (status.get("children") or {}).items():
                r = int(ch.get("restarts") or 0)
                if r > self._prev_children.get(name, 0):
                    self.add_event("restart", f"{name} restarted (#{r})", "debug", name=name)
                self._prev_children[name] = r
            mode = status.get("mode")
            if mode and mode != self.sim.get("_mode"):
                self.add_event("mode", f"mode {mode}: {status.get('reason')}", "debug")
                self.sim["_mode"] = mode

    def _footprint(self, sensor: str, start: int, end: int) -> list[list[float]]:
        """Display footprint: MSI is nadir-centred; SAR is side-looking, so its strip starts
        at the near-range ground distance on the look side (same geometry as the ship
        geolocation, so detections fall inside it)."""
        swath = float(self.cfg["swath_km"].get(sensor, 30.0)) * 1000
        offset = 0.0
        if sensor == "SAR":
            alt = float(self.model.state((start - self.epoch_ns) / 1e9)["alt_m"])
            near = geo.ground_range(alt, float(self.cfg.get("sar_near_range_m", 0.0)))
            offset = (near + swath / 2) * (1.0 if self.cfg["sar_look"] == "right" else -1.0)
        return geo.footprint(self.model, self.epoch_ns, start, end, swath, offset_m=offset)

    def _commanded(self, acqs: list[dict[str, Any]]) -> None:
        """Acquisitions the FC commanded (debug feed): drawn as 'data still onboard' until
        their products reach the ground catalogue, which then supplies the geometry."""
        for c in acqs:
            try:
                acq, start, end = int(c["acq_id"]), int(c["start_ns"]), int(c["end_ns"])
            except (KeyError, TypeError, ValueError):
                continue
            with self.lock:
                a = self.acqs.get(acq)
                if a is None:
                    sensor = str(c.get("mode") or "OTHER")
                    self.acqs[acq] = {"acq_id": acq, "acq_hex": f"{acq:016x}", "sensor": sensor,
                                      "start_ns": start, "end_ns": end, "items": [],
                                      "footprint": self._footprint(sensor, start, end),
                                      "rejected": False, "commanded": True}
                else:
                    a["commanded"] = True

    # ------------------------------------------------------------------ catalogue
    def scan_catalogue(self) -> None:
        idx = self.catalogue / "index.jsonl"
        if not idx.exists():
            return
        with open(idx, encoding="utf-8") as f:
            f.seek(self._index_pos)
            lines = f.readlines()
            self._index_pos = f.tell()
        for line in lines:
            try:
                e = json.loads(line)
                self._add_item(e)
            except (ValueError, KeyError, OSError):
                continue

    def _add_item(self, e: dict[str, Any]) -> None:
        d = self.catalogue / e["path"]
        item = json.loads((d / "item.json").read_text())
        props = item["properties"]
        acq = int(props["acq_id"])
        ptype = str(props["product_type"])
        start, end = _iso_ns(props.get("start_datetime")), _iso_ns(props.get("end_datetime"))
        summary = {"id": item["id"], "product_id": props["product_id"], "acq_id": acq,
                   "acq_hex": f"{acq:016x}", "type": ptype, "level": props["level"],
                   "retention_class": props["retention_class"],
                   "size": item["assets"]["data"].get("size"), "path": e["path"],
                   "preview": f"/files/{e['path']}/preview.png" if "preview" in item["assets"]
                   else None, "data": f"/files/{e['path']}/{item['assets']['data']['href']}",
                   "pass_ids": props.get("pass_ids", []), "received": props.get("received"),
                   "extra": props.get("extra") or {}, "start_ns": start, "end_ns": end}
        with self.lock:
            self.items[item["id"]] = summary
            a = self.acqs.setdefault(acq, {"acq_id": acq, "acq_hex": f"{acq:016x}",
                                           "sensor": "OTHER", "start_ns": None, "end_ns": None,
                                           "items": [], "footprint": None, "rejected": False})
            if item["id"] not in a["items"]:
                a["items"].append(item["id"])
            sensor = _sensor(ptype)
            if a["sensor"] == "OTHER" and sensor != "OTHER" and not ptype.startswith("anc."):
                a["sensor"] = sensor
            if not ptype.startswith(("anc.", "log.", "sim.")) and start and end:
                a["start_ns"] = start if a["start_ns"] is None else min(a["start_ns"], start)
                a["end_ns"] = end if a["end_ns"] is None else max(a["end_ns"], end)
                a["footprint"] = self._footprint(a["sensor"], a["start_ns"], a["end_ns"])
            if ptype == "mask.cloud":
                a["cloud_fraction"] = summary["extra"].get("cloud_fraction")
                a["rejected"] = bool(summary["extra"].get("rejected"))
        if ptype == "det.ships" and start and end:
            dets = cbor2.loads((d / item["assets"]["data"]["href"]).read_bytes())
            ships = geo.geolocate_ships(self.model, self.epoch_ns, start, end,
                                        dets.get("detections", []), str(self.cfg["sar_look"]))
            with self.lock:
                self.ships[acq] = ships
        if ptype.startswith("alert."):
            with self.lock:
                self.alerts.append({**summary, "n_detections":
                                    summary["extra"].get("n_detections")})
            self.add_event("alert", f"ALERT {ptype}: {summary['extra'].get('n_detections')} "
                           f"detection(s) on the ground", "link", product_id=props["product_id"])

    # ------------------------------------------------------------------ views
    def mission_now(self) -> tuple[int | None, str]:
        with self.lock:
            fc = self.sim.get("fc")
            rx = self.sim_rx.get("fc")
            hk = self.link_hk
        if fc and rx and time.monotonic() - rx < 5:
            return int(fc["mission_time_ns"] + (time.monotonic() - rx) * 1e9
                       * float(fc.get("rate", 1.0))), "debug"
        if hk:
            return int(hk["mission_time_ns"]), "link"
        return None, "none"

    def snapshot(self) -> dict[str, Any]:
        now, src = self.mission_now()
        mono = time.monotonic()
        with self.lock:
            link_hk = None
            if self.link_hk is not None:
                link_hk = {"age_s": round(mono - self.link_hk_rx, 1),
                           "stale": mono - self.link_hk_rx > float(self.cfg["link_hk_stale_s"]),
                           "seq": self.link_hk.get("seq"), "frames": self.link_hk_frames,
                           "mission_time_ns": self.link_hk.get("mission_time_ns"),
                           "mode": self.link_hk.get("mode"),
                           "components": self.link_hk.get("components", {})}
            debug = {n: {"age_s": round(mono - rx, 1), "mode": f.get("mode"),
                         "heartbeat": f.get("heartbeat"), "fields": f.get("fields", {})}
                     for n, (rx, f) in self.debug_hk.items()}
            sim = {k: v for k, v in self.sim.items() if not k.startswith("_")}
            sim_age = {k: round(mono - v, 1) for k, v in self.sim_rx.items()}
            acqs = [{**a, "on_ground": bool(a["items"])} for a in self.acqs.values()]
            ships = {f"{k:016x}": v for k, v in self.ships.items()}
            alerts = list(self.alerts)
            n_items = len(self.items)
        sat = geo.subsat(self.model, self.epoch_ns, now) if now is not None else None
        return {"ts_wall_ns": time.time_ns(), "mission_time_ns": now, "mission_source": src,
                "epoch_ns": self.epoch_ns, "sat": sat, "hk_link": link_hk, "hk_debug": debug,
                "sim": sim, "sim_age_s": sim_age, "acquisitions": acqs, "ships": ships,
                "alerts": alerts, "catalogue_count": n_items,
                "ground_station": self.cfg["ground_station"], "last_event": self.event_seq,
                "story": self.get_story()}

    def catalogue_view(self) -> list[dict[str, Any]]:
        with self.lock:
            return sorted(self.items.values(), key=lambda i: str(i.get("received") or ""),
                          reverse=True)

    def track(self) -> dict[str, Any]:
        now, _src = self.mission_now()
        if now is None:
            return {"past": [], "future": []}
        w = int(float(self.cfg["track_window_s"]) * 1e9)
        return {"past": geo.track(self.model, self.epoch_ns, now - w, now),
                "future": geo.track(self.model, self.epoch_ns, now, now + w),
                "mission_time_ns": now}
