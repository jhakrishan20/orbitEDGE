# CLAUDE.md — OrbitEdge MVP

Onboard software platform for a satellite payload computer (SAR + 7-band MSI), proven end-to-end on a
Jetson Orin NX with every external part mocked. Full spec: **`docs/MVP_BRIEF.md`** (read it before any
design work). Milestone gate reports live in `docs/gates/`.

## Build & test (run inside the dev container — see `docker/Dockerfile.dev`)
```
make bootstrap   # install deps (idempotent); in dev creates .venv
make build       # C++ (CMake/Ninja -> build/bin) + editable Python package
make test        # unit + integration (CPU, fast)
make test-plugins # M5 gate: BRIEF §8 acceptance on one real chain run (needs scenes)
make test-e2e    # M6 gate on real products: demo pass, alert first, ACK loop (needs scenes)
make test-faults # crash/kill suites (M3+; fill gate is tests/integration/test_m4_fill.py)
make policy      # sign config/policy/mission-policy.yaml -> build/policy/ (part of make build)
make scenes      # deterministic synthetic scenes -> scenes/ (+ scenes-check, ql-check)
make dev-up      # full chain via docker compose (make dev-down to stop); services heartbeat
make demo        # run the §2 scenario (M7+)
make fsck        # offline store consistency check I1-I7 (M3+)
```
Local (host) Python-only checks also work: `python -m pytest tests/unit tests/integration` (shm/UDS
chain tests skip off Linux). Containers need `--shm-size=1g` (rings live in /dev/shm). Dev helpers:
`python -m orbitedge.sim.fc.ctl acquire <scene>|status`; M2 gate at full rate:
`OE_GATE_RATE_SCALE=1.0 pytest tests/integration/test_m2_chain.py`.

## Repo map
- `contracts/include/oe/` — frozen C contracts; `cpp/contracts_tool/` (`oe-contracts`: layouts, CBOR).
- `py/orbitedge/tools/scenegen/` — `oe-scenegen` (SAR/MSI, BAQ4, `.oescene`); `tools/ql_preview.py` (dev).
- `py/orbitedge/contracts/` — Python mirrors of the contracts + round-trip tests.
- `cpp/common/` — crc32c (slicing-by-8/ARMv8), shm_ring (C1), net (UDP, UDS+fd passing), fc (time
  model, ACQ_CMD), config (`OE_CONFIG_JSON`, `cfg_req`), log, HK, service loop (`on_poll` + 1 Hz HK).
- `cpp/sim_fpga/` (scene replay into rings), `cpp/adapters/` (C2: `BlockClassifier` + L0/subscriber
  links), `cpp/stored/` (oe-stored: journal, index, segments, commit/recovery, API; `policy` =
  signed-policy verify, `lifecycle` = states/pins/pressure/eviction/GC/FC signals) — data-plane
  services (C++20). Python tools: `sdk/store_client.py`, `tools/{fsck,bench_ingest,sign_policy,frame_sink}.py`.
- `py/orbitedge/` — `common/` (HK, log, config, service, `cmdauth` HMAC, `crc32c_np`), `supervisor/`,
  `sim/fc` (clock, ACQ_CMD, contact plan, link relay), `sim/link` (loss/rate/windows/cut), `tools/`, plus:
- `downlink/` — `oe-downlink` (`__main__`: passes, pacing, lifecycle, TC bridge, ack timeout/probe;
  `planner.py`, `protocol.py` (packets, bitmaps; shared with ground), `state.py` (resume bitmaps)).
  `ground/gateway/` — `oe-ground-gw` (`reassembly.py`, `catalogue.py`: item.json + previews).
- `py/orbitedge/pipeline/` — `oe-pipeline` (`__main__`: triggers, runs, LOG on failure, live plugins;
  `runner.py`: one step per subprocess; `spec.py`: DAG/manifest validation). `sdk/`: `plugin.py`
  (`run(ctx)` Context/Writer), `arrays.py` (OEA1), `l0.py`, `baq.py`, `gpu.py` (`OE_GPU` xp shim), `live.py`.
- `plugins/<name>/{plugin.yaml,main.py,core.py}` — msi_l1, cloud_screen, sar_quicklook, ship_detect,
  prioritiser, live_stats (kind: live). Plugins only *request* tags/priorities; oe-pipeline applies them.
  Test-only plugins: `tests/plugins/fixtures/`.
- `config/` — `services/common.yaml` under `services/<name>.yaml` (passed as `OE_CONFIG_JSON`); `pipelines/`,
  `policy/`, `scenario/`. `deploy/jetson/` (M8), `scripts/` (bootstrap-dev, detect-target, bench).
- `tests/` — unit, integration, faults, plugins (acceptance; `m5_run` fixture), e2e. Harnesses:
  `tests/integration/{chain,store_harness,m5_harness,m6_harness}.py`.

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
M0–M3 accepted (CR-1, CR-3, §6.3 subscriber protocol); M4 (policy, pressure) and M5 (pipeline, §8
numbers; ADR 0001/0002, CR-4) delivered. **M6 complete** — awaiting review; `docs/gates/M6.md`: R0
alert first on the ground 0.13 s after AOS, 1% loss repaired by NAK, cut/kill resume from the bitmap,
ACK -> EVICTABLE -> DELETED, I6 clean. ADR 0003/0004, CR-5 (`usage.downlink`), CR-6 (LINK_STATUS). Next: M7.
