# OrbitEdge MVP — build brief for Claude Code

> **For the human:** put this file in the new repo as `docs/MVP_BRIEF.md`, open Claude Code in the repo root, and say:
> *"Read docs/MVP_BRIEF.md in full. Execute Milestone 0, then stop at its gate and report."*
> Move to each next milestone yourself, after reviewing the gate report.

---

## 0. Your role and working rules (Claude Code)

You are the implementation engineer for the OrbitEdge MVP. The lead architect owns the contracts in §6. You own everything else, within the rules below.

1. **Work one milestone at a time (§11).** At each gate, run the gate checks, write `docs/gates/M<n>.md` (what was built, test output summary, known gaps, deviations), then **stop and wait** for review.
2. **Contracts in §6 are frozen.** If one is wrong or missing something, propose the change in the gate report under "Contract change requests". Don't change it yourself.
3. **Mocks are first-class code, never shortcuts.** Every simulated part (`sim/`) sits behind the same interface the real hardware will use, so it can be swapped out later. Name everything simulated `sim_*` / `oe-sim-*`.
4. **Never fake a result.** No hard-coded detections, no skipped checks that report success, no sleeping instead of waiting for a real event. If something can't work yet, the test fails with a clear `xfail` reason.
5. **Keep onboard code ignorant of ground truth.** Scene ground-truth files are read only by tests and the ground console, never by onboard processes.
6. **Small commits** with conventional messages (`feat(store): …`, `test(sim): …`). Don't add dependencies outside §10 without listing them in the gate report.
7. In Milestone 0, create a short `CLAUDE.md` at the repo root (under 80 lines): build and test commands, repo map, the rules in this section, and a pointer to this brief. Keep it current at every gate.

---

## 1. Context

**OrbitEdge** is a reusable onboard software platform for satellite payload computers. It ingests payload data, buffers and stores it, processes it with plugins, and prepares prioritised products for downlink. The reference payload is a GalaxEye-Drishti-class satellite: X-band SAR plus a 7-band multispectral imager (MSI).

**The MVP proves one end-to-end chain on a real Jetson Orin NX 16GB**, with every external part mocked:

> mock sensors → mock payload FPGA (DMA rings) → adapters → product store → plugins (SAR quick-look, ship detection, MSI L1, cloud screening, prioritisation) → downlink planner → mock space link → ground gateway (verify, catalogue, ACK) → back onboard (eviction)

The MVP also has to show the platform's assurance properties: power-cut safety, bounded buffers, storage-pressure handling, and every product either arriving verified or being explained.

**Mocked, because the hardware isn't available:** SAR and MSI sensors, payload FPGA and PCIe DMA, flight computer (time, orbit, attitude, commands, contact plan), radio and space link, ground station.

**Real:** Jetson Orin NX 16GB, its NVMe, CPU, GPU, Linux, filesystem, power behaviour.

---

## 2. The demo story

The demo runs on accelerated mission time (one orbit in a few minutes). Ground and console run on a laptop; the onboard stack runs on the Jetson; the two talk only through the link simulator over the LAN.

1. **Orbit starts.** The console shows the orbit, an empty store and idle rings.
2. **Acquisition A: MSI, coastal, cloudy (about 85% cloud).** The MSI stream fills the rings, L0 is recorded, `msi_l1` and `cloud_screen` run. The scene is **rejected**: its raw data is marked for early eviction and its priority drops.
3. **Acquisition B: MSI, coastal, clear (about 10% cloud).** Same chain, scene accepted, L1 and RGB preview produced.
4. **Acquisition C: SAR, maritime, 12 ships.** `sar_quicklook` focuses the raw echoes; `ship_detect` finds the ships and produces a **ship alert** (R0, highest priority) with image chips.
5. **Ground pass opens.** The downlink planner sends the alert first, then the manifests, then the clear MSI L1, then the SAR quick-look. The cloudy scene doesn't fit the pass budget. The console shows the ship alert **reaching the ground within seconds of the pass opening**, verified and on the map.
6. **Link drops mid-pass** (fault button). Transfer resumes at the next pass from the chunk bitmap; nothing is resent in full.
7. **ACKs flow back** over the uplink. Products move to `ACKED → EVICTABLE → DELETED` and store usage falls.
8. **Fault injection:** kill `oe-stored` during an acquisition (it restarts inside the ring window with zero drops); fill storage to Amber, Red and Black (policy actions visible); optionally pull the Jetson's power during ingest and show recovery on boot.

---

## 3. Environments

### 3.1 Development

- **Recommended:** a Docker dev container (`docker/Dockerfile.dev`), usable from Linux or from Windows through Docker Desktop with the WSL2 backend. **Alternative:** plain WSL2 Ubuntu following the same `scripts/bootstrap-dev.sh`.
- The dev container's Ubuntu version **must match the Jetson's** (see 3.2). Use `ARG UBUNTU_VERSION=22.04|24.04`.
- x86_64 dev runs everything in CPU mode (`OE_GPU=off`). The code must work unchanged on aarch64.
- Filesystem caveat: `O_DIRECT` may fail on overlayfs, tmpfs, or WSL's 9p mounts. The store detects this at start-up (`EINVAL`) and falls back to buffered writes plus `fdatasync`, logging a warning. Keep the store directory on a Docker volume, not a bind mount from Windows.

### 3.2 Target: Jetson Orin NX 16GB

The hardware is a Jetson Orin NX 16GB with 4× USB 3.2, M.2 Key E and Key M slots, an aluminium case, and JetPack preinstalled on a 128 GB NVMe SSD (the Key M slot is used by the OS disk).

**Detect the JetPack line first** (`scripts/detect-target.sh`) and record the result in `docs/target.md`:

```bash
cat /etc/nv_tegra_release            # L4T release: R36.x = JetPack 6, R39.x = JetPack 7
dpkg-query --show nvidia-jetpack     # JetPack meta-package version
lsb_release -a                       # Ubuntu 22.04 (JP 6.2.x) or 24.04 (JP 7.2.x)
nvcc --version || ls /usr/local/cuda # CUDA version
uname -r; nproc; free -h; df -h /
```

Support both lines: JetPack 6.2.x (L4T 36.x, Ubuntu 22.04, Python 3.10) and JetPack 7.2.x (L4T 39.x, Ubuntu 24.04, Python 3.12). Use only C++20 that builds with GCC 11+, and Python ≥ 3.10.

**Runtime on Jetson: native, under systemd** (not containerised) for the MVP. That's the simplest route to the GPU, the NVMe and honest power-cut tests. Containerising onboard services is a stretch goal.

