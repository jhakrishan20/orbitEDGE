"""Pass planner (BRIEF §6.10): "R0 first, then by current priority; manifest before data;
packed to rate x (los - aos) x 0.9".

Pure functions, no I/O. The plan is a list of items:

* `full`     — MANIFEST, then the unsent chunks, then EOF (R0 products, and re-sends).
* `manifest` — the MANIFEST only (phase 2: every planned non-R0 product's manifest goes
  before any non-R0 data, so the ground catalogue knows the whole pass early; §2 step 5).
* `data`     — the unsent chunks, then EOF (phase 3, in priority order).

Order: R0 before the rest; then products whose type starts with one of `first_types`
(config: alerts); then current priority, highest first; then product_id (oldest first).

Packing is greedy in that order: a product goes in if its remaining cost fits the budget
left; one that cannot fit in a whole pass budget may take the rest of the budget as a
partial send (it resumes next pass from the chunk bitmap); otherwise it waits.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .protocol import CHUNK_OVERHEAD, EOF_BYTES


@dataclass
class Candidate:
    product_id: int
    retention_class: str
    priority: float
    type: str
    chunk_bytes: int           # this product's chunk size
    size: int
    unsent: int                # chunks still to send (0 for a probe: MANIFEST + EOF only)
    manifest_bytes: int = 512  # estimate when the manifest has not been read yet
    resend: bool = False       # NAK'd or ack-timeout probe: always a `full` item

    def chunk_cost(self, n: int) -> int:
        return n * (self.chunk_bytes + CHUNK_OVERHEAD)

    def cost(self) -> int:
        return self.manifest_bytes + self.chunk_cost(self.unsent) + EOF_BYTES


@dataclass
class Item:
    kind: str                  # full | manifest | data
    product_id: int
    max_chunks: int | None = None  # partial send: at most this many chunks, no EOF


@dataclass
class Plan:
    items: list[Item] = field(default_factory=list)
    planned_bytes: int = 0
    products: list[int] = field(default_factory=list)
    partial: list[int] = field(default_factory=list)
    waiting: list[int] = field(default_factory=list)   # eligible but did not fit


def order_key(c: Candidate, first_types: tuple[str, ...]) -> tuple[int, int, float, int]:
    return (0 if c.retention_class == "R0" else 1,
            0 if c.type.startswith(first_types) else 1,
            -c.priority, c.product_id)


def pass_budget(rate_bytes_per_s: float, aos_ns: int, los_ns: int, fill: float) -> int:
    return int(rate_bytes_per_s * max(0, los_ns - aos_ns) / 1e9 * fill)


def plan_pass(cands: list[Candidate], budget: int, pass_total_budget: int,
              first_types: tuple[str, ...] = ()) -> Plan:
    """Plan `cands` into `budget` bytes. `pass_total_budget` (the whole pass) decides which
    products can never fit and so may be sent partially."""
    plan = Plan()
    left = budget
    ordered = sorted(cands, key=lambda c: order_key(c, first_types))

    def take(c: Candidate) -> int | None:
        """Chunks to send (None = whole remainder) or -1 if it cannot go now."""
        nonlocal left
        if c.cost() <= left:
            left -= c.cost()
            return None
        oversize = c.cost() > pass_total_budget
        room = left - c.manifest_bytes
        n = room // (c.chunk_bytes + CHUNK_OVERHEAD) if room > 0 else 0
        if oversize and n > 0:
            left -= c.manifest_bytes + c.chunk_cost(n)
            return int(n)
        return -1

    phase3: list[tuple[Candidate, int | None]] = []
    for c in ordered:
        n = take(c)
        if n == -1:
            plan.waiting.append(c.product_id)
            continue
        plan.products.append(c.product_id)
        if n is not None:
            plan.partial.append(c.product_id)
        if c.retention_class == "R0" or c.resend:
            plan.items.append(Item("full", c.product_id, n))
        else:
            phase3.append((c, n))
    plan.items.extend(Item("manifest", c.product_id) for c, _ in phase3)
    plan.items.extend(Item("data", c.product_id, n) for c, n in phase3)
    plan.planned_bytes = budget - left
    return plan
