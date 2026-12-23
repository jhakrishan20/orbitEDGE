"""prioritiser: sets the current priority of every product of the acquisition (BRIEF §8).

    priority = class_base[class] + w_score * score + w_age * age_hours
    x rejected_multiplier when the scene was rejected; clamped to the policy bounds.

class_base, the weights and the bounds come from the active signed policy (§6.8, read
through the store). `score` is the product's own plugin score (manifest extra.score) or,
failing that, the acquisition's score from its scoring products (cloud_screen,
ship_detect). Age is mission hours since the data were taken. The priorities are
requested; oe-pipeline applies them with set_priority.
"""
from __future__ import annotations

import os
from typing import Any

from orbitedge.sdk.plugin import Context
from orbitedge.sdk.store_client import StoreError

# EVICTABLE is left out: it is on its way to GC, a priority there changes nothing.
_LIVE = ("STORED", "QUEUED", "TRANSMITTING", "TRANSMITTED", "ACKED")


def compute(pol: dict[str, Any], rc: str, score: float, age_h: float, rejected: bool,
            rejected_multiplier: float) -> float:
    p = (float(pol["class_base"].get(rc, 0.0)) + float(pol["weights"]["plugin_score"]) * score
         + float(pol["weights"]["age_per_hour"]) * age_h)
    if rejected:
        p *= rejected_multiplier
    return max(float(pol["bounds"]["min"]), min(float(pol["bounds"]["max"]), p))


def run(ctx: Context) -> None:
    cfg = ctx.config
    pol = ctx.policy_priority()
    scoring = [i for i in ctx.inputs if i.type in cfg["score_types"]]
    acq_score = max((float(i.extra["score"]) for i in scoring if "score" in i.extra),
                    default=float(cfg["default_score"]))
    rejected = any(bool(i.extra.get("rejected")) for i in scoring)
    now = ctx.mission_time_ns
    mult = float(cfg["rejected_multiplier"])
    n = 0
    for row in ctx.query(acq_id=ctx.acq_id):
        if row["state"] not in _LIVE:
            continue
        try:
            m, _raw, fd = ctx.client.open(int(row["product_id"]))
        except StoreError as e:
            if e.code != "E_NOENT":
                raise
            continue   # acked and garbage-collected since the query: nothing to rank
        os.close(fd)
        extra = m.get("extra", {})
        score = float(extra["score"]) if "score" in extra else acq_score
        end_ns = int(row.get("end_ns") or 0)
        age_h = max(0.0, (now - end_ns) / 3.6e12) if (now and end_ns) else 0.0
        p = compute(pol, str(row["retention_class"]), score, age_h, rejected, mult)
        ctx.request_priority(int(row["product_id"]), p,
                             f"prioritiser score={score:.3f} age_h={age_h:.2f}"
                             + (" rejected" if rejected else ""))
        n += 1
    ctx.metrics.update({"priorities": n, "acq_score": acq_score, "rejected": rejected})
    ctx.log.info("priorities_computed", acq_id=ctx.acq_id, n=n, acq_score=acq_score,
                 rejected=rejected)
