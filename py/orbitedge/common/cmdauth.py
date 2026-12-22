"""Telecommand authentication (BRIEF §6.10): HMAC-SHA256 with a dev key.

The stand-in for real command-link authentication. The tag covers the canonical CBOR of
the whole message except its `hmac` field, so every field (type, product, hash, ranges) is
bound. Ground signs; the onboard TC bridge verifies before acting.

Known gap (gate report): no anti-replay counter. Replaying a TC is harmless in the MVP
(ACK, PIN, UNPIN and DELETE are idempotent; POLICY must be newer than the active policy).
"""
from __future__ import annotations

import hashlib
import hmac
import os
from pathlib import Path
from typing import Any

import cbor2

KEY_BYTES = 32


def load_key(path: str | os.PathLike[str], create: bool = False) -> bytes:
    """Read the raw 32-byte key; with `create`, generate it first if absent (dev only).

    Creation is race-free between processes: the key is written to a private temp file and
    hard-linked into place, so a reader sees either no file or the complete key."""
    p = Path(path)
    if not p.exists() and create:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, os.urandom(KEY_BYTES))
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.link(tmp, p)
        except FileExistsError:
            pass  # another process won the race; use its key
        finally:
            tmp.unlink(missing_ok=True)
    key = p.read_bytes()
    if len(key) != KEY_BYTES:
        raise ValueError(f"{p}: command key must be {KEY_BYTES} bytes, got {len(key)}")
    return key


def _body(msg: dict[str, Any]) -> bytes:
    return cbor2.dumps({k: v for k, v in msg.items() if k != "hmac"}, canonical=True)


def tag(key: bytes, msg: dict[str, Any]) -> bytes:
    return hmac.new(key, _body(msg), hashlib.sha256).digest()


def sign(key: bytes, msg: dict[str, Any]) -> dict[str, Any]:
    """A copy of msg with its `hmac` field set."""
    out = {k: v for k, v in msg.items() if k != "hmac"}
    out["hmac"] = tag(key, out)
    return out


def verify(key: bytes, msg: dict[str, Any]) -> bool:
    got = msg.get("hmac")
    if not isinstance(got, (bytes, bytearray)):
        return False
    return hmac.compare_digest(bytes(got), tag(key, msg))
