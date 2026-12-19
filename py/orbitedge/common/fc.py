"""Flight-computer ICD client helpers (BRIEF §6.11), Python side.

Messages are CBOR maps keyed by "t" over UDP. `FcListener` receives them on a service's
endpoint; `TimeModel` mirrors cpp/common/src/fc.cpp (mission-time extrapolation from
TIME, and the FPGA counter mapping):

    fpga_ns    = round((mission_ns - epoch) * (1 + drift_ppm*1e-6)) + offset_ns
    mission_ns = epoch + round((fpga_ns - offset_ns) / (1 + drift_ppm*1e-6))
"""
from __future__ import annotations

import socket
import time
from fractions import Fraction
from typing import Any

import cbor2

from .hk import parse_endpoint

# Intervals shorter than this don't update the rate estimate (see fc.cpp).
_MIN_RATE_INTERVAL_NS = 200_000_000


def encode(msg: dict[str, Any]) -> bytes:
    return cbor2.dumps(msg)


def udp_socket() -> socket.socket:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setblocking(False)
    return s


def send_to(sock: socket.socket, endpoint: str, msg: dict[str, Any]) -> bool:
    try:
        sock.sendto(encode(msg), parse_endpoint(endpoint))
        return True
    except OSError:
        return False


class FcListener:
    """Non-blocking UDP receiver for FC messages on one endpoint."""

    def __init__(self, endpoint: str) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(parse_endpoint(endpoint))
        self.sock.setblocking(False)

    @property
    def port(self) -> int:
        return int(self.sock.getsockname()[1])

    def recv_all(self) -> list[tuple[dict[str, Any], tuple[str, int]]]:
        out: list[tuple[dict[str, Any], tuple[str, int]]] = []
        while True:
            try:
                data, addr = self.sock.recvfrom(65535)
            except (BlockingIOError, InterruptedError):
                return out
            try:
                msg = cbor2.loads(data)
            except Exception:  # noqa: BLE001 — malformed datagram: reported, not fatal
                msg = {"_malformed": True}
            if isinstance(msg, dict):
                out.append((msg, addr))

    def recv(self, timeout: float) -> dict[str, Any] | None:
        self.sock.settimeout(timeout)
        try:
            data, _ = self.sock.recvfrom(65535)
        except (TimeoutError, BlockingIOError):
            return None
        finally:
            self.sock.setblocking(False)
        msg = cbor2.loads(data)
        return msg if isinstance(msg, dict) else None

    def close(self) -> None:
        self.sock.close()


class TimeModel:
    def __init__(self, epoch_ns: int) -> None:
        self.epoch_ns = epoch_ns
        self.valid = False
        self.mission_at_rx = 0
        self.mono_at_rx = 0
        self.rate = 1.0
        self.time_base_version = 0
        self.fpga_offset_ns = 0
        self.fpga_drift_ppm = 0.0

    def on_time(self, msg: dict[str, Any], mono_ns: int | None = None) -> None:
        mono = time.monotonic_ns() if mono_ns is None else mono_ns
        m = int(msg["mission_time_ns"])
        long_enough = mono > self.mono_at_rx + _MIN_RATE_INTERVAL_NS
        if "rate" in msg:
            self.rate = float(msg["rate"])  # CR-3: the FC states its clock rate
        elif self.valid and long_enough and m >= self.mission_at_rx:
            self.rate = (m - self.mission_at_rx) / (mono - self.mono_at_rx)
        self.mission_at_rx, self.mono_at_rx = m, mono
        self.time_base_version = int(msg["time_base_version"])
        self.fpga_offset_ns = int(msg["fpga_offset_ns"])
        self.fpga_drift_ppm = float(msg["fpga_drift_ppm"])
        self.valid = True

    def on_acq_cmd(self) -> None:
        self.rate = 1.0  # ICD: the FC runs at 1x from ACQ_CMD to the end of the window

    def mission_now(self, mono_ns: int | None = None) -> int | None:
        if not self.valid:
            return None
        mono = time.monotonic_ns() if mono_ns is None else mono_ns
        return self.mission_at_rx + int((mono - self.mono_at_rx) * self.rate)

    def _scale(self) -> Fraction:
        return 1 + Fraction(self.fpga_drift_ppm) / 1_000_000

    def fpga_from_mission(self, mission_ns: int) -> int:
        return round((mission_ns - self.epoch_ns) * self._scale()) + self.fpga_offset_ns

    def mission_from_fpga(self, fpga_ns: int) -> int:
        return self.epoch_ns + round((fpga_ns - self.fpga_offset_ns) / self._scale())
