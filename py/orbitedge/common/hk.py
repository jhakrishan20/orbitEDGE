"""Housekeeping (HK) over UDP (BRIEF §6.12).

HK frames are CBOR maps with keys: component, pid, mode, heartbeat, ts_wall_ns,
ts_mission_ns, fields. The schema matches the C++ emitter (cpp/common/src/hk.cpp)
so either side can decode the other's frames.
"""
from __future__ import annotations

import os
import socket
import time
from typing import Any

import cbor2


def parse_endpoint(endpoint: str) -> tuple[str, int]:
    """Split "host:port" (rightmost colon is the port separator)."""
    host, sep, port = endpoint.rpartition(":")
    if not sep or not host or not port:
        raise ValueError(f"HK endpoint must be host:port, got: {endpoint!r}")
    return host, int(port)


class HkEmitter:
    def __init__(self, component: str, endpoint: str) -> None:
        self.component = component
        host, port = parse_endpoint(endpoint)
        info = socket.getaddrinfo(host, port, type=socket.SOCK_DGRAM)
        family, socktype, proto, _canon, sockaddr = info[0]
        self.sock = socket.socket(family, socktype, proto)
        self.sock.setblocking(False)
        self.sock.connect(sockaddr)

    def send(
        self,
        mode: str,
        heartbeat: int,
        ts_mission_ns: int | None = None,
        fields: dict[str, Any] | None = None,
    ) -> bool:
        """Best-effort, non-blocking. Returns False on a dropped/failed send."""
        msg = {
            "component": self.component,
            "pid": os.getpid(),
            "mode": mode,
            "heartbeat": heartbeat,
            "ts_wall_ns": time.time_ns(),
            "ts_mission_ns": ts_mission_ns,
            "fields": fields or {},
        }
        data = cbor2.dumps(msg)
        try:
            self.sock.send(data)
            return True
        except OSError:
            # Sink not up yet, or buffer full: don't crash the fast path.
            return False

    def close(self) -> None:
        self.sock.close()


class HkSink:
    """Receives HK frames (the FC HK sink role, BRIEF §6.12)."""

    def __init__(self, endpoint: str) -> None:
        host, port = parse_endpoint(endpoint)
        info = socket.getaddrinfo(host, port, type=socket.SOCK_DGRAM)
        family, socktype, proto, _canon, sockaddr = info[0]
        self.sock = socket.socket(family, socktype, proto)
        # No SO_REUSEADDR: on Linux two UDP sockets could then share the port and one
        # would silently receive every frame. A second sink must fail to bind, loudly.
        self.sock.bind(sockaddr)

    @property
    def port(self) -> int:
        return self.sock.getsockname()[1]

    def recv(self, timeout: float | None = 1.0) -> dict[str, Any] | None:
        """Return the next HK frame as a dict, or None on timeout."""
        self.sock.settimeout(timeout)
        try:
            data, _addr = self.sock.recvfrom(65535)
        except TimeoutError:
            return None
        return cbor2.loads(data)

    def close(self) -> None:
        self.sock.close()
