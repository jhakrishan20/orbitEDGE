# OrbitEdge

**Onboard data platform for satellite payload computers.**

![Milestone](https://img.shields.io/badge/milestone-M6%20done-2ea44f)
![Target](https://img.shields.io/badge/target-Jetson%20AGX%20Orin%2064GB-76b900)
![JetPack](https://img.shields.io/badge/JetPack-6.2%20%7C%207.2-555)
![Languages](https://img.shields.io/badge/C%2B%2B20%20%2B%20Python%203.10%2B-555)

## The problem

Earth-observation sensors produce far more data than a satellite can send home. A SAR or
multispectral payload fills gigabytes per orbit, but the ground link is open for only a few
minutes per pass. Something onboard has to **store that data without losing it, work out what
matters, and send the most valuable data first**. Then it has to free space only once the ground
confirms receipt.

**OrbitEdge is that layer.** It runs on the payload computer, between the sensors and the radio.

## At a glance

- **Reference payload:** X-band SAR + a 7-band multispectral imager (MSI).
- **Real hardware:** proven on an NVIDIA **Jetson AGX Orin 64GB** developer kit. Sensors, FPGA, flight computer,
  radio link and ground station are simulated behind the same interfaces the real parts will use.
- **No data loss:** 200 randomised `kill -9` crashes during ingest, commit and state changes lost
  **0 acknowledged products** ([M3](docs/gates/M3.md), [M4](docs/gates/M4.md)).
- **Headroom:** stores raw data at **~261 MiB/s**, 3.5× the full sensor rate ([M3](docs/gates/M3.md)).
- **Onboard intelligence:** detects ships (**12/12**, 0 false alarms) and rejects cloudy scenes
  before they use up downlink ([M5](docs/gates/M5.md)).
- **Highest value first:** in a ground pass the ship alert reaches the ground **0.13 s after the
  link opens**; with 1% link loss every product still arrives verified ([M6](docs/gates/M6.md)).
- **Safe under pressure:** as storage fills it steps through Green → Amber → Red → Black, under a
  signed policy, and never deletes anything it may not ([M4](docs/gates/M4.md)).

---

## How it works

```
  ┌──────────┐   ┌──────────┐   ┌──────────┐   ┌─────────────┐   ┌──────────┐   ┌──────────┐
  │ 1 INGEST │──►│ 2 STORE  │──►│3 PROCESS │──►│4 PRIORITISE │──►│5 DOWNLINK│──►│ 6 EVICT  │
  │ sensors, │   │ journal, │   │ plugins: │   │ & COMPRESS  │   │ passes,  │   │ after    │
  │ FPGA DMA │   │ atomic   │   │ L1, cloud│   │ value-based │   │ resume,  │   │ ground   │
  │ rings    │   │ commit   │   │ SAR, ship│   │ queue       │   │ ACK      │   │ ACK      │
  └──────────┘   └──────────┘   └──────────┘   └─────────────┘   └──────────┘   └──────────┘
   C++ adapters    oe-stored     oe-pipeline     prioritiser      oe-downlink    oe-stored
```

1. **Ingest.** The payload FPGA DMAs sensor blocks into shared-memory rings. C++ adapters frame
   them and hand them to the store. The sensors never wait: if anything is too slow, whole blocks
   are dropped at the FPGA and counted.
2. **Store.** `oe-stored` is the only process that writes to disk. Every product is committed
   atomically: data fsynced, SHA-256 checked, an Ed25519-signed manifest written, then a journal
   record. After any crash, a product is either fully present or absent.
3. **Process.** Sandboxed Python plugins turn raw data into products: `msi_l1` (calibrated
   imagery), `cloud_screen` (rejects cloudy scenes), `sar_quicklook` (onboard SAR focusing) and
   `ship_detect` (ship alerts). They use the GPU when available and NumPy otherwise.
4. **Prioritise and compress.** The `prioritiser` scores every product: alerts first, rejected
   scenes last. Products are compressed for the link. Jetson-accelerated codecs (nvCOMP, hardware
   JPEG), decompressed at the ground, are *planned*; see [docs/downlink.md](docs/downlink.md) §13.
5. **Downlink.** During each ground pass the highest-value products go down first, in verified
   chunks. A dropped link resumes from where it stopped at the next pass.
6. **Evict.** The ground ACKs each product it received intact. Only then is its space freed. When
   storage runs short, a **signed policy** decides what may go, and every deletion is journaled.

## Guarantees

| Guarantee | How it is enforced | How it is proven |
|---|---|---|
| No acknowledged product is ever lost | Atomic commit order; journal replayed at boot | 200× `kill -9`, 0 loss ([M3](docs/gates/M3.md), [M4](docs/gates/M4.md)) |
| Sensors never wait on storage | Lock-free shm rings; drops only at the FPGA, counted | 0 drops at full rate, ~76 MB/s ([M2](docs/gates/M2.md)) |
| Products are immutable and verifiable | SHA-256 + Ed25519-signed manifest per product | `fsck` checks invariants I1–I7 offline |
| Nothing deleted without authority | Ground ACK, signed policy rule, or authenticated command | `fsck` I6 requires evidence for every deletion |
| Every downlinked product arrives verified or is retried | Chunk CRCs, SHA-256 + signature check on the ground, NAK repair, bitmap resume, ack timeout | 1% loss, link cut and `kill -9` mid-pass tests ([M6](docs/gates/M6.md)) |
| Storage pressure is handled, not crashed into | Green/Amber/Red/Black levels with fixed actions; R0 alerts always writable | Scripted fill test ([M4](docs/gates/M4.md)) |
| The index can always be rebuilt | Manifests + journal are the truth; SQLite is a cache | Rebuilt and reconciled at every recovery |
| Power-cut safe on real hardware | fsync discipline on a dedicated ext4 store | 20 physical power pulls on the Jetson (*M8, planned*) |

## Architecture

| Layer | Component | Language | Role |
|---|---|---|---|
| Data plane | `oe-sim-fpga` | C++20 | Replays scenes into shm DMA rings, like the payload FPGA |
| | `oe-adapter-sar` / `-msi` | C++20 | Frame sensor blocks; feed the store and live subscribers |
| | `oe-stored` | C++20 | The only writer: journal, commit, recovery, lifecycle, pressure |
| Processing | `oe-pipeline` + plugins | Python | Runs sandboxed plugins (memory, time and GPU limits) |
| Operations | `oe-downlink` | Python | Pass planning, chunked transfer, resume, ACK handling |
| | `oe-supervisor` | Python | Starts and watches services; modes and health |
| | `oe-sim-fc`, `oe-sim-link` | Python | Simulated flight computer and space link |
| Ground | `oe-ground-gw`, `oe-console` | Python | Reassembly, verification, ACKs; dashboard with fault buttons |

**IPC:** shared-memory rings for sensor data; Unix `SOCK_SEQPACKET` + CBOR with fd passing for the
store API (zero-copy); UDP for the flight computer, link and housekeeping. The frozen interface
contracts are in [contracts/include/oe/](contracts/include/oe/) and documented in
[docs/interface_contract.md](docs/interface_contract.md).

## Real vs simulated

<img src="docs/images/jetson-agx-orin-testbed.jpg" alt="Jetson AGX Orin 64GB testbed" width="420">

The Jetson plays the satellite's payload computer. Everything that would fly runs on it natively
under systemd. Everything that wouldn't fly is simulated behind the real interface.

| Real (on the Jetson) | Simulated (`oe-sim-*`) |
|---|---|
| AGX Orin 12-core CPU + Ampere GPU, 64 GB RAM | SAR and MSI sensors, payload FPGA, PCIe DMA |
| 64 GB eMMC; store on a dedicated 8 GiB ext4 image | Flight computer: time, orbit, attitude, commands, contact plan |
| JetPack Linux, filesystem, real power-cut behaviour | Radio and space link (rate-limited, lossy, pass windows); ground station |

The guarantees are about real disks, power and throughput, so the final proof runs on this
board. Supported lines: **JetPack 6.2.x** (Ubuntu 22.04) and **7.2.x** (Ubuntu 24.04); see
[docs/deployment.md](docs/deployment.md).

---

## Status

| Milestone | Scope | Status |
|---|---|---|
| M0 | Skeleton, dev container, CI, supervisor | ✅ Accepted |
| M1 | Contracts as code (C++ ↔ Python), synthetic scenes | ✅ Accepted |
| M2 | Sim FPGA, DMA rings, adapters, FC time | ✅ Accepted |
| M3 | Product store: journal, commit, recovery, API | ✅ Accepted |
| M4 | Lifecycle, retention, storage pressure, signed policy | ✅ Done |
| M5 | Pipeline runtime and the six plugins | ✅ Done |
| M6 | Downlink, space link, ground gateway, ACK loop | ✅ Done |
| M7 | Supervisor modes, mission console, hands-off demo | ✅ Done |
| M8 | Jetson deployment, benchmarks, 20 power pulls | 🔧 Dev side done; hardware runs pending |
| M9 | Demo polish: under 15 minutes from cold start | 🔧 Dev side done; timed cold start pending |

**Measured so far** (x86-64 dev container; Jetson numbers come from the M8 hardware runs):

| Measure | Result | Source |
|---|---|---|
| Raw (L0) write rate | ~261 MiB/s (3.5× full sensor rate) | [M3](docs/gates/M3.md) |
| Store recovery after `kill -9` | median 173 ms, max 348 ms (200 runs) | [M4](docs/gates/M4.md) |
| SAR quick-look | 12/12 targets at 0 px error; ~4.2 s per scene on CPU | [M5](docs/gates/M5.md) |
| Ship detection | recall 12/12, 0 false alarms; 0 detections on empty sea | [M5](docs/gates/M5.md) |
| Cloud screening | 0.830 vs 0.850 truth (cloudy); 0.092 vs 0.100 (clear) | [M5](docs/gates/M5.md) |
| Ship alert to the ground | first product verified, 0.13 s after AOS (demo pass, real products) | [M6](docs/gates/M6.md) |
| Downlink under 1% loss | 26 dropped datagrams repaired by 3 NAKs; 13/13 products verified | [M6](docs/gates/M6.md) |
| Hands-off demo (`make demo`) | §2 story end to end, every check passing; store `kill -9` mid-acquisition back in < 1 s with zero sensor drops | [M7](docs/gates/M7.md) |

## Quick start

**Dev container** (recommended; needs Docker, or Docker Desktop with WSL2 on Windows):

```bash
make dev-up                        # Ubuntu 22.04 image (JetPack 6 line); UBUNTU_VERSION=24.04 for JetPack 7
docker compose -f docker/compose.dev.yml run --rm onboard bash -lc "make build && make test"
make dev-down
```

**Native Ubuntu / WSL2:**

```bash
make bootstrap && make build && make test   # deps, C++ + Python build, unit + integration tests
make scenes                                 # deterministic synthetic SAR/MSI scenes
make test-plugins                           # plugin acceptance on a real chain run
make test-e2e                               # demo pass on real products: alert first, ACK loop
make test-faults                            # 200x kill -9 crash suite
make fsck                                   # offline store consistency check
make bench                                  # ingest benchmark
make demo                                   # full §2 scenario hands-off; console at http://localhost:8080/
```

**Python-only checks** (any host, Windows included):

```bash
python -m pip install cbor2 pyyaml pytest
python -m pytest tests/unit tests/integration   # shm/UDS tests skip off Linux
```

**On the Jetson** (M8): see [deploy/jetson/](deploy/jetson/README.md). Run
`scripts/detect-target.sh` first.

## Running the demo

The demo tells the BRIEF §2 story in nine steps, in about 2 minutes hands-off. It covers a
cloudy scene rejected onboard, a clear one calibrated, ships found in radar, the alert first
down the link, a cut link resumed, ACKs freeing space, the store killed mid-acquisition and
the storage filled to Black. Every step ends in checks measured from the running system.
Open the console at **http://localhost:8080/** (or the Jetson's address). A strip at the top
shows the step, what to say and which panel to look at, and that panel is highlighted.

| How | Command | Wall time |
|---|---|---|
| Hands-off (CI, rehearsal) | `make demo` | ~2 min |
| Presenting, fixed pace (each step held 20 s) | `make demo DEMO_ARGS=--present` | ~5 min |
| Presenting, your pace (**Next** button on the console) | `make demo DEMO_ARGS=--manual` | as long as you talk |
| Keep the stack up afterwards | add `--keep` (Ctrl-C ends it) | |

**Dev, one box:** in the dev container, publishing the console port:

```bash
docker compose -f docker/compose.dev.yml run --rm --service-ports onboard \
  bash -lc "make build && make scenes && make demo DEMO_ARGS=--present"
```

**Jetson + laptop** (the M9 gate setup). Do the one-time two-box setup first: install,
overlays and keys, in [deploy/jetson/ → Two-box](deploy/jetson/README.md). Then:

```bash
OE_OVERLAY=twobox/ground.yaml scripts/ground-up.sh                     # laptop
make jetson-demo DEMO_ARGS="--present --ground-url http://<laptop>:8080" # Jetson
```

**Cold start in under 15 minutes (M9 gate).** The budget, from power on:

| Phase | Budget |
|---|---|
| Jetson boots; `orbitedge.target` up (store fsck runs first) | ~1–2 min |
| Laptop: ground stack up; console open | ~1 min, in parallel |
| `jetson-demo --present` to *Demo complete* | ~5 min |
| Margin (questions, a re-run after a failed step) | ~7 min |

`demo-summary.json` records the Jetson's uptime at the start and end of the run, so the
cold-start time is measured, not estimated.

## Repository layout

```
contracts/include/oe/   frozen C contracts (DMA ring, block/frame headers, ids, API ops)
cpp/                    data plane: common, sim_fpga, adapters, stored, contracts_tool
py/orbitedge/           SDK, pipeline, downlink, supervisor, sims (fc, link), ground, tools
plugins/                onboard processing plugins
config/                 service configs, pipelines, signed policy, scenarios
deploy/jetson/          Jetson install, store setup, systemd units
docs/                   brief, gate reports, ADRs, event codes, target, benchmarks
tests/                  unit, integration, faults, plugins, e2e
```

## Documentation

| Document | What it covers |
|---|---|
| [docs/architecture.md](docs/architecture.md) | Stack, OS (Linux; custom Yocto distro for flight), processes, data chain, transports, store, deployment |
| [docs/interface_contract.md](docs/interface_contract.md) | Interface contract: every contract, payload, file format and port |
| [docs/storage.md](docs/storage.md) | Product store: product types, on-disk layout, SQLite index, CRUD, recovery |
| [docs/gates/](docs/gates/) | Milestone gate reports: what was built, test evidence, decisions |
| [docs/data_processing.md](docs/data_processing.md) | How raw data becomes an image, how plugins detect ships and clouds, Jetson libraries, measured results |
| [docs/image_processing.md](docs/image_processing.md) | From image to inference: preparation stages, what can and cannot be detected, architecture, classes, models, libraries (inference models are *proposed*) |
| [docs/downlink.md](docs/downlink.md) | How each ground pass is budgeted, ordered, packed and paced; loss recovery; compression (planned) |
| [docs/event-codes.md](docs/event-codes.md) | Stable log event codes |
| [docs/adr/](docs/adr/) | Architecture decision records |
| [docs/memory_utilization.md](docs/memory_utilization.md) | Memory on the Jetson: which service takes how much, for what, when it is taken and returned |
| [docs/fault_handelling.md](docs/fault_handelling.md) | Every fault and failure: what it would cause, how it is detected, contained and recovered, what it can cost |
| [docs/deployment.md](docs/deployment.md) | Deployment platform, shipping and updating software, health monitoring and maintenance; probed Jetson details |
| [deploy/jetson/](deploy/jetson/README.md) | Jetson installation |
