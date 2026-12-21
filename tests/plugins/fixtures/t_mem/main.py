"""Tries to allocate far past its memory limit (RLIMIT_AS -> MemoryError)."""
import numpy as np

from orbitedge.sdk.plugin import Context


def run(ctx: Context) -> None:
    w = ctx.new_product("test.partial", "DERIVED")
    w.write(b"\x01" * 4096)
    big = np.ones(int(ctx.config["alloc_mb"]) << 17, dtype=np.float64)  # alloc_mb MiB
    w.write(big[:1].tobytes())
