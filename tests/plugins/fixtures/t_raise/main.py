"""Stages a partial product, then raises (a plugin bug)."""
from orbitedge.sdk.plugin import Context


def run(ctx: Context) -> None:
    w = ctx.new_product("test.partial", "DERIVED")
    w.write(b"\xef" * 4096)
    raise RuntimeError("deliberate plugin failure")
