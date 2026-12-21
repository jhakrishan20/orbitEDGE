"""Declares an input type nobody produces; the runtime must fail the step, not hang."""
from orbitedge.sdk.plugin import Context


def run(ctx: Context) -> None:  # never reached
    ctx.input("test.never")
