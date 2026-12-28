"""Compile and sign the mission policy (BRIEF §6.8).

config/policy/mission-policy.yaml -> canonical CBOR -> Ed25519 signature with the dev key
keys/dev/policy_ed25519 (32-byte seed; generated with its .pub on first use — DEV ONLY).
Output: a bundle, canonical CBOR {policy: bstr, signature: bstr}, which oe-stored loads at
first boot (`store.initial_policy`) or receives through `apply_policy`.

    python -m orbitedge.tools.sign_policy [--in YAML] [--key SEED] [--out BUNDLE]
                                          [--set quotas.R2=0.5 --set policy_version=2]
Validation mirrors cpp/stored/src/policy.cpp: exactly the known keys, sane values.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any

import cbor2
import yaml

from orbitedge.common.config import repo_root

CLASSES = ("R0", "R1", "R2", "R3", "R4")
KEYS = {"policy_version", "capacity_bytes", "reserve_bytes", "quotas", "pressure",
        "rejected_scene_grace_s", "raw_optional_after_l1_ack", "allow_unacked_r1_eviction",
        "ack_timeout_passes", "max_retries", "priority", "recording"}


class PolicyError(ValueError):
    pass


def _exact(d: Any, keys: set[str], where: str) -> None:
    if not isinstance(d, dict):
        raise PolicyError(f"{where} must be a map")
    extra, missing = set(d) - keys, keys - set(d)
    if extra or missing:
        raise PolicyError(f"{where}: unknown {sorted(extra)} / missing {sorted(missing)}")


def validate(p: dict[str, Any]) -> dict[str, Any]:
    """Check and normalise (floats where the store expects numbers). Returns the policy."""
    _exact(p, KEYS, "policy")
    for k in ("policy_version", "capacity_bytes", "reserve_bytes", "rejected_scene_grace_s",
              "ack_timeout_passes", "max_retries"):
        if not isinstance(p[k], int) or isinstance(p[k], bool) or p[k] < 0:
            raise PolicyError(f"{k} must be a non-negative integer")
    if p["policy_version"] < 1:
        raise PolicyError("policy_version must be >= 1")
    _exact(p["quotas"], set(CLASSES), "quotas")
    if sum(float(v) for v in p["quotas"].values()) > 1.0 + 1e-9:
        raise PolicyError("quotas sum to more than 1")
    _exact(p["pressure"], {"amber", "red", "black"}, "pressure")
    a, r, b = (float(p["pressure"][k]) for k in ("amber", "red", "black"))
    if not 0 < a < r < b <= 1:
        raise PolicyError("pressure thresholds must satisfy 0 < amber < red < black <= 1")
    for k in ("raw_optional_after_l1_ack", "allow_unacked_r1_eviction"):
        if not isinstance(p[k], bool):
            raise PolicyError(f"{k} must be a boolean")
    _exact(p["priority"], {"class_base", "weights", "bounds"}, "priority")
    _exact(p["priority"]["class_base"], set(CLASSES), "priority.class_base")
    _exact(p["priority"]["weights"], {"plugin_score", "age_per_hour"}, "priority.weights")
    _exact(p["priority"]["bounds"], {"min", "max"}, "priority.bounds")
    for k, v in p["recording"].items():
        if v not in ("always", "never", "on_command"):
            raise PolicyError(f"recording.{k} must be always|never|on_command")
    return p


def load_key(path: Path, create: bool = True) -> bytes:
    from nacl.signing import SigningKey
    if not path.exists():
        if not create:
            raise FileNotFoundError(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        seed = os.urandom(32)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(seed)
        Path(str(path) + ".pub").write_bytes(bytes(SigningKey(seed).verify_key))
        print(f"sign_policy: generated DEV policy key {path} (+ .pub)", file=sys.stderr)
    seed = path.read_bytes()
    if len(seed) != 32:
        raise PolicyError(f"{path}: expected a 32-byte Ed25519 seed")
    return seed


def sign(policy: dict[str, Any], seed: bytes) -> bytes:
    """Bundle bytes for a validated policy."""
    from nacl.signing import SigningKey
    body = cbor2.dumps(validate(policy), canonical=True)
    sig = SigningKey(seed).sign(body).signature
    return bytes(cbor2.dumps({"policy": body, "signature": sig}, canonical=True))


def _set(p: dict[str, Any], assignment: str) -> None:
    path, _, raw = assignment.partition("=")
    keys = path.split(".")
    node = p
    for k in keys[:-1]:
        node = node[k]
    node[keys[-1]] = yaml.safe_load(raw)


def main(argv: list[str] | None = None) -> int:
    root = repo_root()
    ap = argparse.ArgumentParser(prog="oe-sign-policy")
    ap.add_argument("--in", dest="src", default=str(root / "config/policy/mission-policy.yaml"))
    ap.add_argument("--key", default=str(root / "keys/dev/policy_ed25519"))
    ap.add_argument("--out", default=str(root / "build/policy/mission-policy.signed.cbor"))
    ap.add_argument("--set", action="append", default=[], help="override key.path=value")
    a = ap.parse_args(argv)
    policy = yaml.safe_load(Path(a.src).read_text())
    for s in a.set:
        _set(policy, s)
    try:
        bundle = sign(policy, load_key(Path(a.key)))
    except PolicyError as e:
        print(f"sign_policy: invalid policy: {e}", file=sys.stderr)
        return 1
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(bundle)
    print(f"sign_policy: policy_version {policy['policy_version']} -> {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
