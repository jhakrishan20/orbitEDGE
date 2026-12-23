"""Child-process bookkeeping for oe-supervisor: restart back-off and give-up (M7).

Pure state, no processes: the supervisor feeds it events (started, exited, heartbeat) and
wall-clock times, and asks it what to do. Unit-tested on its own.

Back-off: after the k-th consecutive failure the next start waits
min(initial * factor**(k-1), max). A run that lasted `stable_s` resets k. More than
`max_restarts` restarts inside `window_s` gives up (state FAILED); a critical child that
gives up puts the payload in SAFE (decided by the caller).

Hung detection: once a child has sent at least one HK heartbeat in its current run, a
heartbeat older than `heartbeat_timeout_s` (wall) while the process is still alive means
hung; the supervisor kills it and the exit takes the normal restart path.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class RestartPolicy:
    initial_backoff_s: float = 0.5
    factor: float = 2.0
    max_backoff_s: float = 30.0
    stable_s: float = 30.0
    max_restarts: int = 5
    window_s: float = 120.0
    heartbeat_timeout_s: float = 5.0   # 0 disables hung detection

    @classmethod
    def from_config(cls, d: dict[str, Any] | None) -> RestartPolicy:
        d = d or {}
        known = set(cls.__dataclass_fields__)
        unknown = set(d) - known
        if unknown:
            raise ValueError(f"supervisor.restart: unknown keys {sorted(unknown)}")
        p = cls(**{k: type(getattr(cls, k))(v) for k, v in d.items()})
        if p.initial_backoff_s <= 0 or p.factor < 1 or p.max_backoff_s < p.initial_backoff_s:
            raise ValueError("supervisor.restart: need 0 < initial <= max and factor >= 1")
        return p

    def backoff(self, consecutive_failures: int) -> float:
        k = max(1, consecutive_failures)
        return float(min(self.initial_backoff_s * self.factor ** (k - 1), self.max_backoff_s))


RUNNING, BACKOFF, FAILED, STOPPED = "running", "backoff", "failed", "stopped"


@dataclass
class ChildState:
    name: str
    critical: bool = False
    restart: bool = True
    state: str = STOPPED
    starts: int = 0
    restarts: int = 0
    hung_kills: int = 0
    consecutive_failures: int = 0
    started_at: float = 0.0
    next_start_at: float = 0.0
    last_exit_code: int | None = None
    last_heartbeat: float | None = None   # wall time of the last HK in this run
    restart_times: deque[float] = field(default_factory=deque)

    def on_started(self, now: float) -> None:
        self.state = RUNNING
        self.starts += 1
        self.started_at = now
        self.last_heartbeat = None

    def on_heartbeat(self, now: float) -> None:
        if self.state == RUNNING:
            self.last_heartbeat = now

    def is_hung(self, now: float, policy: RestartPolicy) -> bool:
        return (self.state == RUNNING and policy.heartbeat_timeout_s > 0
                and self.last_heartbeat is not None
                and now - self.last_heartbeat > policy.heartbeat_timeout_s)

    def on_exit(self, now: float, code: int | None, policy: RestartPolicy) -> str:
        """Record an unexpected exit; returns the new state (BACKOFF, FAILED or STOPPED)."""
        self.last_exit_code = code
        if now - self.started_at >= policy.stable_s:
            self.consecutive_failures = 0
        self.consecutive_failures += 1
        if not self.restart:
            self.state = STOPPED
            return self.state
        while self.restart_times and now - self.restart_times[0] > policy.window_s:
            self.restart_times.popleft()
        if len(self.restart_times) >= policy.max_restarts:
            self.state = FAILED
            return self.state
        self.restart_times.append(now)
        self.restarts += 1
        self.state = BACKOFF
        self.next_start_at = now + policy.backoff(self.consecutive_failures)
        return self.state

    def due(self, now: float) -> bool:
        return self.state == BACKOFF and now >= self.next_start_at

    def reset(self) -> None:
        """Operator reset (e.g. leaving SAFE): forget the failure history."""
        self.consecutive_failures = 0
        self.restart_times.clear()
        if self.state == FAILED:
            self.state = BACKOFF
            self.next_start_at = 0.0

    def summary(self) -> dict[str, Any]:
        return {"state": self.state, "critical": self.critical, "starts": self.starts,
                "restarts": self.restarts, "hung_kills": self.hung_kills,
                "last_exit_code": self.last_exit_code,
                "consecutive_failures": self.consecutive_failures}