**Store partition:** the NVMe is also the OS disk, so the store gets its own **loopback ext4 image** to stand in for a separate partition and to reach the pressure levels quickly:

```
/var/lib/orbitedge/store.img  (8 GiB, ext4, created by deploy/jetson/setup-store.sh)
mounted at /srv/orbitedge/store  (noatime; systemd .mount unit; fsck on boot)
```

The store's capacity is `min(statvfs, policy.capacity_bytes)`, so tests can lower the effective capacity without new images.

**GPU:** optional acceleration through CuPy, selected at runtime (`OE_GPU=auto|on|off`). Try the CuPy wheel that matches the Jetson's CUDA major version. If no wheel works, record it in the gate report and stay on NumPy. **Don't block any milestone on the GPU.** TensorRT is out of MVP scope.

**Power mode:** record `nvpmodel -q` in benchmarks. Run benchmarks at the default mode and at MAXN if available.

### 3.3 Rates and time

- **Sensor rates are real-time at `rate_scale = 1.0` on the Jetson** (about 76 MB/s combined with the §7 parameters) and default to `0.25` in dev.
- **Mission time** comes from the sim flight computer (`oe-sim-fc`). It runs at `time_accel` (default 20×) **except during acquisitions, which run at 1×** so the sensor streams stay realistic. Every onboard process takes time only from the FC time service, never from `time.time()` for mission logic. Wall-clock time is used only for timeouts and logs.

---

## 4. Architecture rules (non-negotiable)

These come from the OrbitEdge product store design. Every test in §12 checks one of them.

1. **One writer.** Only `oe-stored` writes to the store directory. Adapters and plugins hand data to it through the API.
2. **The fast path never waits on the store.** Data is dropped only at the (sim) FPGA, as whole blocks, counted. Nothing downstream silently discards an accepted block.
3. **Products are immutable.** A correction is a new product with the old one as parent.
4. **Manifests are the truth.** `index.db` is a cache, rebuildable from `manifests/` plus the journal.
5. **Commit is atomic.** After a crash or power cut, a product is either fully committed and verifiable, or absent.
6. **Nothing is deleted before a ground ACK**, unless a signed policy rule or an authenticated ground command allows it. Every deletion is journaled with its reason.
7. **Mechanism in code, values in config.** Quotas, thresholds, priorities and rates live in the signed mission policy or service configs.
8. **Onboard never reads ground truth.**

---

## 5. System overview

### 5.1 Processes

| Process | Lang | Where | Role | Real counterpart |
|---|---|---|---|---|
| `oe-sim-fpga` | C++ | Jetson | Replays scene files as sensor blocks into shared-memory DMA rings (contract C1) | Payload FPGA + PCIe DMA driver |
| `oe-sim-fc` | Python | Jetson | Mission clock, orbit and attitude, ancillary stream, acquisition commands, contact plan, telecommand routing, HK sink | Flight computer |
| `oe-adapter-sar` | C++ | Jetson | C2 for the SAR stream | Same (real) |
| `oe-adapter-msi` | C++ | Jetson | C2 for the MSI stream | Same (real) |
| `oe-stored` | C++ | Jetson | Product store: L0 writer, commit, journal, index, lifecycle, GC, API | Same (real) |
| `oe-pipeline` | Python | Jetson | Pipeline runtime: loads pipeline DAGs, reacts to store events, runs plugins | Same (real) |
| plugins | Python | Jetson | `msi_l1`, `cloud_screen`, `sar_quicklook`, `ship_detect`, `prioritiser`, `live_stats` | Same (real) |
| `oe-downlink` | Python | Jetson | Pass planner, chunker, transfer with bitmap resume, ACK/NAK handling | Same (real) |
| `oe-supervisor` | Python | Jetson | Starts and watches processes, heartbeats, restart back-off, mode manager | Same (real) |
| `oe-sim-link` | Python | Laptop or Jetson | Space link: rate-limited, lossy, open only during passes; downlink + uplink | Radio + RF link |
| `oe-ground-gw` | Python | Laptop | Reassembly, verification, catalogue, ACK/NAK | Ground gateway |
| `oe-console` | Python | Laptop | Demo dashboard + fault buttons (FastAPI, server-sent events, vanilla JS) | Mission ops console |
| `oe-scenegen` | Python | Dev | Deterministic synthetic scenes + ground truth | — |

Onboard and ground communicate **only** through `oe-sim-link` (UDP). The demo can run on one box (everything on the Jetson) or two (onboard on the Jetson, ground and console on the laptop).

### 5.2 Data flow

```
scenes/*.oescene ──► oe-sim-fpga ──(shm rings, C1)──► oe-adapter-{sar,msi} ──(frame refs, C2)──┬─► oe-stored (L0 writer, C3)
                         ▲                                                                       └─► live plugins (live_stats)
oe-sim-fc ── time, ancillary, ACQ_CMD ──► adapters / oe-stored (ANC products)
oe-stored ──events──► oe-pipeline ──► plugins ──(begin/commit)──► oe-stored
oe-sim-fc ── CONTACT_PLAN ──► oe-downlink ──query/open──► oe-stored
oe-downlink ──chunks──► oe-sim-fc ──► oe-sim-link ──► oe-ground-gw ──ACK/NAK──► oe-sim-link ──► oe-sim-fc ──TC──► oe-stored
all ──HK──► oe-sim-fc ──(downlinked HK frames)──► ground / oe-console
```

---

## 6. Contracts (frozen — change only through a gate-report request)

Each contract has one C++ header in `contracts/include/oe/` and one Python mirror in `py/orbitedge/contracts/`, plus round-trip tests between the two.

### 6.1 C1 — DMA ring (shared memory)

One POSIX shared-memory object per stream: `/oe_ring_<stream>`. This layout is what a real PCIe DMA driver would expose to user space.

