# Power-cut test procedure (BRIEF §11 M8) — placeholder

The full procedure (20 physical power pulls during ingest, each followed by a clean
`make fsck` and invariants I1–I5) is authored in **M8**, once the store (M3), the
sim ingest chain (M2) and `make fsck` exist. This file is a deliberate placeholder so
the path referenced by the brief is present from M0.

Outline to be filled in at M8:
1. Start ingest of a known scene at a fixed `rate_scale`.
2. Operator pulls power at a logged mission-time offset.
3. On boot: capture boot_count, run recovery, run `make fsck`, check I1–I5.
4. Record recovery time and any quarantined products.
5. Repeat 20×; summarise in `docs/gates/M8.md`.
