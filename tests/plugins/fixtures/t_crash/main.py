"""Stages a partial product, then dies by SIGKILL (a hard crash: no cleanup runs)."""
import os
import signal

from orbitedge.sdk.plugin import Context


def run(ctx: Context) -> None:
    w = ctx.new_product("test.partial", "DERIVED")
    w.write(b"\xab" * (1 << 20))
    w._f.flush()
    os.kill(os.getpid(), signal.SIGKILL)