```c
// contracts/include/oe/ring.h  (all little-endian, 64-byte aligned fields where noted)
#define OE_RING_MAGIC 0x4F45524E  // "OERN"
typedef struct {
  uint32_t magic, version;          // version = 1
  uint32_t stream_id;               // see 6.3 stream ids
  uint32_t slot_count;              // e.g. 64
  uint64_t slot_size;               // bytes, e.g. 1 MiB
  uint64_t slots_offset;            // offset of slot[0] from start of shm
  // free list: consumer posts free slot indices; producer (FPGA) takes them
  alignas(64) _Atomic uint64_t free_head;   // written by consumer
  alignas(64) _Atomic uint64_t free_tail;   // written by producer
  uint32_t free_q[OE_MAX_SLOTS];
  // completion queue: producer posts filled slots; consumer takes them
  alignas(64) _Atomic uint64_t cq_head;     // written by producer
  alignas(64) _Atomic uint64_t cq_tail;     // written by consumer
  struct { uint32_t slot, length, status, reserved; } cq[OE_MAX_SLOTS];
  // producer counters (monotonic)
  alignas(64) _Atomic uint64_t blocks_produced, blocks_dropped, bytes_produced;
  _Atomic uint64_t producer_heartbeat_ns;
} oe_ring_ctrl_t;
```

Rules:
- The producer writes **only** slots it has taken from the free list. It never overwrites a slot that hasn't been returned.
- **No free slot → drop the whole block** and increment `blocks_dropped`. The next block's header carries `drops_since_last`. The producer never blocks the "sensor".
- The consumer (adapter) returns a slot to the free list only when **every holder** has released it (refcount kept by the adapter).
- Notification: the consumer polls `cq_head` with a bounded sleep (≤ 1 ms). An eventfd is a stretch goal.
- Ring sizing default: ≥ 8 s of the stream's peak rate at `rate_scale`. Config: `rings.<stream>.slot_count`, `slot_size`.

### 6.2 C1 — block header (first bytes of every slot)

```c
typedef struct {
  uint32_t magic;            // 0x4F45424B "OEBK"
  uint16_t version;          // 1
  uint16_t stream_id;
  uint64_t seq;              // source sequence counter, +1 per block produced (dropped blocks consume a seq)
  uint64_t fpga_time_ns;     // FPGA time tag (sim: FC mission time + configurable offset/drift)
  uint32_t payload_len;      // bytes after this header
  uint32_t drops_since_last;
  uint16_t kind;             // 1=SAR_ECHO 2=SAR_CAL 3=SAR_NOISE 4=MSI_LINES
  uint16_t flags;            // bit0 = end_of_acquisition
  uint32_t lines;            // echo lines (SAR) or image lines (MSI) in this block
  uint32_t samples_or_px;    // range samples (SAR) or pixels per line (MSI)
  uint32_t bands;            // MSI: 7, SAR: 1
  uint32_t first_line_index; // index within the acquisition
  uint32_t crc32c;           // CRC32C of payload
  uint8_t  reserved[16];
} oe_block_hdr_t;            // 72 bytes; static_assert the size  (was "80": CR-1, accepted at M1)
```

### 6.3 C2 — frame header (adapter output)

```c
typedef struct {
  uint32_t stream_id;        // 1=sar0 2=msi0 (sensor); 10=sar0_cal 11=sar0_noise (split by adapter)
  uint8_t  kind;             // SAR_ECHO_BLOCK | SAR_CAL | SAR_NOISE | MSI_LINE_BLOCK
  uint8_t  sample_fmt;       // 1=BAQ4 (SAR) 2=U12_IN_U16 (MSI)
  uint16_t reserved;
  uint64_t t_start_ns, t_end_ns;   // common time base (FC mission time), after offset/drift correction
  uint64_t seq_first, seq_last;
  uint32_t dims[3];          // SAR: samples, lines, 1   MSI: px, lines, bands
  uint64_t acq_id;
  uint32_t quality_flags;    // bit0 gap_before, bit1 crc_error, bit2 orphan, bit3 truncated
  uint32_t payload_bytes;
  uint32_t ring_slot;        // for refcount release
  uint64_t time_base_version;
} oe_frame_hdr_t;
```

Adapter duties, per block (C2): verify CRC (failed blocks are kept and flagged `crc_error`); check `seq` (a gap sets `gap_before` and logs an event, and blocks are never stitched over it); map `fpga_time_ns` to mission time using the offset/drift estimate from the FC time service; route CAL/NOISE blocks to their own stream ids; attach the active `acq_id` (a block outside any acquisition is flagged `orphan` and kept for one orbit); publish the frame to the L0 writer and to live subscribers. A live subscriber holding a frame past `frame_deadline_ms` (default 2000) has its reference revoked, and the event is logged.

**Live-subscriber protocol** (accepted at M2): each adapter listens on `run_dir/adapter-<stream>.sock` (UDS `SOCK_SEQPACKET`, one CBOR map per packet). On connect the adapter sends `{t: HELLO, stream, slot_count, slot_size, map_size, frame_deadline_ms}` with a **read-only** ring shm fd (`SCM_RIGHTS`). Per frame: `{t: FRAME, frame: <C2 header bytes>, offset, len, seq}` (payload at `offset` in the ring mapping). The subscriber answers `{t: RELEASE, ring_slot, seq}` when done; past `frame_deadline_ms` the adapter sends `{t: REVOKED, ring_slot, seq}`, drops the reference and logs `OE-ADPT-REVOKE` (a late RELEASE is ignored). A subscriber whose socket is full misses that frame (counted); the adapter never waits.

### 6.4 Store API

- **Transport:** Unix domain sockets, `SOCK_SEQPACKET`, one socket per role: `/run/orbitedge/stored-<role>.sock`, with filesystem permissions limiting which unix group can connect. Roles: `adapter`, `plugin`, `pipeline`, `downlink`, `ground_cmd`, `supervisor`, `console_ro`. (Production will use `SO_PEERCRED`; record that as a TODO.)
- **Encoding:** one CBOR map per message. Request `{op, req_id, ...}`, response `{req_id, ok, err?, ...}`. File descriptors are passed with `SCM_RIGHTS`.
- **Errors:** `E_PERM`, `E_NOENT`, `E_EXISTS`, `E_HASH`, `E_NOSPACE` (pressure Black or class quota), `E_STATE` (illegal transition), `E_POLICY`, `E_INTERNAL`.

