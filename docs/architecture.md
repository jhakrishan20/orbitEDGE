# OrbitEdge architecture

How the system is put together: the software stack, the operating system, the processes, the
data chain from sensor to ground and back, and where each piece runs. The normative spec is the
project brief (kept private; the contracts it freezes are in [interface_contract.md](interface_contract.md)). This page is
the map. Status as of M9.

**Contents**
1. [At a glance](#1-at-a-glance)
2. [The system in one picture](#2-the-system-in-one-picture)
3. [Software stack](#3-software-stack)
4. [Operating system: Linux, and a custom Yocto distro for flight](#4-operating-system-linux-and-a-custom-yocto-distro-for-flight)
5. [Processes](#5-processes)
6. [Data chain, end to end](#6-data-chain-end-to-end)
7. [Transports and protocols](#7-transports-and-protocols)
8. [The product store](#8-the-product-store)
9. [Time](#9-time)
10. [Security and trust](#10-security-and-trust)
11. [Deployment](#11-deployment)
12. [Observability](#12-observability)
13. [Where to read more](#13-where-to-read-more)

---

## 1. At a glance

- **What it is:** the onboard software platform for a satellite payload computer (SAR and a
  7-band multispectral imager), proven on a Jetson AGX Orin 64GB with every external part simulated.
- **What runs it:** Linux. The MVP runs on NVIDIA JetPack (Ubuntu-based). The flight target is
  a **custom Yocto Linux distro** built for the payload computer (§4).
- **How it is split:** a C++20 data plane (sensor adapters, the product store) and Python
  services and plugins (processing, downlink, supervision, ground).
- **How data flows:** sensor → shared-memory rings → adapters → store → processing plugins →
  prioritised downlink → ground verification → ACK → eviction onboard.
- **Three rules shape everything** (BRIEF §4):
  - **One writer.** Only `oe-stored` writes the store.
  - **The fast path never waits.** Sensor data is dropped only at the FPGA, as whole blocks,
    and counted.
  - **Nothing is deleted without authority:** a ground ACK, a signed policy rule or an
    authenticated command.

---

## 2. The system in one picture

```
 ┌─────────────────────────── ONBOARD (Jetson AGX Orin) ──────────────────────────┐
 │                                                                                │
 │  scenes ─► oe-sim-fpga ══shm rings══► oe-adapter-sar ─┬─► oe-stored ◄──────┐   │
 │            (sim FPGA)                 oe-adapter-msi ─┘   (product store)  │   │
 │                                            │                  ▲  │       │   │
 │                                            └─► live plugins   │  │events │   │
 │                                                (live_stats)   │  ▼       │   │
 │                                                          oe-pipeline     │   │
 │                                                          └─► plugins ────┘   │
 │                                                                  │           │
 │  oe-sim-fc ── TIME / ACQ_CMD / CONTACT_PLAN ──► all              ▼           │
 │  (sim flight computer)                                      oe-downlink      │
 │       ▲  relay  ◄──────────────── chunks ─────────────────────┘   ▲          │
 │       │                                                           │ TC (ACK, │
 │       │                                                           │ NAK, …)  │
 └───────┼───────────────────────────────────────────────────────────┼──────────┘
         │ downlink datagrams                         uplink TCs      │
         ▼                                                            │
   ┌──────────────┐                                                  │
   │ oe-sim-link  │  pass windows, rate cap, loss %, uplink latency, cut
   │ (sim radio)  │
   └──────┬───────┘
          ▼
 ┌──────── GROUND (laptop) ─────────┐
 │ oe-ground-gw ─► catalogue/       │   verify SHA-256 + Ed25519, then ACK or NAK
 │ oe-console ◄─ HK_FRAME, GW_EVENT │   map, store, passes, alerts, fault buttons
 └──────────────────────────────────┘
```

---

## 3. Software stack

```
 ┌──────────────────────────────────────────────────────────────────────────────┐
 │ Mission logic   plugins (msi_l1, cloud_screen, sar_quicklook, ship_detect,   │  Python
 │                 prioritiser, live_stats) · pass planner · ground catalogue   │
 ├──────────────────────────────────────────────────────────────────────────────┤
 │ Services        oe-pipeline · oe-downlink · oe-supervisor · oe-ground-gw     │  Python
 │                 oe-stored · oe-adapter-{sar,msi}                             │  C++20
 ├──────────────────────────────────────────────────────────────────────────────┤
 │ Platform libs   SDK (plugin ctx, OEA1 arrays, L0 reader, BAQ4, GPU shim)     │  Python
 │                 common (config, log, HK, service loop, FC time, HMAC, CRC)   │  C++ + Py
 │                 store client · chunk protocol                                │
 ├──────────────────────────────────────────────────────────────────────────────┤
 │ Contracts       ring.h · block.h · frame.h · ids.h · api_ops.h (frozen §6)   │  C + Py
 │                 + Python mirrors, round-trip tested                          │  mirrors
 ├──────────────────────────────────────────────────────────────────────────────┤
 │ Encodings       CBOR (all messages, manifests, journal) · Ed25519 · SHA-256  │
 │                 · CRC32C · OEA1 (arrays) · PNG (previews)                    │
 ├──────────────────────────────────────────────────────────────────────────────┤
 │ Storage         journal (WAL) · objects/ · manifests/ · L0 segments ·        │
 │                 SQLite index.db (rebuildable cache) · ext4 loopback image    │
 ├──────────────────────────────────────────────────────────────────────────────┤
 │ OS / runtime    Linux: JetPack 6.2 / 7.2 (MVP) → custom Yocto distro (flight)│
 │                 POSIX shm · Unix sockets · UDP · systemd · Docker (dev)      │
 ├──────────────────────────────────────────────────────────────────────────────┤
 │ Hardware        Jetson AGX Orin 64GB: CPU, GPU (CuPy optional), eMMC         │
 └──────────────────────────────────────────────────────────────────────────────┘
```

**Libraries**

| Language | Libraries |
|---|---|
| C++ | libsodium (SHA-256, Ed25519), nlohmann::json (CBOR), SQLite, GoogleTest. CRC32C is our own (slicing-by-8, ARMv8 instructions on the Jetson) |
| Python | numpy, cbor2, pynacl, pyyaml, pillow, fastapi and uvicorn (console); pytest, hypothesis, ruff and mypy for development |

Nothing outside BRIEF §10.

---

## 4. Operating system: Linux, and a custom Yocto distro for flight

OrbitEdge is **Linux software**. It uses only standard Linux kernel and POSIX interfaces, so the
same code runs in the dev container, on the Jetson today, and on a purpose-built flight image.

### Where it runs

| Stage | OS | Status |
|---|---|---|
| **Dev** | Ubuntu 22.04 or 24.04 in the Docker dev container (x86-64) | In use. Matches the Jetson's JetPack line |
| **MVP target** | NVIDIA **JetPack 6.2** (Ubuntu 22.04, L4T R36) or **7.2** (Ubuntu 24.04), aarch64, systemd | In use. Installed by `deploy/jetson/install.sh` |
| **Flight** | A **custom Yocto Linux distro** for the payload computer | Planned. Not built in the MVP |

### Why a custom Yocto distro for flight

JetPack is a full desktop-class Ubuntu: right for development, too large and too changeable for
orbit. A Yocto build (for the Jetson, on NVIDIA's `meta-tegra` BSP layer) produces an image
that contains only what OrbitEdge needs.

| Need in orbit | What the Yocto image gives |
|---|---|
| Small, known contents | Only the kernel, drivers, CUDA runtime and the libraries in §3. No desktop, no package manager |
| Reproducible builds | Every package pinned and built from source, so an image can be rebuilt bit-for-bit |
| Safe updates | Read-only root filesystem with A/B partitions: a bad update falls back to the last good image |
| Trust | A signed image and secure boot; a smaller attack surface |
| Long support | The team controls kernel and library versions instead of following Ubuntu releases |

### What OrbitEdge needs from the OS

These are the only OS features the software relies on. Any Linux that provides them, JetPack
or Yocto, runs it unchanged.

| Feature | Used for |
|---|---|
| POSIX shared memory (`/dev/shm`) | The sensor DMA rings |
| Unix sockets: `SOCK_SEQPACKET`, fd passing (`SCM_RIGHTS`), `SO_PEERCRED` | The store API, one socket per role |
| `O_DIRECT`, `sync_file_range`, `fsync`, `statvfs` | L0 writes, commit durability, store capacity |
| ext4 on a loop device (or a dedicated partition) | The product store |
| `setrlimit` (`RLIMIT_AS`), subprocesses | Sandboxed plugin steps |
| UDP sockets | FC, HK and space-link traffic |
| systemd | Starting services, `oe-store-fsck` before mount, restart on failure |
| CUDA (optional) | GPU quicklook via CuPy |

**Moving to the Yocto image means** packaging, not porting:
- write recipes for the C++ services and the Python package and its dependencies;
- reuse the systemd units and the account and store setup from `deploy/jetson/`;
- put the store on its own partition instead of a loopback image.

---

## 5. Processes

| Process | Lang | Runs on | Role | Real counterpart |
|---|---|---|---|---|
| `oe-sim-fpga` | C++ | Jetson | Replays scenes as sensor blocks into shm DMA rings | Payload FPGA + PCIe DMA |
| `oe-adapter-sar` / `-msi` | C++ | Jetson | Read rings, check CRC / seq gaps, build L0 frames, feed the store and live subscribers | Same |
| `oe-stored` | C++ | Jetson | The only writer: L0 segments, commit, journal, index, lifecycle, pressure, GC, API | Same |
| `oe-pipeline` | Python | Jetson | Runs the DAGs on `committed` events; each step is a sandboxed subprocess | Same |
| plugins | Python | Jetson | Processing; they only *request* tags and priorities | Same |
| `oe-downlink` | Python | Jetson | Pass planner, paced chunking, bitmap resume, ACK/NAK, ack timeout, TC bridge | Same |
| `oe-supervisor` | Python | Jetson | Launches and watches services (restart back-off, heartbeat watch, give-up → SAFE), mode manager (MODE to the FC), FC bridge (orbit/attitude → `anc.*`) | Same |
| `oe-sim-fc` | Python | Jetson | Mission clock, orbit/attitude, ACQ_CMD, contact plan, HK sink, space-link relay | Flight computer |
| `oe-sim-link` | Python | Laptop or Jetson | Pass windows, rate cap, loss, uplink latency, cut | Radio + RF link |
| `oe-ground-gw` | Python | Laptop | Reassembly, verification, catalogue, ACK/NAK | Ground station gateway |
| `oe-console` | Python | Laptop | FastAPI + SSE dashboard: map, store, rings, passes, alerts, catalogue, story strip, fault buttons | Mission ops console |
| `oe-sim-fill` / `oe-demo` | Python | Jetson / either | Storage-fill fault injector; the §2 scenario runner (`make demo`) | Test tools |

Simulated parts are named `sim` / `oe-sim-*` and sit behind the same interfaces as the real
parts (BRIEF §0 rule 3).

---

## 6. Data chain, end to end

**In short:**

```
acquire → store → process → prioritise → downlink → ground verifies → ACK → evict onboard
```

### 6.1 Acquire → store

```
oe-sim-fc ──ACQ_CMD {acq_id, mode, scene, start, end}──► fpga, adapters, store, supervisor
    │  (clock drops to 1x for the acquisition)
    ▼
oe-sim-fpga ── 72 B block header + payload ──► shm ring (C1)    ── full ring? drop whole block,
                                                                    count it (I8)
    ▼
oe-adapter-* ── reads slot, checks CRC32C + seq ──► 88 B frame header (C2)
    ├─► oe-stored: append_frame (ring fd passed once, then offsets → zero copy)
    └─► live subscribers (frame refs, deadline; slow → revoked, never stalls)
    ▼
oe-stored ── L0 segment (aligned, O_DIRECT where possible) + .idx per frame
         ── end of acquisition → seal: fsync, SHA-256, signed manifest, journal COMMIT
         ── event: committed {product_id, type, acq_id}
```

### 6.2 Process → prioritise

```
committed sar.l0.echo ──► sar_chain: sar_quicklook → ship_detect → prioritiser
committed msi.l0.lines ──► msi_chain: msi_l1 → cloud_screen → prioritiser

each step (subprocess, timeout, RLIMIT_AS, GPU semaphore):
   begin_product → write to staging fd → commit(sha256) → store verifies + signs manifest
   failure → LOG product (log.pipeline.step_failed), later steps skipped

requests applied by oe-pipeline (plugins never call lifecycle ops):
   cloud_screen  → tag_acquisition(rejected_scene)
   prioritiser   → set_priority = class base + 50 × score + age  (× 0.1 if rejected)
```

**Outputs per scene:** `sar.l1.quicklook`, `det.ships`, `alert.ship` (R0, with chips),
`msi.l1.toa`, `msi.l1.rgb_preview`, `mask.cloud`. The full list of stored types is in
[storage.md](storage.md) §2.

### 6.3 Downlink → ground → ACK → evict

How each pass is budgeted, ordered and paced is in [downlink.md](downlink.md).

```
CONTACT_PLAN {pass_id, aos, los, rate, uplink_latency}  (from oe-sim-fc)
    ▼
AOS ── oe-downlink plans: R0 (alerts first) → manifests of the rest → data by priority,
       packed into rate × (los − aos) × 0.9;  STORED → QUEUED
    ▼
send, paced at the pass rate, only while LINK_STATUS says up:
   MANIFEST → CHUNK × n (60 KiB, CRC32C) → EOF (sha256)      QUEUED → TRANSMITTING → TRANSMITTED
   path: oe-downlink → FC relay → oe-sim-link → oe-ground-gw
    ▼
oe-ground-gw:
   chunks missing?  → NAK {missing ranges}  → onboard re-sends only those (next in queue)
   all present      → SHA-256 + Ed25519 manifest check → catalogue/<acq>/<pid>/ + item.json
                      + preview → ACK {sha256}
    ▼ uplink: gw → link (latency) → FC → TC {tc} → oe-downlink TC bridge (HMAC check)
oe-stored: set_state ACKED (hash must match) → retention rule → EVICTABLE → GC → DELETED
           (R0 stays ACKED; acked L1 can release its raw L0: raw_optional_after_l1_ack)
```

**When things go wrong**

| Event | What happens |
|---|---|
| LOS mid-transfer | TRANSMITTING → QUEUED; the next pass resumes from the saved chunk bitmap |
| Chunks lost | The ground NAKs the missing ranges; only those are re-sent |
| No ACK within `ack_timeout_passes` | Probe (MANIFEST + EOF); after `max_retries` the product is flagged and kept |

---

## 7. Transports and protocols

| Hop | Transport | Payload | Why this transport |
|---|---|---|---|
| FPGA → adapters | POSIX shared-memory ring (C1) | 72 B block header + sensor payload | Zero-copy at ~76 MB/s; producer never blocks |
| adapters / plugins / pipeline / downlink ↔ store | Unix socket `SOCK_SEQPACKET`, fd passing (`SCM_RIGHTS`) | CBOR request/response, event stream | Reliable, ordered, one socket per role (file permissions), hands over files instead of copying |
| adapters → live plugins | Unix socket (§6.3 subscriber protocol) | frame refs + deadline | Same box; revocation keeps the fast path free |
| FC ↔ onboard services, HK | UDP | CBOR (`TIME`, `ACQ_CMD`, `CONTACT_PLAN`, `TC`, `LINK_STATUS`, HK…) | In flight the FC is a separate computer; fire-and-forget telemetry |
| downlink → FC → link → ground, and back | UDP | CBOR chunk protocol (§6.10) | Stands in for the radio; crosses the LAN in the two-box demo |

**Protocol layers on the space link** (see also ADR 0003 and ADR 0004)

| Layer | OrbitEdge today (sim) | In flight |
|---|---|---|
| File / application | Chunk protocol: MANIFEST / CHUNK / EOF, ACK / NAK, bitmap resume, ack timeout | Same logic, or CFDP |
| Encoding | CBOR | Mission packet layouts |
| Transport + network | UDP / IP (a stand-in pipe) | CCSDS Space Packets |
| Link + physical | `oe-sim-link` imitates the behaviour (windows, rate, loss, cuts) | CCSDS TM/TC frames, error correction, the radio |

CCSDS framing and full CFDP are out of MVP scope (BRIEF §14). The chunk layer is designed so
that the link underneath can be swapped.

---

## 8. The product store

The full description (what is stored, layout, SQLite, CRUD, recovery, sizing) is in
[storage.md](storage.md). The essentials:

**Layout** (`/srv/orbitedge/store`, a loopback ext4 image on the Jetson)
```
journal/wal-<n>.log        [len][crc32c][cbor record]   ← the truth (with manifests)
manifests/<acq>/<pid>.cbor signed (Ed25519) canonical CBOR
objects/<level>/<acq>/<pid>.bin
segments/<acq>/<stream>/seg-<n>.bin + .idx             L0
index/index.db             SQLite (WAL, synchronous=FULL), rebuildable cache
staging/                   wiped at boot
reserve/reserve.bin        released only at Black, for R0 + journal
state/boot_count, state/policy.cbor
```

**Commit order** (the commit point is the journal fsync)
1. Write the data to staging and fsync it.
2. Check the SHA-256 against the producer's claim.
3. Write and sign the manifest, then fsync it.
4. Rename both into place and fsync the parent directories.
5. Append `COMMIT` to the journal and fsync it. **This is the commit point.**
6. Update the index.
7. Publish the `committed` event.

**Lifecycle**
```
STAGING → STORED → QUEUED → TRANSMITTING → TRANSMITTED → ACKED → EVICTABLE → DELETED
                     ▲            │               │                  ▲
                     └── LOS ─────┘   NAK / timeout┘    policy rule ─┘ (DROPPED, journaled)
                                                         QUARANTINED (hash/manifest failure)
```

**Retention classes** (values from the signed policy)

| Class | Contents | Under pressure |
|---|---|---|
| R0 | DERIVED, LOG (alerts, detections, masks) | Never evicted |
| R1 | L1, FUSED | Only at Red, and only if the policy allows |
| R2 | L0 raw | Rejected scenes first, then lowest priority at Red |
| R3 | ANC, CAL | Follows its dependents |
| R4 | Scratch | First to go (Amber) |

**Pressure levels**

| Level | Fill | Effect |
|---|---|---|
| Green | < 70% | Normal |
| Amber | 70–85% | Policy eviction starts (R4, rejected scenes) |
| Red | 85–95% | Unacked R2 evicted by priority; the FC is told to stop L0 acquisitions |
| Black | > 95% | Only R0 is written; the FC refuses acquisitions |

**Invariants**, checked offline by `make fsck` (I1–I7) and by the fault suites

| Invariant | Checks that |
|---|---|
| I1 | every COMMIT verifies |
| I2 | there are no orphans |
| I3 | the index can be rebuilt |
| I4 | the L0 index matches its blocks |
| I5 | product ids are unique |
| I6 | every deletion has its evidence |
| I7 | `requires` parents are present |
| I8 | ring producers never block |

---

## 9. Time

- **Mission time comes from `oe-sim-fc` only.** It is broadcast in `TIME` with an explicit
  `rate`, and every process extrapolates it locally.
- **Wall time** is used only for timeouts and logs.
- **Clock rate:** 20× outside acquisitions and 1× during them, so sensor streams stay
  realistic.
- **Which clock for what:** pass budgets, pacing and windows are in mission time. Uplink
  latency is in wall time (a physical delay).

---

## 10. Security and trust

| What | Mechanism | Key (dev) |
|---|---|---|
| Product authenticity | Ed25519 signature on every manifest; verified by `fsck` and by the ground | `keys/dev/onboard_ed25519` (store), `.pub` to the ground |
| Mission policy | Ed25519-signed policy bundle; unsigned or wrongly signed policies are rejected | `keys/dev/policy_ed25519` |
| Telecommands (ACK, NAK, PIN, DELETE, POLICY) | HMAC-SHA256 over canonical CBOR | `keys/dev/cmd_hmac.key` (shared) |
| Store access | One Unix socket per role, with file permissions (`SO_PEERCRED` in production) | — |
| Data integrity | SHA-256 per product, CRC32C per block, frame and chunk | — |
| OS image (flight) | Signed Yocto image, secure boot, read-only root (§4) | Planned |

**Known gaps**
- Dev keys are generated on first use, are gitignored, and stand in for flight key
  management.
- There is no TC anti-replay counter yet (M6 known gap).

---

## 11. Deployment

| Setup | Where it runs | How |
|---|---|---|
| **Dev (one box)** | Docker dev container (Ubuntu 22.04 or 24.04, the same as the Jetson's JetPack line) | Every service talks over `127.0.0.1`; `oe-supervisor` launches them all |
| **Demo (two boxes, M7–M9)** | Jetson (native, systemd, `orbitedge.target`) + laptop | Only satellite ↔ ground traffic crosses the LAN, through the link simulator |
| **Flight** | Custom Yocto image on the payload computer (§4) | Planned |

```
 Jetson AGX Orin (native, systemd, orbitedge.target)       Laptop
 ┌───────────────────────────────────────────┐   LAN    ┌──────────────────────────┐
 │ oe-sim-fpga · adapters · oe-stored        │◄────────►│ oe-sim-link (recommended)│
 │ oe-pipeline · plugins · oe-downlink       │  UDP     │ oe-ground-gw             │
 │ oe-supervisor · oe-sim-fc                 │          │ oe-console               │
 │ store: /srv/orbitedge/store (ext4 image)  │          │ ground_data/catalogue    │
 └───────────────────────────────────────────┘          └──────────────────────────┘
```

**Moving to two boxes means:**
- endpoint IPs in `config/services/common.yaml`;
- listening sockets bound to the LAN interface;
- split onboard and ground service sets;
- the onboard public key and the HMAC key copied to the laptop;
- larger UDP buffers on the Jetson (`net.core.rmem_max`).

**Config:** `config/services/common.yaml` is merged under `config/services/<name>.yaml`, with
`dev` / `jetson` profiles, and handed to each service as `OE_CONFIG_JSON`. Pipelines are in
`config/pipelines/`, the policy in `config/policy/`, scenarios in `config/scenario/`.

---

## 12. Observability

| Channel | What it carries |
|---|---|
| **Logs** | Structured JSON lines on stdout (journald on the Jetson), with stable event codes ([event-codes.md](event-codes.md)) |
| **HK (1 Hz)** | Every process to the FC sink: store (fill, classes, pressure, evictions), rings (fill, drops, gaps), pipeline (runs, failures, latency), downlink (pass, bytes, queue, ack status), link (drops by reason) |
| **HK over the link (M7)** | During a pass the FC sends one `HK_FRAME` a second down the space link (`hk_reserve_bytes_per_s`). The console labels every figure **LINK** (what a real ground segment would see) or **DEBUG** (the dev-only side channel, between passes) |
| **Modes** | SAFE > IMAGING > DOWNLINK > PROCESSING > IDLE, derived by the supervisor. SAFE latches (a critical service gave up, or the operator) and the FC then refuses acquisitions |
| **Offline** | `make fsck` (I1–I7) and the ground catalogue `index.jsonl` |

---

## 13. Where to read more

| Topic | Document |
|---|---|
| Every payload, schema and port in one place | [interface_contract.md](interface_contract.md) |
| Product store: what is stored, layout, SQLite index, CRUD, recovery | [storage.md](storage.md) |
| Data processing: raw data to image, detection plugins, Jetson libraries | [data_processing.md](data_processing.md) |
| Image to inference: preparation, detectable subjects, classes, models, libraries (proposed) | [image_processing.md](image_processing.md) |
| What each milestone built and proved | [gates/](gates/) |
| Deviations and design decisions | [adr/](adr/) |
| Downlink: pass budget, ordering, pacing, loss recovery, compression (planned) | [downlink.md](downlink.md) |
| Memory use on the Jetson: rings, services, plugins, GPU, peak budget | [memory_utilization.md](memory_utilization.md) |
| Faults, failures and recovery, area by area | [fault_handelling.md](fault_handelling.md) |
| Deployment, updates, health monitoring and maintenance; probed Jetson details | [deployment.md](deployment.md) |
