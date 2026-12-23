# Demo scenario config

`demo.yaml` drives `make demo` (`python -m orbitedge.tools.demo`, BRIEF §2). It names the
scenes for acquisitions A (cloudy MSI), B (clear MSI), C (12-ship SAR) and D (store-kill),
the demo policy overrides (capacity, signed at setup), the link (1 % loss, rate), the two
passes (pass 1 sized so the cloudy L1 does not fit, cut half-way; pass 2 drains and ACKs),
the fault timeline (kill oe-stored 30 % into D, fill amber → red → black → clear) and the
wall-clock timeouts for each step.

The runner writes a fresh tree under `scenario.root` (overlay, signed policy, store,
downlink state, ground catalogue, `logs/stack.log`), starts the supervisor with
`OE_OVERLAY`, waits on events (never sleeps for a result) and writes `demo-summary.json`.
Watch it live on the console at http://localhost:8080/. `make demo DEMO_ARGS=--keep`
leaves the stack running afterwards.