| op | Roles | Request → Response |
|---|---|---|
| `open_segment` | adapter | `{stream_id, acq_id}` → `{segment_id}` |
| `append_frame` | adapter | `{segment_id}` + frame header + payload fd/offset/len (zero-copy from shm: pass the ring shm fd once, then offsets) → `{ok}` |
| `seal_segment` | adapter | `{segment_id, reason}` → `{product_id}` |
| `begin_product` | plugin, pipeline | `{type, level, acq_id, parents:{requires:[], derived_from:[]}}` → `{handle}` + staging fd |
| `commit` | plugin, pipeline | `{handle, sha256, manifest_fields}` → `{product_id}` |
| `abort` | plugin, pipeline | `{handle}` → `{ok}` |
| `put_ancillary` | supervisor (FC bridge) | `{acq_id, type, records}` → `{product_id}` |
| `query` | all | `{filter:{acq_id?, type?, level?, state?, t_from?, t_to?}, limit}` → `{products:[summary]}` |
| `open` | all | `{product_id}` → manifest + read-only fd |
| `subscribe` | all | `{topics:[committed, state_changed, pressure, frame:<stream>]}` → event stream on the same socket |
| `set_state` | downlink, ground_cmd | `{product_id, to, reason}` → `{ok}` (transition owners per 6.7) |
| `set_priority` | pipeline (prioritiser), ground_cmd | `{product_id, priority, reason}` → `{ok}` |
| `tag_acquisition` | pipeline | `{acq_id, tags:[rejected_scene, ...]}` → `{ok}` |
| `pin` / `unpin` / `delete` | ground_cmd | `{product_id or acq_id, reason}` → `{ok}` |
| `apply_policy` | ground_cmd, supervisor | `{policy_cbor, signature}` → `{ok, policy_version}` |
| `usage` | all | → `{capacity, used, by_class, pressure, journal_lag, ...}` |

**Design clarification (decided):** the manifest's `priority` is the producer's **initial** score and is immutable like the rest of the manifest. The **current** priority is mutable state held in the index and journaled; it's changed only through `set_priority`.

### 6.5 Manifest

CBOR (with `orbitedge-manifest --json` for debugging). Signed with Ed25519 over the canonical CBOR of all fields except `signature`.

```yaml
product_id: u64        # sat_id(16) | boot_count(16) | counter(32); counter recovered from journal at boot
acq_id: u64            # sat_id(16) | orbit(24) | seq_in_orbit(24); assigned by FC ACQ_CMD
type: str              # e.g. sar.l0.echo, msi.l1.toa, det.ships, alert.ship, mask.cloud, anc.orbit
level: L0|ANC|CAL|L1|FUSED|DERIVED|LOG|SCRATCH
parents: {requires: [u64], derived_from: [u64]}
producer: {component: str, version: str, image_hash: str}
config_hash: str       # sha256 of the effective plugin config + policy version
cal_version: str
time: {start_ns: u64, end_ns: u64, time_base_version: u64}
footprint: [[lat, lon], ...]   # optional
size: u64
sha256: bytes[32]
compression: none|zstd
retention_class: R0|R1|R2|R3|R4
priority_initial: float
quality_flags: [str]
created: {mission_time_ns: u64, boot_count: u16}
extra: map             # type-specific (e.g. cloud_fraction, n_detections)
signature: bytes[64]
```

### 6.6 On-disk layout, commit and recovery

```
/srv/orbitedge/store/           (dev: a Docker volume)
  journal/wal-<n>.log           append-only records: [len u32][crc32c u32][cbor record]
  index/index.db                SQLite, WAL mode, synchronous=FULL
  segments/<acq_id>/<stream>/seg-<n>.bin + .idx
  objects/<level>/<acq_id>/<product_id>.bin
  manifests/<acq_id>/<product_id>.cbor
  staging/                      wiped at boot
  quarantine/
  reserve/reserve.bin           pre-allocated (fallocate) space, released only for R0 + journal at Black
  state/boot_count, state/policy.cbor
```

**Commit (exact order):** write data to `staging/` → `fsync(data)` → store computes SHA-256 and compares with the claimed hash (mismatch → `E_HASH`, staging deleted) → write and sign the manifest in `staging/` → `fsync(manifest)` → `rename` both into place → `fsync` both parent directories → append `COMMIT` to the journal and `fsync` (**the commit point**) → update `index.db` in one transaction → publish the `committed` event.

**L0 segments:** append-only, aligned writes (`O_DIRECT` when supported), sidecar index `{offset, seq_first, seq_last, t_start, t_end, crc32c, flags}` per frame. Sealed at `segment_max_bytes` (default 256 MiB) or at end of acquisition: `fsync`, SHA-256, manifest, journal `COMMIT`.

**Boot recovery (exact order):** wipe `staging/` → replay the journal, stopping at the first bad CRC → for each `COMMIT`, check the object and manifest exist with the right size (mismatch → quarantine and emit an event) → delete objects or manifests without a `COMMIT` → rescan unsealed segments block by block, keep up to the last valid CRC, seal as `truncated` → `PRAGMA integrity_check`; on failure, rebuild `index.db` from `manifests/` plus the journal → increment `boot_count`.

### 6.7 Lifecycle, retention, pressure

| State | Entered when | Moved by |
|---|---|---|
| `STAGING` | Producer writing | producer (`begin_product`) |
| `STORED` | `COMMIT` on disk | store |
| `QUEUED` | In a pass plan | downlink |
| `TRANSMITTING` | Chunks being sent | downlink |
| `TRANSMITTED` | All chunks sent | downlink |
| `ACKED` | Authenticated ACK with a matching hash | ground_cmd |
| `EVICTABLE` | Retention rule met | store (policy engine) |
| `DELETED` | Space reclaimed; tombstone in the journal | store (GC) |
| `QUARANTINED` | Hash or manifest check failed | store |

A NAK sends a product back to `QUEUED` with the missing chunks. Flags: `PINNED` (ground only), `DROPPED` (evicted before ACK by a policy rule, with the reason).

| Class | Contents | Default quota | Evict before ACK | Order under pressure |
|---|---|---|---|---|
| R4 Scratch | intermediates | 5% + TTL | yes | 1st |
| R2 Raw | L0 | 55% | by rule: `rejected_scene` after a grace period; or L1 acked and `raw_optional` | 2nd |
| R1 Products | L1, FUSED | 30% | only at Red, lowest priority first, if `allow_unacked_r1_eviction` | 3rd |
| R3 Support | ANC, CAL | 5% | never while a `requires` child is unacked | follows dependents |
| R0 Critical | DERIVED, LOG, acquisition records | 5% + reserve | never | never |

| Pressure | Fill | Actions |
|---|---|---|
| Green | < 70% | GC deletes `EVICTABLE` |
| Amber | 70–85% | drop R4; evict R2 of `rejected_scene` immediately; HK flag `storage_amber` |
| Red | 85–95% | evict unacked R2 by lowest priority, then R1 if allowed; send `REQ_NO_L0_ACQ` to FC |
| Black | > 95% or reserve touched | only R0 and journal writes (reserve released); new `open_segment` gets `E_NOSPACE`; FC told to refuse acquisitions |

