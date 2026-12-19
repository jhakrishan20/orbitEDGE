"""Python mirror of the product manifest (BRIEF §6.5).

CBOR, signed with Ed25519 over the canonical CBOR of all fields except `signature`.
The C++ manifest codec lands with the store in M3; this is the authoritative mirror
used by producers (plugins/adapters) and the ground gateway's verifier.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import cbor2
from nacl.exceptions import BadSignatureError
from nacl.signing import SigningKey, VerifyKey


@dataclass
class Manifest:
    product_id: int = 0  # sat_id(16)|boot_count(16)|counter(32)
    acq_id: int = 0      # sat_id(16)|orbit(24)|seq_in_orbit(24)
    type: str = ""       # e.g. sar.l0.echo, msi.l1.toa, alert.ship
    level: str = "L0"    # L0|ANC|CAL|L1|FUSED|DERIVED|LOG|SCRATCH
    parents: dict[str, list[int]] = field(
        default_factory=lambda: {"requires": [], "derived_from": []}
    )
    producer: dict[str, str] = field(
        default_factory=lambda: {"component": "", "version": "", "image_hash": ""}
    )
    config_hash: str = ""
    cal_version: str = ""
    time: dict[str, int] = field(
        default_factory=lambda: {"start_ns": 0, "end_ns": 0, "time_base_version": 0}
    )
    footprint: list[list[float]] | None = None  # optional [[lat, lon], ...]
    size: int = 0
    sha256: bytes = b"\x00" * 32
    compression: str = "none"  # none|zstd
    retention_class: str = "R0"
    priority_initial: float = 0.0
    quality_flags: list[str] = field(default_factory=list)
    created: dict[str, int] = field(
        default_factory=lambda: {"mission_time_ns": 0, "boot_count": 0}
    )
    extra: dict[str, Any] = field(default_factory=dict)
    signature: bytes = b""

    def _body(self) -> dict[str, Any]:
        """All fields except `signature` (footprint omitted when absent)."""
        d: dict[str, Any] = {
            "product_id": self.product_id,
            "acq_id": self.acq_id,
            "type": self.type,
            "level": self.level,
            "parents": self.parents,
            "producer": self.producer,
            "config_hash": self.config_hash,
            "cal_version": self.cal_version,
            "time": self.time,
            "size": self.size,
            "sha256": self.sha256,
            "compression": self.compression,
            "retention_class": self.retention_class,
            "priority_initial": self.priority_initial,
            "quality_flags": self.quality_flags,
            "created": self.created,
            "extra": self.extra,
        }
        if self.footprint is not None:
            d["footprint"] = self.footprint
        return d

    def canonical_bytes(self) -> bytes:
        """Canonical CBOR of the signable body (deterministic key order)."""
        return cbor2.dumps(self._body(), canonical=True)

    def sign(self, signing_key: SigningKey) -> None:
        self.signature = signing_key.sign(self.canonical_bytes()).signature

    def verify(self, verify_key: VerifyKey) -> bool:
        try:
            verify_key.verify(self.canonical_bytes(), self.signature)
            return True
        except BadSignatureError:
            return False

    def to_cbor(self) -> bytes:
        d = self._body()
        d["signature"] = self.signature
        return cbor2.dumps(d, canonical=True)

    @classmethod
    def from_cbor(cls, data: bytes) -> Manifest:
        d = cbor2.loads(data)
        return cls(
            product_id=d["product_id"], acq_id=d["acq_id"], type=d["type"],
            level=d["level"], parents=d["parents"], producer=d["producer"],
            config_hash=d["config_hash"], cal_version=d["cal_version"], time=d["time"],
            footprint=d.get("footprint"), size=d["size"], sha256=d["sha256"],
            compression=d["compression"], retention_class=d["retention_class"],
            priority_initial=d["priority_initial"], quality_flags=d["quality_flags"],
            created=d["created"], extra=d["extra"], signature=d.get("signature", b""),
        )
