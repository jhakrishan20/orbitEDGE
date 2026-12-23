"""Mode manager (BRIEF §5.1, §6.11 MODE): the payload's operating mode, M7.

The mode is derived, every tick, from what the supervisor hears from the FC and the
services, in this order of precedence:

    SAFE        latched: a critical service gave up restarting, or an operator command;
                cleared only by command. The FC refuses acquisitions while SAFE.
    IMAGING     an acquisition window (ACQ_CMD start..end, mission time) is open
    DOWNLINK    a ground pass (CONTACT_PLAN aos..los) is open
    PROCESSING  oe-pipeline reports running steps
    IDLE        otherwise

Mission time only (FC TIME); the result is published to the FC as MODE on every change
and once a second.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from orbitedge.contracts import ids

IDLE, IMAGING, PROCESSING, DOWNLINK, SAFE = ids.MODES


@dataclass
class ModeInputs:
    mission_ns: int | None
    acq_windows: list[tuple[int, int]] = field(default_factory=list)   # (start_ns, end_ns)
    passes: list[tuple[int, int]] = field(default_factory=list)        # (aos_ns, los_ns)
    pipeline_running: int = 0


class ModeManager:
    def __init__(self) -> None:
        self.mode = IDLE
        self.reason = "boot"
        self.safe_reason: str | None = None
        self.changes = 0

    def enter_safe(self, reason: str) -> None:
        if self.safe_reason is None:
            self.safe_reason = reason

    def clear_safe(self) -> None:
        self.safe_reason = None

    @staticmethod
    def derive(inp: ModeInputs, safe_reason: str | None) -> tuple[str, str]:
        if safe_reason is not None:
            return SAFE, safe_reason
        now = inp.mission_ns
        if now is not None:
            if any(s <= now <= e for s, e in inp.acq_windows):
                return IMAGING, "acquisition window open"
            if any(a <= now < b for a, b in inp.passes):
                return DOWNLINK, "ground pass open"
        if inp.pipeline_running > 0:
            return PROCESSING, f"{inp.pipeline_running} pipeline run(s)"
        return IDLE, "nothing scheduled"

    def update(self, inp: ModeInputs) -> bool:
        """Recompute; True when the mode changed."""
        mode, reason = self.derive(inp, self.safe_reason)
        changed = mode != self.mode
        self.mode, self.reason = mode, reason
        if changed:
            self.changes += 1
        return changed