Every eviction is journaled with its reason and counted in HK. A pin overrides every rule except Black.

### 6.8 Mission policy (signed)

`config/policy/mission-policy.yaml` → compiled to CBOR and signed by `tools/sign-policy` with a **dev-only** key in `keys/dev/` (gitignored except a README; generate on first build).

```yaml
policy_version: 1
capacity_bytes: 0                 # 0 = use statvfs
reserve_bytes: 268435456          # 256 MiB
quotas: {R0: 0.05, R1: 0.30, R2: 0.55, R3: 0.05, R4: 0.05}
pressure: {amber: 0.70, red: 0.85, black: 0.95}
rejected_scene_grace_s: 600       # mission time
raw_optional_after_l1_ack: true
allow_unacked_r1_eviction: false
ack_timeout_passes: 3
max_retries: 3
priority:
  class_base: {R0: 1000, R1: 100, R2: 10, R3: 50, R4: 0}
  weights: {plugin_score: 50, age_per_hour: 1.0}
  bounds: {min: 0, max: 2000}
recording: {sar0: always, msi0: always}
```

### 6.9 Pipeline and plugin contract

**Pipeline DAG** (`config/pipelines/*.yaml`):

```yaml
name: msi_chain
trigger: {event: committed, type: msi.l0.lines}
steps:
  - {id: l1,     plugin: msi_l1,       inputs: [trigger],    timeout_s: 120}
  - {id: clouds, plugin: cloud_screen, inputs: [l1],         timeout_s: 60}
  - {id: prio,   plugin: prioritiser,  inputs: [clouds, l1], timeout_s: 10}
```

```yaml
name: sar_chain
trigger: {event: committed, type: sar.l0.echo}
steps:
  - {id: ql,    plugin: sar_quicklook, inputs: [trigger], timeout_s: 180}
  - {id: ships, plugin: ship_detect,   inputs: [ql],      timeout_s: 60}
  - {id: prio,  plugin: prioritiser,   inputs: [ships, ql], timeout_s: 10}
```

`oe-pipeline` waits until every `requires` parent of the trigger product exists (for example ANC and CAL for an acquisition), then runs each step as a **separate subprocess** with a timeout, a memory limit (`RLIMIT_AS` or cgroup v2 where available) and a GPU semaphore (one GPU plugin at a time in the MVP). A failed step is logged as a `LOG` product. Steps after it are skipped, and the error is visible on the console.

**Plugin package:** `plugins/<name>/plugin.yaml` plus a Python module.

```yaml
name: ship_detect
version: 0.1.0
entry: ship_detect.main:run
inputs:  [sar.l1.quicklook]
outputs: [det.ships, alert.ship]
resources: {gpu: false, mem_mb: 1024, cpu_threads: 2}
config: {cfar_guard: 4, cfar_train: 16, pfa: 1.0e-6, chip_px: 64}
```

**Plugin SDK** (`py/orbitedge/sdk`): `run(ctx)` where `ctx` gives `inputs` (opened products + manifests as NumPy memmaps), `config`, `log`, `new_product(type, level, parents, retention_class, priority_initial, extra) → writer`, and `writer.commit()`. Plugins never touch the filesystem outside their staging fd and never call lifecycle ops.

### 6.10 Downlink and ground contracts

**Contact plan** (from FC): `{pass_id, aos_ns, los_ns, rate_bytes_per_s, uplink_latency_ms}` for the next 24 h of mission time.

**Pass plan:** R0 first, then by current priority; manifest before data; packed to `rate × (los − aos) × 0.9`.

**Chunk packet** (CBOR over UDP through the FC to the link):

```yaml
{t: CHUNK, product_id, pass_id, idx, total, len, crc32c, data}   # default chunk 64 KiB (UDP-friendly; configurable)
{t: MANIFEST, product_id, manifest_cbor}
{t: EOF, product_id, sha256}
```

**Ground → onboard** (telecommands through the link and the FC, authenticated with an HMAC-SHA256 dev key — the stand-in for the real command-link authentication):

```yaml
{t: ACK, product_id, sha256, hmac}
{t: NAK, product_id, missing: [[from, to], ...], hmac}
{t: PIN | UNPIN | DELETE | POLICY, ..., hmac}
```

**Resume:** a per-product chunk bitmap is persisted by `oe-downlink` (in its own state file, not in the store), so transfers resume across passes and restarts.

**Ack timeout:** no ACK within `ack_timeout_passes` → back to `QUEUED`; after `max_retries` → keep and flag in HK. Never delete.

**Ground gateway:** checks chunk CRCs, reassembles, checks SHA-256 and the manifest signature (onboard public key in `keys/dev/`), stores into `ground_data/catalogue/<acq_id>/<product_id>/` with `item.json` (STAC-like: id, type, time, footprint, assets, lineage), generates PNG previews for L1 and alerts, then sends ACK or NAK.

### 6.11 Flight-computer ICD (sim)

UDP on localhost (onboard side) with CBOR messages; the same messages must be easy to map onto a real ICD later.

| Message | Direction | Content |
|---|---|---|
| `TIME` | FC → all, 1 Hz (and on every clock-rate change) | `mission_time_ns`, `time_base_version`, `fpga_offset_ns`, `fpga_drift_ppm`, `rate` (mission ns per wall ns: `time_accel` or 1.0; CR-3, accepted at M2) |
| `ORBIT` | FC → store bridge, 1 Hz | position/velocity (ECEF), lat/lon/alt |
| `ATTITUDE` | FC → store bridge, 10 Hz | quaternion (nadir-pointing in the MVP) |
| `ACQ_CMD` | FC → adapters, store, fpga-sim | `acq_id`, mode, scene file, start/end mission time |
| `CONTACT_PLAN` | FC → downlink | list per 6.10 |
| `MODE` | supervisor ↔ FC | `IDLE / IMAGING / PROCESSING / DOWNLINK / SAFE` |
| `TC` | FC → ground_cmd bridge | ACK/NAK/PIN/… from the uplink |
| `HK` | all → FC | see 6.12 |
| `REQ_NO_L0_ACQ`, `REFUSE_ACQ` | store → FC | pressure signals |

Ancillary (`ORBIT`, `ATTITUDE`, `TIME`) is recorded by a small **FC bridge** inside `oe-supervisor` into ANC products covering each acquisition ±30 s. Orbit model: circular sun-synchronous, 500 km, inclination 97.4°, simple two-body propagation; good enough for footprints.

### 6.12 Housekeeping (HK)

