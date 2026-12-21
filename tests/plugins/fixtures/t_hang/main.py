"""Stages a partial product, then never returns (the step's timeout must end it)."""
import time

from orbitedge.sdk.plugin import Context


def run(ctx: Context) -> None:
    w = ctx.new_product("test.partial", "DERIVED")
    w.write(b"\xcd" * (1 << 20))
    w._f.flush()
    while True:          # the hang under test
        time.sleep(1.0)
