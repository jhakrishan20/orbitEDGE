# OrbitEdge

**Onboard software platform for satellite payload computers.** OrbitEdge takes in raw payload data,
buffers and stores it safely, processes it onboard with plugins, and ranks the products for downlink
so the most valuable data reaches the ground first.

The MVP shows one complete chain for a reference payload, X-band **SAR** plus a **7-band multispectral
imager (MSI)**, running on real flight-class edge hardware (an **NVIDIA Jetson Orin NX 16GB**). Every
external part (sensors, FPGA, flight computer, radio link, ground station) is simulated behind the
same interface the real hardware will use.

> **Status:** Milestones M0–M5 are done (M5, pipeline runtime and plugins, is awaiting review).
> Next is M6: downlink, space link, ground gateway and the ACK loop. See [Roadmap](#roadmap) and
> [`docs/gates/`](docs/gates/).

---

## Test platform: Jetson Orin NX 16GB

![Jetson Orin NX 16GB in a Seeed Studio enclosure, lid off, on the bench as the OrbitEdge target](docs/images/jetson-orin-nx-testbed.jpg)

*The OrbitEdge target: a Jetson Orin NX 16GB on a Seeed Studio carrier board and enclosure (lid off),
networked to the dev laptop over Ethernet.*

The Jetson plays the satellite's **payload computer**. Everything that would fly runs on it
natively under systemd. Everything that wouldn't fly is simulated.

| | On the Jetson (real) | Simulated (`oe-sim-*`) |
|---|---|---|
| **Compute** | Orin NX CPU and GPU (CUDA via CuPy, optional), 16 GB RAM | — |
| **Storage** | NVMe SSD; the product store lives on its own 8 GiB loopback ext4 image | — |
| **OS / power** | JetPack (L4T) Linux, filesystem, real power-cut behaviour | — |
| **Payload** | — | SAR and MSI sensors, payload FPGA and PCIe DMA (`oe-sim-fpga`) |
| **Bus** | — | Flight computer: mission time, orbit, attitude, commands, contact plan (`oe-sim-fc`) |
| **Comms** | — | Radio and space link: rate-limited, lossy, open only during passes (`oe-sim-link`) |
| **Ground** | — | Ground gateway and mission console (run on the laptop) |

**Why real hardware matters:** the claims OrbitEdge makes are about real disks, real power and real
throughput. "No acknowledged product is ever lost", "commit is atomic across a power cut" and "the
sensors never wait on storage" all depend on that. So the MVP finishes with benchmarks and **20
physical power pulls during ingest** on this board, each followed by a clean consistency check.

Supported software lines: **JetPack 6.2.x** (L4T 36, Ubuntu 22.04) and **JetPack 7.2.x** (L4T 39,
Ubuntu 24.04). The probed target details are recorded in [`docs/target.md`](docs/target.md).

---

## What it does

```
 mock sensors ─► mock payload FPGA ─► adapters ─► product store ─► plugins ─► downlink planner
  (SAR, MSI)      (shm DMA rings)     (C++)       (oe-stored)     (Python)       (oe-downlink)
                                                                                     │
         onboard eviction ◄── ACK over uplink ◄── ground gateway ◄── mock space link ◄┘
```

Demo story (on accelerated mission time, one orbit in a few minutes):

1. **Cloudy MSI scene** is acquired, screened and **rejected**. Its raw data is marked for early eviction.
2. **Clear MSI scene** is accepted: L1 product and RGB preview.
3. **SAR maritime scene**: onboard quick-look focusing plus ship detection produce a **ship alert** at
   the highest priority.
4. **Ground pass opens.** The alert goes down first and reaches the ground within seconds, verified.
5. **Link drops mid-pass.** Transfer resumes at the next pass from the chunk bitmap, with no full resend.
6. **ACKs return** and products move `ACKED → EVICTABLE → DELETED`, freeing storage.
7. **Faults are injected:** kill the store mid-acquisition, fill storage through Amber, Red and Black,
   and pull the Jetson's power.

## Design principles

- **One writer.** Only `oe-stored` writes to the store. Everything else goes through its API.
- **The fast path never waits.** Sensor data is dropped only at the FPGA, as whole counted blocks.
- **Atomic, verifiable commits.** After a crash, a product is either fully committed (SHA-256 plus an
  Ed25519-signed manifest) or absent.
- **Manifests are the truth.** The SQLite index is a cache that can be rebuilt from manifests and the journal.
- **Nothing is deleted before a ground ACK** unless a signed policy rule or an authenticated command
  allows it, and every deletion is journaled.
- **Mechanism in code, values in signed policy or config.**

## Architecture

| Layer | Components | Language |
|---|---|---|
| Data plane | `oe-sim-fpga` (scene replay into shm rings), `oe-adapter-sar/msi`, `oe-stored` | C++20 |
| Processing | `oe-pipeline` + plugins: `msi_l1`, `cloud_screen`, `sar_quicklook`, `ship_detect`, `prioritiser`, `live_stats` | Python |
| Operations | `oe-downlink`, `oe-supervisor`, `oe-sim-fc`, `oe-sim-link` | Python |
| Ground | `oe-ground-gw`, `oe-console` (FastAPI dashboard with fault buttons) | Python |

IPC: POSIX shared-memory rings for sensor data, Unix `SOCK_SEQPACKET` sockets with CBOR and fd passing
for the store API (zero-copy), and UDP for the flight computer, link and housekeeping.

The full specification, including the frozen contracts, is in [`docs/MVP_BRIEF.md`](docs/MVP_BRIEF.md).

---

## Roadmap

| Milestone | Scope | Status |
|---|---|---|
| M0 | Skeleton, dev container, CI, supervisor, heartbeating services | ✅ Accepted |
| M1 | Contracts as code (C++ ↔ Python), deterministic synthetic scenes | ✅ Accepted |
| M2 | Sim FPGA, DMA rings, adapters, FC time and ancillary data | ✅ Accepted: 0 drops at full rate (~76 MB/s) |
| M3 | Product store: L0 writer, journal, commit, recovery, API | ✅ Accepted: 200× `kill -9` with 0 acked loss |
| M4 | Lifecycle, retention, storage pressure, signed policy | ✅ Done: Green → Amber → Red → Black fill gate |
| M5 | Pipeline runtime and the six plugins (GPU shim) | ✅ Done, in review: every §8 acceptance number met |
| M6 | Downlink, space link, ground gateway, ACK loop | ⏭ Next |
| M7 | Supervisor modes, mission console, hands-off demo | Planned |
| M8 | **Jetson deployment**: systemd, benchmarks, 20 power pulls | Planned |
| M9 | Demo polish, under 15 minutes from cold start | Planned |

Dev results so far (x86-64 container; Jetson numbers come at M8):

| Measure | Result |
|---|---|
| L0 sustained write rate | ~261 MiB/s (3.5× the 73.4 MiB/s needed at full sensor rate) |
| Store recovery after `kill -9` | median 81 ms, max 251 ms over 200 runs |
| Crash consistency | 200/200 randomised kill points: 0 acked products lost, `fsck` clean every time |
| SAR quick-look | 12/12 targets focused at 0 px; ~4.2 s per scene on CPU (NumPy) |
| Ship detection | recall 12/12, 0 false alarms; 0 detections on the empty-sea scene |
| Cloud screening | cloud fraction 0.830 vs 0.850 truth (cloudy), 0.092 vs 0.100 (clear) |

---

## Quick start

### Dev container (recommended)

Needs Docker (Docker Desktop with WSL2 on Windows). The container's Ubuntu version matches the Jetson's.

```bash
make dev-up                        # Ubuntu 22.04 image (JetPack 6 line)
UBUNTU_VERSION=24.04 make dev-up   # Ubuntu 24.04 image (JetPack 7 line)
make dev-down

docker compose -f docker/compose.dev.yml run --rm onboard bash -lc "make build && make test"
```

### Native Ubuntu / WSL2

```bash
make bootstrap     # deps + .venv (idempotent)
make build         # C++ (CMake/Ninja -> build/bin) + Python package
make test          # unit + integration
make test-plugins  # plugin acceptance on a real chain run (needs make scenes)
make scenes        # deterministic synthetic SAR/MSI scenes -> scenes/
make test-faults   # crash/kill suites
make fsck          # offline store consistency check
make bench         # ingest benchmark
```

### Python-only checks (any host, Windows included)

```bash
python -m pip install cbor2 pyyaml pytest
python -m pytest tests/unit tests/integration   # shm/UDS chain tests skip off Linux
```

### On the Jetson (M8)

Native install under systemd with the loopback store image. See
[`deploy/jetson/`](deploy/jetson/README.md). Run `scripts/detect-target.sh` first to record the
JetPack line.

---

## Repository layout

```
contracts/include/oe/   frozen C contracts (DMA ring, block/frame headers, ids, API ops)
cpp/                    data plane: common, sim_fpga, adapters, stored, contracts_tool
py/orbitedge/           SDK, pipeline, downlink, supervisor, sims (fc, link), ground, tools
plugins/                onboard processing plugins (M5)
config/                 service configs, pipelines, signed policy, scenarios
deploy/jetson/          Jetson install, store setup, systemd units (M8)
docs/                   MVP brief, gate reports, ADRs, event codes, target, benchmarks
tests/                  unit, integration, faults, plugins, e2e
```

