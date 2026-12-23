"""Ground-side geometry for the console (M7): ground track, acquisition footprints and
ship geolocation, all from the orbit model the ground already knows (BRIEF §6.11 orbit
parameters) and the products' own times. Spherical Earth, like the onboard model; good
enough for a demo map, not for precision geolocation.
"""
from __future__ import annotations

import math
from typing import Any

from orbitedge.sim.fc.orbit import RE, OrbitModel


def _wrap_lon(lon: float) -> float:
    return (lon + 180.0) % 360.0 - 180.0


def subsat(model: OrbitModel, epoch_ns: int, t_ns: int) -> tuple[float, float]:
    st = model.state((t_ns - epoch_ns) / 1e9)
    return float(st["lat_deg"]), float(st["lon_deg"])


def bearing(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Initial great-circle bearing a -> b, degrees clockwise from north."""
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    y = math.sin(lo2 - lo1) * math.cos(la2)
    x = math.cos(la1) * math.sin(la2) - math.sin(la1) * math.cos(la2) * math.cos(lo2 - lo1)
    return math.degrees(math.atan2(y, x)) % 360.0


def destination(p: tuple[float, float], brg_deg: float, dist_m: float) -> tuple[float, float]:
    la1, lo1 = math.radians(p[0]), math.radians(p[1])
    b, d = math.radians(brg_deg), dist_m / RE
    la2 = math.asin(math.sin(la1) * math.cos(d) + math.cos(la1) * math.sin(d) * math.cos(b))
    lo2 = lo1 + math.atan2(math.sin(b) * math.sin(d) * math.cos(la1),
                           math.cos(d) - math.sin(la1) * math.sin(la2))
    return math.degrees(la2), _wrap_lon(math.degrees(lo2))


def heading(model: OrbitModel, epoch_ns: int, t_ns: int) -> float:
    return bearing(subsat(model, epoch_ns, t_ns), subsat(model, epoch_ns, t_ns + 1_000_000_000))


def track(model: OrbitModel, epoch_ns: int, t0_ns: int, t1_ns: int,
          step_s: float = 30.0) -> list[list[float]]:
    n = max(2, int((t1_ns - t0_ns) / 1e9 / step_s) + 1)
    out = []
    for i in range(n):
        t = t0_ns + (t1_ns - t0_ns) * i // (n - 1)
        la, lo = subsat(model, epoch_ns, t)
        out.append([round(la, 4), round(lo, 4)])
    return out


def footprint(model: OrbitModel, epoch_ns: int, start_ns: int, end_ns: int,
              swath_m: float, samples: int = 8) -> list[list[float]]:
    """Swath polygon [[lat, lon], ...] (closed) of a nadir-centred strip start..end."""
    left, right = [], []
    for i in range(samples):
        t = start_ns + (end_ns - start_ns) * i // max(1, samples - 1)
        c, h = subsat(model, epoch_ns, t), heading(model, epoch_ns, t)
        left.append(destination(c, h - 90.0, swath_m / 2))
        right.append(destination(c, h + 90.0, swath_m / 2))
    ring = left + right[::-1]
    ring.append(ring[0])
    return [[round(a, 4), round(b, 4)] for a, b in ring]


def geolocate_ships(model: OrbitModel, epoch_ns: int, start_ns: int, end_ns: int,
                    detections: list[dict[str, Any]], look: str = "right"
                    ) -> list[dict[str, Any]]:
    """lat/lon for det.ships records from along_track_m (from scene centre) and
    slant_range_m, on the `look` side of the track."""
    h = model.state((start_ns - epoch_ns) / 1e9)["alt_m"]
    t_mid = (start_ns + end_ns) // 2
    c, hd = subsat(model, epoch_ns, t_mid), heading(model, epoch_ns, t_mid)
    side = 90.0 if look == "right" else -90.0
    rs = RE + float(h)
    out = []
    for d in detections:
        r = float(d.get("slant_range_m") or 0.0)
        along = float(d.get("along_track_m") or 0.0) * RE / rs   # orbit arc -> ground arc
        cos_t = (RE * RE + rs * rs - r * r) / (2 * RE * rs)
        ground = RE * math.acos(max(-1.0, min(1.0, cos_t)))
        p = destination(destination(c, hd, along), hd + side, ground)
        out.append({"id": d.get("id"), "lat": round(p[0], 5), "lon": round(p[1], 5),
                    "snr_db": d.get("snr_db")})
    return out
