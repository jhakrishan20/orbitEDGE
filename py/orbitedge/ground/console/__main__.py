"""oe-console — mission ops dashboard and fault buttons (BRIEF §5.1, M7).

FastAPI + server-sent events + vanilla JS (static/). No external map tiles: the map is a
canvas with a graticule, the ground track, footprints and detections.

    GET  /                  the dashboard
    GET  /events            SSE: `state` every sse_period_s, `log` for new events
    GET  /api/state         one state snapshot (state.py; sources labelled link / debug)
    GET  /api/catalogue     ground catalogue items (newest first)
    GET  /api/track         ground track +- track_window_s around now
    GET  /files/<path>      catalogue files (previews, data)
    POST /api/fault/<name>  kill_store | cut_link | restore_link | corrupt_block |
                            fill_amber | fill_red | fill_black | fill_clear | safe_on | safe_off
    GET  /api/story         demo narration: {active, step, total, title, say, look, manual,
                            status, next_seq}
    POST /api/story         set it (oe-demo, M9)    POST /api/story/next  presenter's Next

Fault buttons drive the sim control ports (supervisor, link, FPGA): they are sim tools
and labelled so. The console sends HK like every other process.
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import threading
import time
from pathlib import Path
from typing import Annotated, Any

import uvicorn
from fastapi import Body, FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from orbitedge.common.config import build_service_config, get_service_config
from orbitedge.common.hk import HkEmitter, parse_endpoint
from orbitedge.common.log import Logger
from orbitedge.sim.fc.orbit import OrbitModel

from .state import ConsoleState, udp_request

STATIC = Path(__file__).parent / "static"
# The page and its script must come from the same version after an upgrade: browsers
# revalidate the UI files instead of pairing a cached index.html with a new app.js. (Not an
# HTTP middleware: that would wrap, and break, the SSE stream.)
NO_CACHE = {"Cache-Control": "no-cache"}


class _UiFiles(StaticFiles):
    def file_response(self, *args: Any, **kwargs: Any) -> Any:
        resp = super().file_response(*args, **kwargs)
        resp.headers.update(NO_CACHE)
        return resp


class Console:
    def __init__(self) -> None:
        self.component = os.environ.get("OE_COMPONENT", "oe-console")
        self.log = Logger(self.component)
        self.cfg = get_service_config(self.component)
        c = self.cfg["console"]
        orbit_cfg = self.cfg.get("fc_sim", {}).get("orbit") or build_service_config(
            "oe-sim-fc", os.environ.get("OE_PROFILE", "dev"))["fc_sim"]["orbit"]
        self.state = ConsoleState(Path(c["catalogue_dir"]), OrbitModel.from_config(orbit_cfg),
                                  int(self.cfg["mission_epoch_ns"]), c)
        gn = self.cfg["ground_net"]
        self.http = parse_endpoint(gn["console_http"])
        self.addrs = {"fc": parse_endpoint(self.cfg["fc"]["ctrl_addr"]),
                      "link": parse_endpoint(self.cfg["link"]["ctrl_addr"]),
                      "supervisor": parse_endpoint(gn["supervisor_ctrl"]),
                      "fpga": parse_endpoint(c["fpga_ctrl"])}
        self.link_sock = self._bind(gn["console_rx"])
        dbg = (self.cfg.get("fc_sim") or {}).get("hk_debug_addr") or build_service_config(
            "oe-sim-fc", os.environ.get("OE_PROFILE", "dev"))["fc_sim"].get("hk_debug_addr")
        self.debug_sock = self._bind(dbg) if dbg else None
        self.poll_s = float(c["poll_s"])
        self.sse_period_s = float(c["sse_period_s"])
        self.stop = threading.Event()
        self.hk = HkEmitter(self.component, os.environ.get("OE_HK_ADDR", "127.0.0.1:52001"))
        self.faults = 0
        self.app = self._make_app()

    @staticmethod
    def _bind(ep: str) -> socket.socket:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind(parse_endpoint(ep))
        s.settimeout(0.5)
        return s

    # ------------------------------------------------------------------ threads
    def _rx_loop(self, sock: socket.socket, debug: bool) -> None:
        while not self.stop.is_set():
            try:
                data = sock.recv(65535)
            except (TimeoutError, OSError):
                continue
            (self.state.on_debug_datagram if debug else self.state.on_link_datagram)(data)

    def _poll_loop(self) -> None:
        hb = 0
        while not self.stop.is_set():
            t0 = time.monotonic()
            self.state.on_sim_status("fc", udp_request(self.addrs["fc"], {"t": "SIM_STATUS"}, 0.5))
            self.state.on_sim_status("link", udp_request(self.addrs["link"],
                                                         {"t": "SIM_LINK_STATUS"}, 0.5))
            self.state.on_sim_status("supervisor", udp_request(self.addrs["supervisor"],
                                                               {"t": "SUP_STATUS"}, 0.5))
            self.state.scan_catalogue()
            mt, _src = self.state.mission_now()
            self.hk.send("IDLE", hb, ts_mission_ns=None,
                         fields={"catalogue": self.state.catalogue_view().__len__(),
                                 "link_hk_frames": self.state.link_hk_frames,
                                 "faults": self.faults, "mission_time_ns": mt})
            hb += 1
            self.stop.wait(max(0.05, self.poll_s - (time.monotonic() - t0)))

    # ------------------------------------------------------------------ faults
    def fault(self, name: str) -> dict[str, Any]:
        sup, link = self.addrs["supervisor"], self.addrs["link"]
        reqs: dict[str, tuple[tuple[str, int], dict[str, Any]]] = {
            "kill_store": (sup, {"t": "SUP_KILL", "name": "oe-stored", "signal": 9}),
            "cut_link": (link, {"t": "SIM_LINK_CUT", "cut": True}),
            "restore_link": (link, {"t": "SIM_LINK_CUT", "cut": False}),
            "corrupt_block": (self.addrs["fpga"], {"cmd": "corrupt_next", "stream": "sar0",
                                                   "count": 1}),
            "fill_amber": (sup, {"t": "SUP_FILL", "level": "amber"}),
            "fill_red": (sup, {"t": "SUP_FILL", "level": "red"}),
            "fill_black": (sup, {"t": "SUP_FILL", "level": "black"}),
            "fill_clear": (sup, {"t": "SUP_FILL", "level": "clear"}),
            "safe_on": (sup, {"t": "SUP_SAFE", "on": True, "reason": "operator (console)"}),
            "safe_off": (sup, {"t": "SUP_SAFE", "on": False}),
        }
        if name not in reqs:
            raise HTTPException(404, f"unknown fault {name!r}")
        addr, msg = reqs[name]
        r = udp_request(addr, msg, 2.0)
        ok = r is not None and r.get("t") not in ("SUP_ERROR", "SIM_ERROR") and r.get("ok", True)
        self.faults += 1
        self.log.warn("console_fault", code="OE-CON-FAULT", fault=name, ok=ok,
                      reply=(r or {}).get("err"))
        self.state.add_event("fault", f"fault button: {name}" + ("" if ok else
                             f" (failed: {(r or {}).get('err', 'no reply')})"), "console")
        return {"ok": ok, "reply": {k: v for k, v in (r or {}).items()
                                    if isinstance(v, (str, int, float, bool))}}

    # ------------------------------------------------------------------ http
    def _make_app(self) -> FastAPI:
        app = FastAPI(title="OrbitEdge console", docs_url=None, redoc_url=None)
        st = self.state
        cat = Path(self.cfg["console"]["catalogue_dir"])
        cat.mkdir(parents=True, exist_ok=True)
        app.mount("/static", _UiFiles(directory=STATIC), name="static")
        app.mount("/files", StaticFiles(directory=cat, check_dir=False), name="files")

        @app.get("/")
        def index() -> FileResponse:
            return FileResponse(STATIC / "index.html", headers=NO_CACHE)

        @app.get("/api/state")
        def api_state() -> dict[str, Any]:
            return st.snapshot()

        @app.get("/api/catalogue")
        def api_catalogue() -> list[dict[str, Any]]:
            return st.catalogue_view()

        @app.get("/api/track")
        def api_track() -> dict[str, Any]:
            return st.track()

        @app.get("/api/events")
        def api_events(since: int = 0) -> list[dict[str, Any]]:
            return st.events_since(since)

        @app.get("/api/story")
        def api_story() -> dict[str, Any]:
            return st.get_story()

        @app.post("/api/story")
        def api_story_set(payload: Annotated[dict[str, Any], Body()]) -> dict[str, Any]:
            try:
                return st.set_story(payload)
            except ValueError as e:
                raise HTTPException(400, str(e)) from e

        @app.post("/api/story/next")
        def api_story_next() -> dict[str, Any]:
            return st.story_next()

        @app.post("/api/fault/{name}")
        def api_fault(name: str) -> dict[str, Any]:
            return self.fault(name)

        @app.get("/events")
        async def events() -> StreamingResponse:
            async def gen() -> Any:
                last = 0
                while not self.stop.is_set():
                    for e in st.events_since(last):
                        last = e["seq"]
                        yield f"event: log\ndata: {json.dumps(e)}\n\n"
                    yield f"event: state\ndata: {json.dumps(st.snapshot())}\n\n"
                    await asyncio.sleep(self.sse_period_s)
            return StreamingResponse(gen(), media_type="text/event-stream",
                                     headers={"Cache-Control": "no-cache"})
        return app

    def run(self) -> int:
        threads = [threading.Thread(target=self._rx_loop, args=(self.link_sock, False),
                                    daemon=True),
                   threading.Thread(target=self._poll_loop, daemon=True)]
        if self.debug_sock is not None:
            threads.append(threading.Thread(target=self._rx_loop, args=(self.debug_sock, True),
                                            daemon=True))
        for t in threads:
            t.start()
        self.log.info("console_ready", url=f"http://{self.http[0]}:{self.http[1]}/",
                      catalogue=str(self.state.catalogue))
        try:
            uvicorn.run(self.app, host=self.http[0], port=self.http[1], log_level="warning",
                        access_log=False)
        finally:
            self.stop.set()
            self.hk.close()
            self.log.info("service_stop", reason="signal")
        return 0


def main() -> int:
    return Console().run()


if __name__ == "__main__":
    raise SystemExit(main())
