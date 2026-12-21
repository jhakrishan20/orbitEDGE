"""GPU shim (BRIEF §3.2, §8): one array namespace `xp` for NumPy or CuPy.

`OE_GPU` selects the backend at runtime:
  off  — NumPy, always (the dev default).
  auto — CuPy if it imports and a CUDA device answers, else NumPy (logged, never fatal).
  on   — CuPy or an error (for benchmarks that must not silently fall back).

Plugins write their maths once against `xp` and move data with `to_device` / `to_host`.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

import numpy as np


class GpuUnavailable(RuntimeError):
    pass


@dataclass
class Backend:
    xp: Any                 # numpy or cupy
    name: str               # "numpy" or "cupy"
    reason: str = ""        # why NumPy was chosen under auto (empty otherwise)

    @property
    def is_gpu(self) -> bool:
        return self.name == "cupy"

    def to_device(self, a: Any) -> Any:
        return self.xp.asarray(a)

    def to_host(self, a: Any) -> np.ndarray:
        if self.is_gpu:
            return self.xp.asnumpy(a)  # type: ignore[no-any-return]
        return np.asarray(a)

    def synchronize(self) -> None:
        if self.is_gpu:
            self.xp.cuda.Stream.null.synchronize()


def _try_cupy() -> tuple[Any | None, str]:
    try:
        import cupy  # type: ignore[import-not-found]
    except Exception as e:  # noqa: BLE001 — any import failure means "no GPU path"
        return None, f"cupy import failed: {type(e).__name__}: {e}"
    try:
        if cupy.cuda.runtime.getDeviceCount() < 1:
            return None, "no CUDA device"
        cupy.zeros(1).sum().item()  # a real round trip, not just an import
    except Exception as e:  # noqa: BLE001
        return None, f"CUDA unusable: {type(e).__name__}: {e}"
    return cupy, ""


def select(mode: str | None = None) -> Backend:
    mode = (mode or os.environ.get("OE_GPU", "off")).lower()
    if mode not in ("off", "auto", "on"):
        raise ValueError(f"OE_GPU must be off|auto|on, not {mode!r}")
    if mode == "off":
        return Backend(np, "numpy", "OE_GPU=off")
    cp, why = _try_cupy()
    if cp is not None:
        return Backend(cp, "cupy")
    if mode == "on":
        raise GpuUnavailable(why)
    return Backend(np, "numpy", why)