Every onboard process sends HK at 1 Hz (mission-time stamped): `component`, `mode`, `heartbeat`, plus component fields. Store: `capacity`, `used`, `by_class`, `pressure`, `write_rate`, `journal_lag`, `quarantined`, `evictions_by_reason`, `ack_backlog`. Rings: `fill`, `blocks_dropped`, `gaps`. Pipeline: `running`, `failed`, `last_latency_ms`. Downlink: `pass_id`, `bytes_sent`, `queue_depth`. System: CPU, GPU, RAM, temperatures (`tegrastats` parsing on Jetson; `/proc` in dev). The FC sim frames HK for downlink; the console shows live HK through the link and a direct debug feed (clearly labelled "debug, not over link").

---

## 7. Synthetic data (`oe-scenegen`)

Output: `scenes/<name>.oescene` (a header plus raw block payloads, ready for the FPGA sim to replay) and `scenes/<name>.truth.json` (ground truth, tests and console only). Fully deterministic from a seed; the gate checks file hashes.

### 7.1 SAR (X-band, stripmap, synthetic)

| Parameter | Value |
|---|---|
| Wavelength | 0.0311 m (9.65 GHz) |
| Platform speed | 7,600 m/s |
| Antenna length | 3.5 m |
| PRF | 5,000 Hz |
| Near slant range | 575 km |
| Chirp | 50 MHz bandwidth, 10 µs, up-chirp |
| Range sampling | 60 MHz complex, 4,096 samples per echo line |
| Pulses per scene | 8,192 (about 1.6 s) |
| Quantisation | 8-bit ADC → BAQ 4-bit I and 4-bit Q, 128-sample blocks, one float16 scale per block |
| Block | 256 echo lines |
| Calibration | one replica-chirp CAL block and one NOISE block every 2,048 lines |

