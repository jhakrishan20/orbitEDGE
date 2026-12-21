"""Writes one small DERIVED product (test.ok) and succeeds."""
from orbitedge.sdk.plugin import Context


def run(ctx: Context) -> None:
    w = ctx.new_product("test.ok", "DERIVED")
    w.write(b"ok" * 1024)
    w.commit(time={"start_ns": 1, "end_ns": 2})
