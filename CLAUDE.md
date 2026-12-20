# CLAUDE.md — OrbitEdge MVP

Onboard software platform for a satellite payload computer (SAR + 7-band MSI), proven end-to-end on a
Jetson Orin NX with every external part mocked. Full spec: **`docs/MVP_BRIEF.md`** (read it before any
design work). Milestone gate reports live in `docs/gates/`.

## Build & test (run inside the dev container — see `docker/Dockerfile.dev`)
```
make bootstrap   # install deps (idempotent); in dev creates .venv
make build       # C++ (CMake/Ninja -> build/bin) + editable Python package
make test        # unit + integration (CPU, fast)
make test-faults # crash/kill suites (M3+; fill gate is tests/integration/test_m4_fill.py)
make policy      # sign config/policy/mission-policy.yaml -> build/policy/ (part of make build)
make scenes      # deterministic synthetic scenes -> scenes/ (+ scenes-check, ql-check)
make dev-up      # full chain via docker compose; shows services heartbeating
make dev-down
make demo        # run the §2 scenario (M7+)
make fsck        # offline store consistency check I1-I7 (M3+)
```
Local (host) Python-only checks also work: `python -m pytest tests/unit tests/integration` (shm/UDS
chain tests skip off Linux). Containers need `--shm-size=1g` (rings live in /dev/shm). Dev helpers:
`python -m orbitedge.sim.fc.ctl acquire <scene>|status`; M2 gate at full rate:
`OE_GATE_RATE_SCALE=1.0 pytest tests/integration/test_m2_chain.py`.

## Repo map
- `contracts/include/oe/` — frozen C contracts (C1 ring/block, C2 frame, ids, api ops).
- `cpp/contracts_tool/` — `oe-contracts`: prints compiled layouts, emits/echoes canonical headers + CBOR.
- `py/orbitedge/tools/scenegen/` — `oe-scenegen` (SAR/MSI, BAQ4, `.oescene`); `tools/ql_preview.py` (dev).
- `py/orbitedge/contracts/` — Python mirrors of the contracts + round-trip tests.
- `cpp/common/` — crc32c (slicing-by-8/ARMv8), shm_ring (C1), net (UDP, UDS+fd passing), fc (time
  model, ACQ_CMD), config (`OE_CONFIG_JSON`, `cfg_req`), log, HK, service loop (`on_poll` + 1 Hz HK).
- `cpp/sim_fpga/` (scene replay into rings), `cpp/adapters/` (C2: `BlockClassifier` + L0/subscriber
  links), `cpp/stored/` (oe-stored: journal, index, segments, commit/recovery, API; `policy` =
  signed-policy verify, `lifecycle` = states/pins/pressure/eviction/GC/FC signals) — data-plane
  services (C++20). `py/orbitedge/sdk/store_client.py`, `tools/fsck.py`, `tools/bench_ingest.py`,
  `tools/sign_policy.py`.
- `py/orbitedge/tools/frame_sink.py` — L0-writer **test double** + live-subscriber client (tests/dev).
- `py/orbitedge/` — `common/` (HK, log, config, service), `sdk/`, `pipeline/`, `downlink/`,
  `supervisor/`, `sim/fc/`, `sim/link/`, `ground/gateway/`, `ground/console/`, `tools/`.
- `plugins/` — msi_l1, cloud_screen, sar_quicklook, ship_detect, prioritiser, live_stats. **M5.**
- `config/` — `services/common.yaml` (shared: epoch, rate_scale, streams, rings, FC endpoints) merged
  under `services/<name>.yaml`; supervisor passes the result as `OE_CONFIG_JSON`. Also `pipelines/`,
  `policy/`, `scenario/`.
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
M0–M2 accepted (CR-1: 72 B block header; CR-3: TIME `rate`; §6.3 subscriber protocol).

M3 accepted (store core; `docs/gates/M3.md`).

**M4 complete (lifecycle + policy)** — awaiting review; see `docs/gates/M4.md`. The store's
capacity/quotas/thresholds/priorities come only from the Ed25519-signed policy
(`make policy` -> `build/policy/mission-policy.signed.cbor`, key `keys/dev/policy_ed25519`;
`apply_policy` needs a strictly newer version; persisted in `state/policy.cbor`). Journal adds
STATE/PIN/PRIORITY/TAG/POLICY/PRESSURE; DELETED keeps the manifest as a tombstone. Pressure
green/amber/red/black evaluated every 100 ms with the §6.7 actions; Black = only R0 + reserve
released; store -> FC `REQ_NO_L0_ACQ`/`REFUSE_ACQ` on `fc.rx_addr` (FC sim refuses acquisitions).
fsck adds I6 (deletion evidence) and I7 (requires-parents). Tests: `test_m4_fill.py` (gate),
kill suite with lifecycle ops (`state.after_journal`). Store test harness signs a policy per test
(`StoreProc(policy=...)`, `signed()`). Next: M5 pipeline + plugins.
