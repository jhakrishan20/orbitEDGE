"""M8 units: two-box overlays, benchmark parsing, live-plugin ring budget, power-cut report."""
from __future__ import annotations

from typing import Any

import pytest

from orbitedge.common.config import build_service_config, deep_merge
from orbitedge.tools import bench, powercut, twobox

J, L = "192.168.1.50", "192.168.1.20"


def _merged(name: str, overlay: dict[str, Any]) -> dict[str, Any]:
    cfg = deep_merge(build_service_config(name, "dev"), overlay.get("common") or {})
    return deep_merge(cfg, (overlay.get("services") or {}).get(name) or {})


def test_twobox_each_side_binds_locally_and_sends_to_the_other() -> None:
    onboard, ground = twobox.overlays(J, L, "/k")
    link = _merged("oe-sim-link", onboard)["link"]
    gw = _merged("oe-ground-gw", ground)["link"]
    # downlink datagrams: the link (Jetson) sends to gw_addr, the gateway (laptop) binds it
    assert link["gw_addr"].startswith(L + ":") and gw["gw_addr"].startswith("0.0.0.0:")
    assert link["gw_addr"].split(":")[1] == gw["gw_addr"].split(":")[1]
    # uplink TCs: the gateway sends to ground_rx, the link binds it
    assert gw["ground_rx"].startswith(J + ":") and link["ground_rx"].startswith("0.0.0.0:")
    con = _merged("oe-console", ground)
    assert con["fc"]["ctrl_addr"].startswith(J + ":")
    assert con["console"]["fpga_ctrl"].startswith(J + ":")
    assert con["ground_net"]["supervisor_ctrl"].startswith(J + ":")
    assert con["fc_sim"]["hk_debug_addr"].startswith("0.0.0.0:")
    assert _merged("oe-sim-fc", onboard)["fc_sim"]["hk_debug_addr"].startswith(L + ":")
    assert _merged("oe-sim-fpga", onboard)["sim_fpga"]["ctrl_addr"].startswith("0.0.0.0:")
    # the laptop uses the Jetson's provisioned keys
    assert _merged("oe-ground-gw", ground)["ground"]["onboard_pubkey"] == "/k/onboard_ed25519.pub"
    assert _merged("oe-ground-gw", ground)["cmd_auth"]["hmac_key"] == "/k/cmd_hmac.key"
    # the Jetson's supervisor leaves the ground services to the laptop
    assert onboard["services"]["supervisor"]["exclude"] == ["oe-ground-gw", "oe-console"]


def test_twobox_rejects_bad_ip() -> None:
    with pytest.raises(ValueError):
        twobox.overlays("192.168.1.500", L, "/k")


def test_tegrastats_parse() -> None:
    line = ("12-26-2026 10:00:00 RAM 5120/15656MB (lfb 2x4MB) SWAP 0/7828MB CPU "
            "[10%@1984,20%@1984,30%@1984,40%@1984,off,off,off,off] EMC_FREQ 0% GR3D_FREQ 0% "
            "CPU@48.5C soc2@46.2C soc0@47.1C GPU@46.9C tj@48.5C soc1@46.5C VDD_IN 5000mW")
    s = bench.parse_tegrastats(line)
    assert s["ram_used_mb"] == 5120 and s["ram_total_mb"] == 15656
    assert s["temps"]["cpu"] == 48.5 and s["temps"]["tj"] == 48.5 and s["temps"]["gpu"] == 46.9
    assert s["cpu_pct"] == 25.0


def test_monitor_summary_peaks_per_phase() -> None:
    m = bench.SysMonitor()
    m.samples = [{"phase": "a", "ram_used_mb": 10, "temps": {"cpu": 40.0}, "cpu_pct": 5.0},
                 {"phase": "a", "ram_used_mb": 30, "temps": {"cpu": 39.0}, "cpu_pct": 9.0},
                 {"phase": "b", "ram_used_mb": 20, "temps": {}}]
    s = m.summary()
    assert s["a"]["ram_used_mb_peak"] == 30 and s["a"]["temps_peak"]["cpu"] == 40.0
    assert s["a"]["cpu_pct_peak"] == 9.0 and s["b"]["samples"] == 1


def test_live_plugin_ring_budget() -> None:
    from orbitedge.pipeline.__main__ import PipelineService

    svc = PipelineService.__new__(PipelineService)
    svc.rings = build_service_config("oe-pipeline", "jetson")["rings"]
    mb = svc.ring_map_mb(["frame:sar0", "frame:msi0"])
    r = svc.rings
    assert r["sar0"]["slot_count"] == 256 and r["msi0"]["slot_count"] == 256  # AGX Orin 64 GB
    want = sum(r[k]["slot_count"] * r[k]["slot_size"] for k in ("sar0", "msi0")) / (1 << 20)
    assert want < mb <= want + 5
    assert svc.ring_map_mb(["product:msi.l0.lines"]) == 0


def test_powercut_report_counts_only_pulls_during_ingest() -> None:
    pulls = [{"pull": 1, "ok": True, "why": [], "ingest_was_running": True,
              "boot_count_before": 3, "boot_count_after": 4,
              "recovery": {"duration_ms": 120, "quarantined": 1, "segments_recovered": 2},
              "fsck": {"ok": True}},
             {"pull": 2, "ok": True, "why": [], "ingest_was_running": False,
              "boot_count_before": 4, "boot_count_after": 5, "recovery": {}, "fsck": {"ok": True}},
             {"pull": 3, "ok": False, "why": ["fsck: 1 violation(s)"], "ingest_was_running": True,
              "boot_count_before": 5, "boot_count_after": 6, "recovery": {},
              "fsck": {"ok": False}}]
    md = powercut.report_markdown(pulls)
    assert "2/3 pulls passed; 1 of them with ingest running" in md
    assert "| 3 | FAIL: fsck: 1 violation(s) |" in md
