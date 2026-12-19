# Demo scenario config

`demo.yaml` (orbit, acquisitions A/B/C, passes, fault timeline for BRIEF §2) is authored
in **M7** when `make demo` is wired up. The pieces it references — scenes (M1), the sim
FPGA/FC (M2), the store (M3), plugins (M5) and the downlink/ground chain (M6) — are built
first, so the scenario file is deliberately deferred to avoid referencing things that do
not exist yet.
