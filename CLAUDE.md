# CLAUDE.md — OrbitEdge MVP

Onboard software platform for a satellite payload computer (SAR + 7-band MSI), proven end-to-end on a
Jetson Orin NX with every external part mocked. Full spec: **`docs/MVP_BRIEF.md`** (read it before any
design work). Milestone gate reports live in `docs/gates/`.

## Build & test (run inside the dev container — see `docker/Dockerfile.dev`)
```
make bootstrap   # install deps (idempotent); in dev creates .venv
make build       # C++ (CMake/Ninja -> build/bin) + editable Python package
make test        # unit + integration (CPU, fast)
make test-faults # crash/kill/fill suites (M3+)
make scenes      # deterministic synthetic scenes -> scenes/ (+ scenes-check, ql-check)
make dev-up      # full chain via docker compose; shows services heartbeating
make dev-down
make demo        # run the §2 scenario (M7+)
make fsck        # offline store consistency check (M3+)
```
Local (host) Python-only checks also work: `python -m pytest tests/unit tests/integration`.

## Repo map
- `contracts/include/oe/` — frozen C contracts (C1 ring/block, C2 frame, ids, api ops).
- `cpp/contracts_tool/` — `oe-contracts`: prints compiled layouts, emits/echoes canonical headers + CBOR.
- `py/orbitedge/tools/scenegen/` — `oe-scenegen` (SAR/MSI, BAQ4, `.oescene`); `tools/ql_preview.py` (dev).
- `py/orbitedge/contracts/` — Python mirrors of the contracts + round-trip tests.
- `cpp/common/` — crc32c, sha256/ed25519 (libsodium), cbor (nlohmann), log, shm, time, HK, service loop.
- `cpp/sim_fpga/`, `cpp/adapters/`, `cpp/stored/` — data-plane services (C++20).
- `py/orbitedge/` — `common/` (HK, log, config, service), `sdk/`, `pipeline/`, `downlink/`,
  `supervisor/`, `sim/fc/`, `sim/link/`, `ground/gateway/`, `ground/console/`, `tools/`.
- `plugins/` — msi_l1, cloud_screen, sar_quicklook, ship_detect, prioritiser, live_stats. **M5.**
- `config/` — `services/*.yaml` (dev + jetson overlays), `pipelines/`, `policy/`, `scenario/`.
- `deploy/jetson/` — install, store setup, systemd units. **M8.**
- `scripts/` — bootstrap-dev, detect-target, run-demo, bench.
- `tests/` — unit, integration, faults, plugins, e2e.

## Working rules (from MVP_BRIEF §0 — non-negotiable)
1. **One milestone at a time.** At each gate: run checks, write `docs/gates/M<n>.md`, then STOP for review.
2. **Contracts in §6 are frozen.** Propose changes in the gate report ("Contract change requests"); never edit them unilaterally.
3. **Mocks are first-class code** behind the real interface; name simulated things `sim_*` / `oe-sim-*`.
4. **Never fake a result.** No hard-coded detections, no checks that skip-and-pass, no sleeping instead of
   waiting for an event. If it can't work yet, the test `xfail`s with a clear reason.
5. **Onboard code never reads scene ground truth** (`*.truth.json`) — tests and the ground console only.
6. **Small commits**, conventional messages (`feat(store): …`, `test(sim): …`). No deps outside BRIEF §10
   without listing them in the gate report.
7. Keep this file current at every gate.

## Architecture invariants (BRIEF §4 / §12)
One writer (`oe-stored`); fast path never waits on the store (drops counted at the FPGA only); products
immutable; manifests are truth, `index.db` is a rebuildable cache; commit is atomic; nothing deleted before
ACK except by signed policy / authenticated command (journaled); values live in signed policy or config.

## Conventions
- Logging: structured JSON lines to stdout (`ts_wall`, `ts_mission`, `component`, `level`, `event`, …);
  stable event codes in `docs/event-codes.md`.
- Mission logic uses FC mission time only; wall-clock is for timeouts/logs.
- C++20 (GCC 11+), Python ≥ 3.10. CPU-only in dev (`OE_GPU=off`); same code path on aarch64.
- IPC: UDS `SOCK_SEQPACKET` + CBOR (fd passing) for the store API; shm rings for sensor data; UDP for FC/link/HK.

## Status
**M1 complete (contracts as code + scenes)** — awaiting review. See `docs/gates/M1.md` (M0: `M0.md`).
Open: **CR-1** block header is 72 B as the §6.1 fields are written (brief comment says 80) — decide
before M2. Scenes are generated (`make scenes`, git-ignored); `make scenes-check` / `make ql-check`
are the M1 gates. `oe-contracts` (C++) is the layout/round-trip oracle for the Python mirrors.
