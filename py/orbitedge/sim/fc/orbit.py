"""Orbit and attitude model for the sim FC (BRIEF §6.11).

Circular sun-synchronous orbit, two-body propagation on a spherical Earth, with the
sun-synchronous RAAN drift (a closed-form linear term) and Earth rotation. Good enough
for footprints; not a precision propagator. Attitude is nadir-pointing.

Frames: ECI (inertial, equator + equinox at the epoch) and ECEF (rotating with the Earth,
angle = gmst0 + OMEGA_E * t). Quaternions are scalar-first [w, x, y, z] and rotate
body-frame vectors into ECEF: v_ecef = q * v_body * q^-1.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

MU = 3.986004418e14            # m^3/s^2, Earth GM
RE = 6_378_137.0               # m, equatorial radius (spherical Earth model)
OMEGA_E = 7.2921150e-5         # rad/s, Earth rotation rate
SSO_RAAN_RATE = 2 * math.pi / (365.2422 * 86_400.0)  # rad/s, sun-synchronous precession

Vec = tuple[float, float, float]


def _rot_z(v: Vec, a: float) -> Vec:
    c, s = math.cos(a), math.sin(a)
    return (c * v[0] - s * v[1], s * v[0] + c * v[1], v[2])


def _rot_x(v: Vec, a: float) -> Vec:
    c, s = math.cos(a), math.sin(a)
    return (v[0], c * v[1] - s * v[2], s * v[1] + c * v[2])


def _cross(a: Vec, b: Vec) -> Vec:
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def _dot(a: Vec, b: Vec) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _norm(a: Vec) -> Vec:
    n = math.sqrt(_dot(a, a))
    return (a[0] / n, a[1] / n, a[2] / n)


def dcm_to_quat(x: Vec, y: Vec, z: Vec) -> tuple[float, float, float, float]:
    """Quaternion [w,x,y,z] of the rotation whose matrix has columns x, y, z."""
    m00, m01, m02 = x[0], y[0], z[0]
    m10, m11, m12 = x[1], y[1], z[1]
    m20, m21, m22 = x[2], y[2], z[2]
    tr = m00 + m11 + m22
    if tr > 0:
        s = math.sqrt(tr + 1.0) * 2
        q = (0.25 * s, (m21 - m12) / s, (m02 - m20) / s, (m10 - m01) / s)
    elif m00 > m11 and m00 > m22:
        s = math.sqrt(1.0 + m00 - m11 - m22) * 2
        q = ((m21 - m12) / s, 0.25 * s, (m01 + m10) / s, (m02 + m20) / s)
    elif m11 > m22:
        s = math.sqrt(1.0 + m11 - m00 - m22) * 2
        q = ((m02 - m20) / s, (m01 + m10) / s, 0.25 * s, (m12 + m21) / s)
    else:
        s = math.sqrt(1.0 + m22 - m00 - m11) * 2
        q = ((m10 - m01) / s, (m02 + m20) / s, (m12 + m21) / s, 0.25 * s)
    if q[0] < 0:  # canonical sign
        q = (-q[0], -q[1], -q[2], -q[3])
    return q


def quat_rotate(q: tuple[float, float, float, float], v: Vec) -> Vec:
    w, x, y, z = q
    u = (x, y, z)
    t = _cross(u, v)
    t = (2 * t[0], 2 * t[1], 2 * t[2])
    c = _cross(u, t)
    return (v[0] + w * t[0] + c[0], v[1] + w * t[1] + c[1], v[2] + w * t[2] + c[2])


@dataclass(frozen=True)
class OrbitModel:
    altitude_m: float
    inclination_deg: float
    raan_deg: float
    arg_lat_deg: float
    gmst_deg: float

    @classmethod
    def from_config(cls, cfg: dict[str, Any]) -> OrbitModel:
        return cls(
            altitude_m=float(cfg["altitude_m"]), inclination_deg=float(cfg["inclination_deg"]),
            raan_deg=float(cfg["raan_deg"]), arg_lat_deg=float(cfg["arg_lat_deg"]),
            gmst_deg=float(cfg["gmst_deg"]),
        )

    @property
    def a(self) -> float:
        return RE + self.altitude_m

    @property
    def mean_motion(self) -> float:
        return math.sqrt(MU / self.a ** 3)

    @property
    def period_s(self) -> float:
        return 2 * math.pi / self.mean_motion

    def _eci(self, t_s: float) -> tuple[Vec, Vec]:
        n = self.mean_motion
        u = math.radians(self.arg_lat_deg) + n * t_s
        raan = math.radians(self.raan_deg) + SSO_RAAN_RATE * t_s
        inc = math.radians(self.inclination_deg)
        r_pf: Vec = (self.a * math.cos(u), self.a * math.sin(u), 0.0)
        v_pf: Vec = (-self.a * n * math.sin(u), self.a * n * math.cos(u), 0.0)
        r = _rot_z(_rot_x(r_pf, inc), raan)
        v = _rot_z(_rot_x(v_pf, inc), raan)
        return r, v

    def state(self, t_s: float) -> dict[str, Any]:
        """ECEF position/velocity and geocentric lat/lon/alt at t_s after the epoch."""
        r_eci, v_eci = self._eci(t_s)
        theta = math.radians(self.gmst_deg) + OMEGA_E * t_s
        r = _rot_z(r_eci, -theta)
        v_rot = _rot_z(v_eci, -theta)
        w_x_r = _cross((0.0, 0.0, OMEGA_E), r)
        v = (v_rot[0] - w_x_r[0], v_rot[1] - w_x_r[1], v_rot[2] - w_x_r[2])
        rn = math.sqrt(_dot(r, r))
        lat = math.degrees(math.asin(r[2] / rn))
        lon = math.degrees(math.atan2(r[1], r[0]))
        return {"r_ecef_m": list(r), "v_ecef_mps": list(v), "lat_deg": lat, "lon_deg": lon,
                "alt_m": rn - RE}

    def nadir_quaternion(self, t_s: float) -> tuple[float, float, float, float]:
        """Body -> ECEF quaternion for nadir pointing: +Z to nadir, +X along track."""
        st = self.state(t_s)
        r: Vec = tuple(st["r_ecef_m"])  # type: ignore[assignment]
        v: Vec = tuple(st["v_ecef_mps"])  # type: ignore[assignment]
        z = _norm((-r[0], -r[1], -r[2]))
        vz = _dot(v, z)
        x = _norm((v[0] - vz * z[0], v[1] - vz * z[1], v[2] - vz * z[2]))
        y = _cross(z, x)
        return dcm_to_quat(x, y, z)