Scenes: `sar_maritime_12ships` (12 point targets of varying RCS on sea clutter, all in the central 50% of azimuth and range so they're fully focused) and `sar_empty_sea`. Generation: complex Gaussian clutter at a set sea-clutter-to-noise ratio; for each target, evaluate the chirp analytically at the exact two-way delay per pulse (vectorised per target over pulses × chirp samples) with the azimuth phase `exp(-j·4π·R(η)/λ)` and the antenna azimuth pattern. Then BAQ-encode. The truth file records each target's range/azimuth pixel position in the multilooked quick-look grid and its lat/lon from the scene geometry.

### 7.2 MSI (7-band pushbroom, synthetic)

| Parameter | Value |
|---|---|
| Bands | PAN, coastal blue, blue, green, red, red edge, NIR (all at one GSD in the MVP) |
| Pixels per line | 2,048 |
| Lines per scene | 4,096 |
| Line rate | 1,960 lines/s (3.6 m GSD at 7,060 m/s ground speed) |
| Encoding | 12-bit DN in 16-bit little-endian (`U12_IN_U16`) |
| Block | 128 lines × 7 bands |

Scene content: procedural land/water mask (coastline), land and water spectra per band, fractal clouds (bright and flat across visible and NIR), optional cloud shadows. Sensor effects to add (so `msi_l1` has real work): per-band **line delays** (band *k* delayed by 12·*k* lines, simulating focal-plane offsets), per-pixel gain (PRNU, about 2% stripes), per-band dark offset, Poisson-like noise. Scenes: `msi_coast_cloudy` (about 85% cloud) and `msi_coast_clear` (about 10%). The truth file holds the exact cloud fraction and the mask.

### 7.3 Ancillary

Generated live by `oe-sim-fc` from the orbit model, not stored in scene files.

---

## 8. Plugins (MVP algorithms)

| Plugin | Input → Output | Algorithm | Acceptance (on synthetic scenes) |
|---|---|---|---|
| `msi_l1` | `msi.l0.lines` + CAL → `msi.l1.toa` (R1) + `msi.l1.rgb_preview` (R1) | Unpack, dark subtract, flat-field (PRNU table from CAL), undo band line delays, scale to a reflectance proxy | Band registration error 0 lines; flat-field removes stripes (column std reduced ≥ 5×) |
| `cloud_screen` | `msi.l1.toa` → `mask.cloud` (R0) + scene score | Configurable spectral thresholds (bright in blue and coastal, flat VIS–NIR, low NDVI); `cloud_fraction` in `extra`; if above `reject_threshold` (0.6) → `tag_acquisition(rejected_scene)` | Cloud fraction within ±0.10 of truth on both scenes |
| `sar_quicklook` | `sar.l0.echo` + CAL → `sar.l1.quicklook` (R1, 8-bit log magnitude, multilooked 4× azimuth) | BAQ decode → range compression (FFT matched filter with the CAL replica) → azimuth FFT → RCMC (linear interpolation in range-Doppler) → azimuth compression → magnitude → multilook → log scale. CuPy when `OE_GPU` allows, else NumPy, same code path via an `xp` shim | Every target's peak within 2 px of truth; runtime recorded CPU vs GPU |
| `ship_detect` | `sar.l1.quicklook` → `det.ships` (R0) + `alert.ship` (R0) when n > 0 | 2-D cell-averaging CFAR, connected components, centroid, pixel → lat/lon from geometry, 64×64 chips | Recall ≥ 0.9 and ≤ 1 false alarm on `sar_maritime_12ships`; 0 alerts on `sar_empty_sea` |
| `prioritiser` | any → `set_priority` calls | Policy formula (6.8): class base + plugin score + age; rejected scenes get a 0.1 multiplier | Pass-plan order in the demo matches §2 step 5 |
| `live_stats` | live frames (`frame:sar0`, `frame:msi0`) → HK | Per-stream rate, gaps, latency; deliberately slow mode (config) to exercise deadline revocation | Revocation fires and is logged; adapter never stalls |

Each acceptance number is a test in `tests/plugins/`. If a number can't be met, report it at the gate rather than tuning the scene to fit.

---

## 9. Repository layout

```
orbitedge/
  CLAUDE.md
  README.md                    # quick start + demo guide
  Makefile                     # all entry points (see 10.3)
  CMakeLists.txt
  pyproject.toml               # one Python package: orbitedge (+ plugins as namespace)
  docs/
    MVP_BRIEF.md               # this file
    target.md                  # detected Jetson details
    gates/M0.md ...            # gate reports
    adr/                       # architecture decision records (one per deviation)
  contracts/include/oe/        # ring.h, block.h, frame.h, ids.h, api_ops.h
  cpp/
    common/                    # crc32c, sha256 (libsodium), cbor (nlohmann), log, shm, time client
    sim_fpga/                  # oe-sim-fpga
    adapters/                  # oe-adapter-sar, oe-adapter-msi (shared base)
    stored/                    # oe-stored: api/, l0/, commit/, journal/, index/, lifecycle/, gc/, recovery/
    tests/                     # GoogleTest
  py/orbitedge/
    contracts/                 # Python mirrors of contracts
    sdk/                       # plugin SDK + store client
    pipeline/                  # oe-pipeline
    downlink/                  # oe-downlink
    supervisor/                # oe-supervisor + FC bridge + mode manager
    sim/fc/                    # oe-sim-fc
    sim/link/                  # oe-sim-link
    ground/gateway/            # oe-ground-gw
    ground/console/            # oe-console (FastAPI + static/)
    tools/scenegen/            # oe-scenegen
    tools/                     # sign-policy, manifest dump, store fsck, fault injector
  plugins/
    msi_l1/  cloud_screen/  sar_quicklook/  ship_detect/  prioritiser/  live_stats/
  config/
    services/*.yaml            # per-process config (dev and jetson overlays)
    pipelines/*.yaml
    policy/mission-policy.yaml
    scenario/demo.yaml         # orbit, acquisitions, passes, faults for the demo
  scenes/                      # generated (gitignored), plus a small checked-in test scene
  keys/dev/README.md           # how dev keys are generated (keys themselves gitignored)
  docker/
    Dockerfile.dev             # ARG UBUNTU_VERSION
    compose.dev.yml            # full chain in dev
  deploy/jetson/
    install.sh                 # build + install to /opt/orbitedge, users/groups, dirs
    setup-store.sh             # loopback ext4 image + mount unit
    systemd/*.service, *.mount, orbitedge.target
    uninstall.sh
  scripts/
    bootstrap-dev.sh  detect-target.sh  run-demo.sh  bench-ingest.sh  powercut-procedure.md
  tests/
    unit/  integration/  faults/  plugins/  e2e/
  .github/workflows/ci.yml
```

---

## 10. Build, dependencies, tooling

### 10.1 C++

- C++20, CMake ≥ 3.22, `-Wall -Wextra -Werror`, sanitizers (`ASAN`/`UBSAN`) in debug builds.
- apt packages: `build-essential cmake ninja-build pkg-config libsqlite3-dev libsodium-dev nlohmann-json3-dev libgtest-dev`.
- CRC32C: own implementation (slicing-by-8; use ARMv8 CRC32 instructions under `__ARM_FEATURE_CRC32` on Jetson, with a test comparing both).
- SHA-256 and Ed25519: libsodium. CBOR: nlohmann::json's CBOR support.

### 10.2 Python

- Python ≥ 3.10. Dependencies: `numpy`, `cbor2`, `pynacl`, `pyyaml`, `fastapi`, `uvicorn`, `pillow`, `pytest`, `pytest-timeout`, `hypothesis`, `ruff`, `mypy`. Optional: `cupy-cuda12x` or the matching wheel for the Jetson's CUDA.
- No SciPy in onboard code (keep the Jetson footprint small). SciPy is allowed in `scenegen` and tests.
- Use a venv at `/opt/orbitedge/venv` on the Jetson; `.venv` in dev.

### 10.3 Make targets

```
make bootstrap       # deps (dev) — idempotent
make build           # C++ + Python package
make test            # unit + integration (CPU, fast)
make test-faults     # crash/kill/fill injection suites
make scenes          # generate all scenes (deterministic)
make dev-up / dev-down   # full chain in docker compose
make demo            # run the §2 scenario end to end (dev or Jetson)
make bench           # ingest + plugin benchmarks -> docs/bench/<host>-<date>.md
make jetson-install  # on the Jetson: build, install, systemd, store mount
make fsck            # offline store consistency check
```

### 10.4 CI

GitHub Actions on x86_64 Ubuntu (matrix 22.04 and 24.04): build, `make test`, `make test-faults` (shortened), ruff, mypy, clang-format check. arm64 cross-build through buildx/QEMU is optional and may be slow; real arm64 validation happens on the Jetson at M8.

---

## 11. Milestones and gates

Stop after each gate and report (§0 rule 1).

**M0 — Skeleton and environment.** Repo layout, `CLAUDE.md`, dev container, CI, `detect-target.sh`, `bootstrap-dev.sh`, Makefile, empty services that start, send HK heartbeats and stop cleanly, and a supervisor that launches them from config.
*Gate:* `make bootstrap build test` green in the container on both Ubuntu versions; `make dev-up` shows all services heartbeating; `docs/target.md` template ready for the Jetson run.

**M1 — Contracts as code and scenes.** Headers and Python mirrors for 6.1–6.5, 6.10–6.12; CBOR round-trip tests C++ ↔ Python; `oe-scenegen` for all four scenes plus truth.
*Gate:* round-trip and size/offset `static_assert` tests pass; `make scenes` is byte-identical across two runs (hashes in the report); a quick-look script (dev only) shows the SAR targets focus, as a sanity check before M5.

**M2 — Sim FPGA, rings, adapters, FC time and ancillary.** `oe-sim-fpga` replays scenes into rings at `rate_scale`; `oe-sim-fc` runs the mission clock, ACQ_CMD and TIME/ORBIT/ATTITUDE; adapters implement C2 fully, with frames delivered to a test sink.
*Gate:* at `rate_scale` 1.0 (dev may use 0.25), zero drops over a full acquisition; with the consumer deliberately stalled, drops are counted at the FPGA, seq gaps are flagged by the adapter, and nothing hangs; CRC-corruption injection is flagged, not dropped.

**M3 — Store core.** `oe-stored` with L0 writer, commit protocol, journal, index, recovery, and the API ops `open_segment / append_frame / seal_segment / begin_product / commit / abort / query / open / subscribe / usage / put_ancillary`.
*Gate:* invariants I1–I5 (§12) hold across **200 randomised `kill -9` points** during ingest and commit in dev; recovery time logged; `make fsck` clean after every run; sustained L0 write rate reported.

**M4 — Lifecycle and policy.** States, retention classes, quotas, pressure levels, GC, pins, signed policy (`apply_policy`), eviction journaling, FC pressure signals.
*Gate:* scripted fill test passes Green → Amber → Red → Black with exactly the §6.7 actions; R0 still writable at Black; an unsigned or wrongly signed policy is rejected; a pin survives Amber and Red.

**M5 — Pipeline runtime and plugins.** `oe-pipeline`, SDK, the six plugins, GPU shim.
*Gate:* §8 acceptance numbers met (or reported with evidence); a plugin crash and a timeout each leave no staging residue and show as failed steps; frame-deadline revocation demonstrated.

**M6 — Downlink, link, ground, ACK loop.** `oe-downlink`, `oe-sim-link` (rate cap, loss %, pass windows, uplink latency), `oe-ground-gw`, the TC path, bitmap resume, NAK, ack timeout.
*Gate:* end-to-end on dev: R0 alerts downlinked first; with 1% loss every product arrives verified; a link cut mid-pass resumes at the next pass with no full resend; ACK → `ACKED → EVICTABLE → DELETED`; nothing unacked is deleted (I6).

**M7 — Supervisor, modes, console.** Mode manager, restart back-off, HK framing over the link, `oe-console` (orbit/footprint canvas with no external map tiles, store fill by class and pressure, ring fill, pipeline status, pass timeline, ground catalogue with previews, alerts, fault buttons: kill store, cut link, fill storage, corrupt a block).
*Gate:* `make demo` runs the §2 scenario hands-off in dev and the console tells the story without the terminal.

**M8 — Jetson deployment and evidence.** `make jetson-install` on the Orin NX (native, systemd, loopback store, users/groups per role, `orbitedge.target`); CuPy path attempted; benchmarks; real power-cut procedure.
*Gate:* `docs/target.md` filled; `make demo` runs on the Jetson with ground and console on the laptop; `docs/bench/` has ingest throughput (sweep `rate_scale` until first drops), L0 write rate, `sar_quicklook` CPU vs GPU time, and RAM/temperatures under load; **20 physical power pulls during ingest** following `scripts/powercut-procedure.md`, each followed by a clean `make fsck` and invariants I1–I5 (the human performs the pulls; Claude Code prepares the procedure, the logging and the post-boot checks).

**M9 — Demo polish.** README demo guide, scenario timing tuned, console polish, a one-page `docs/demo-script.md` with talking points tied to each screen.
*Gate:* a cold start to finished demo in under 15 minutes on the Jetson-plus-laptop setup.

**Stretch (only if asked):** `fused.recipe` (co-registration of MSI and SAR from geometry plus a refinement), a TensorRT cloud model, onboard containers, an eventfd ring doorbell, `SO_PEERCRED` roles.

---

## 12. Testing strategy and invariants

Property-style invariants, checked after every fault test and by `make fsck`:

- **I1** Every `COMMIT` in the journal has an object and a manifest whose SHA-256 and signature verify.
- **I2** No object or manifest exists without a `COMMIT` (except in `quarantine/`).
- **I3** `index.db`, when rebuilt from manifests plus the journal, equals the live index (ignoring cache fields).
- **I4** Every L0 segment's index matches its blocks; every gap corresponds to a counted FPGA drop or a flagged CRC error.
- **I5** `product_id` values are unique across reboots; `boot_count` strictly increases.
- **I6** No product is `DELETED` without one of: an ACK, a policy rule allowing it (journaled reason), or an authenticated DELETE.
- **I7** `requires` parents of any non-deleted product are present.
- **I8** Ring producers never block; at the FPGA, `blocks_produced + blocks_dropped` = blocks generated.

Test layers: `unit` (C++ GoogleTest, Python pytest), `integration` (processes over real sockets and shm), `faults` (kill -9 at random points, disk-full via small `capacity_bytes`, injected CRC errors, link cuts, plugin crashes and timeouts, slow consumers), `plugins` (§8 acceptance), `e2e` (the §2 scenario with assertions on timing and order). Use `hypothesis` for codec and lifecycle state-machine tests.

---

## 13. Conventions

- **Logging:** structured JSON lines to stdout (journald on Jetson): `ts_wall`, `ts_mission`, `component`, `level`, `event`, fields. Every drop, gap, eviction, quarantine, restart and policy change is an `event` with a stable code (`OE-STORE-EVICT`, `OE-RING-DROP`, …) listed in `docs/event-codes.md`.
- **Config:** YAML per service with a `dev` and a `jetson` overlay; every value has a default and a comment; unknown keys are errors.
- **Errors:** C++ uses `std::expected`-style results (or `tl::expected` if GCC 11 lacks it); no exceptions across process or API boundaries. Python raises typed errors inside a process and maps them to API error codes.
- **Naming:** processes `oe-*`; C++ namespaces `oe::`; Python package `orbitedge`; stream ids and product types as in §6.
- **Docs:** every deviation from this brief gets a short ADR in `docs/adr/`.

---

## 14. Out of scope for the MVP

Real FPGA/PCIe drivers, real flight-computer ICD, CCSDS framing and a full CFDP implementation (the chunk protocol in 6.10 is the stand-in), Yocto image, secure boot, A/B updates, multi-tenancy, metering, the advisor/agent, fused rasters, TensorRT, radiation effects beyond fault injection, and any cloud service.

---

## 15. Decisions taken in this brief (change through the architect)

| Decision | Choice | Reason |
|---|---|---|
| Core language | C++20 for data plane (sim FPGA, adapters, store); Python for plugins, services, sims, ground | Production-shaped hot path; fast iteration elsewhere |
| Store index | SQLite (WAL, `synchronous=FULL`) as a rebuildable cache | Proven power-loss behaviour; truth stays in manifests + journal |
| IPC | UDS `SOCK_SEQPACKET` + CBOR, fd passing; shm for rings | No broker, zero-copy data, simple permissions |
| Roles | One socket per role with group permissions | Simple in dev; `SO_PEERCRED` later |
| Signing | Ed25519 (libsodium / PyNaCl), dev keys only | Small, fast, standard |
| Downlink transport | Simplified CFDP-like chunk protocol over UDP | Demonstrates resume and ACK/NAK without a full CFDP stack |
| Jetson runtime | Native + systemd | Honest GPU, disk and power-cut behaviour |
| Store medium | Loopback ext4 image on the OS NVMe | Separate-partition semantics without a second SSD |

---

## 16. Definition of done (MVP)

- `make demo` runs the §2 story on the Jetson with ground and console on a laptop, hands-off, in under 15 minutes from cold start.
- All gates M0–M9 have reports in `docs/gates/`, with every acceptance number met or explained.
- Invariants I1–I8 hold after the fault suites in dev **and** after 20 physical power pulls on the Jetson.
- `docs/bench/` holds Jetson benchmark results that the architect can quote.
- A new engineer can go from clone to running demo using only `README.md`.
