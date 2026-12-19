"""FC sim models: orbit, nadir attitude, mission clock, time mapping (BRIEF §6.11, §3.3)."""
import math
import time

from orbitedge.common.fc import TimeModel
from orbitedge.sim.fc.__main__ import MissionClock
from orbitedge.sim.fc.orbit import RE, OrbitModel, quat_rotate

ORBIT = OrbitModel(altitude_m=500_000.0, inclination_deg=97.4, raan_deg=80.0,
                   arg_lat_deg=0.0, gmst_deg=100.0)
EPOCH = 1_735_689_600_000_000_000


def test_circular_orbit_altitude_period_speed():
    assert abs(ORBIT.period_s / 60 - 94.6) < 0.2  # ~94.6 min at 500 km
    for t in range(0, 6000, 250):
        st = ORBIT.state(float(t))
        assert abs(st["alt_m"] - 500_000.0) < 1e-3
        r = st["r_ecef_m"]
        assert abs(math.sqrt(sum(c * c for c in r)) - (RE + 500_000.0)) < 1e-3


def test_inclination_bounds_latitude_and_ground_track_moves_west():
    lats = [ORBIT.state(t * 10.0)["lat_deg"] for t in range(int(ORBIT.period_s / 10) + 1)]
    assert abs(max(lats) - (180 - 97.4)) < 0.2 and abs(min(lats) + (180 - 97.4)) < 0.2
    # Earth turns under the orbit: successive equator crossings move ~23.7 deg west.
    n_period = ORBIT.period_s
    lon0 = ORBIT.state(0.0)["lon_deg"]
    lon1 = ORBIT.state(n_period)["lon_deg"]
    shift = (lon1 - lon0 + 540) % 360 - 180
    assert -25 < shift < -22


def test_ecef_velocity_matches_finite_difference():
    t, dt = 1234.0, 0.01
    a, b = ORBIT.state(t), ORBIT.state(t + dt)
    fd = [(b["r_ecef_m"][i] - a["r_ecef_m"][i]) / dt for i in range(3)]
    for i in range(3):
        assert abs(fd[i] - a["v_ecef_mps"][i]) < 0.5  # m/s


def test_nadir_quaternion_points_body_z_to_earth_centre():
    for t in (0.0, 900.0, 2700.0):
        q = ORBIT.nadir_quaternion(t)
        assert abs(sum(c * c for c in q) - 1.0) < 1e-12
        z_ecef = quat_rotate(q, (0.0, 0.0, 1.0))
        r = ORBIT.state(t)["r_ecef_m"]
        rn = math.sqrt(sum(c * c for c in r))
        assert sum(z_ecef[i] * (-r[i] / rn) for i in range(3)) > 1 - 1e-12


def test_mission_clock_rate_switch_is_continuous():
    c = MissionClock(EPOCH, 20.0)
    time.sleep(0.05)
    before = c.now()
    assert before - EPOCH >= 0.05 * 20 * 1e9 * 0.9
    assert c.set_rate(1.0) and not c.set_rate(1.0)
    after = c.now()
    assert 0 <= after - before < 0.05e9  # no jump at the switch
    time.sleep(0.1)
    assert 0.09e9 < c.now() - after < 0.3e9  # 1x now


def test_time_model_fpga_mapping_round_trip_and_rate():
    tm = TimeModel(EPOCH)
    tm.on_time({"mission_time_ns": EPOCH, "time_base_version": 1, "fpga_offset_ns": -1_500_000,
                "fpga_drift_ppm": 12.5}, mono_ns=0)
    for el in (0, 1, 999_999_937, 86_400 * 10**9):
        m = EPOCH + el
        assert abs(tm.mission_from_fpga(tm.fpga_from_mission(m)) - m) <= 1
    assert tm.fpga_from_mission(EPOCH) == -1_500_000
    tm.on_time({"mission_time_ns": EPOCH + 20 * 10**9, "time_base_version": 1,
                "fpga_offset_ns": 0, "fpga_drift_ppm": 0.0}, mono_ns=10**9)
    assert abs(tm.rate - 20.0) < 1e-9
    tm.on_acq_cmd()
    assert tm.mission_now(mono_ns=2 * 10**9) == EPOCH + 21 * 10**9
