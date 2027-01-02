# OrbitEdge interface contract

Every interface between OrbitEdge components: wire formats, payload fields, file formats, and
the rules each side must follow. Formerly `icd.md` (Interface Control Document).

This is a reference compiled from the frozen contracts (project brief §6, kept private), the
change requests (CR-1 to CR-8) and the code as of M9. Where this document and the brief differ,
the brief plus the accepted CRs win, and this document is a bug. For *why* things are shaped
this way, see [architecture.md](architecture.md) and the ADRs.

**Contents**
- [At a glance](#at-a-glance)
- [0. Conventions](#0-conventions)
- [1. Interface map](#1-interface-map)
- [2. Identifiers and vocabularies](#2-identifiers-and-vocabularies)
- [3. IF-RING: DMA ring](#3-if-ring-dma-ring)
- [4. IF-BLOCK: block header](#4-if-block-block-header)
- [5. IF-FRAME: frame header and live subscribers](#5-if-frame-frame-header-and-live-subscribers)
- [6. IF-STORE: store API](#6-if-store-store-api)
- [7. IF-MAN: product manifest](#7-if-man-product-manifest)
- [8. IF-DISK: store on-disk formats](#8-if-disk-store-on-disk-formats)
- [9. IF-PROD: product object formats](#9-if-prod-product-object-formats)
- [10. IF-PLUG: pipeline and plugin runner](#10-if-plug-pipeline-and-plugin-runner)
- [11. IF-FC: flight computer](#11-if-fc-flight-computer)
- [12. IF-DL / IF-TC: downlink, telecommands, ground control ports](#12-if-dl--if-tc-downlink-telecommands-ground-control-ports)
- [13. IF-GND: ground catalogue](#13-if-gnd-ground-catalogue)
- [14. IF-HK: housekeeping](#14-if-hk-housekeeping)
- [15. Contract change log](#15-contract-change-log)
- [16. Endpoint map](#16-endpoint-map)

---

## At a glance

- **Four kinds of interface:**
  - **shared memory** for sensor data (rings, block and frame headers);
  - **Unix sockets** for the store API and live frames, with file descriptors passed instead
    of copying bytes;
  - **UDP** for everything that crosses a computer boundary in flight: flight computer, space
    link, housekeeping;
  - **files** for what is stored: journal, manifests, product objects, the ground catalogue.
- **Two encodings:** fixed little-endian binary structs on the fast path, and CBOR maps
  everywhere else. CBOR is canonical wherever bytes are signed, hashed or MAC'd.
- **Three trust mechanisms:** Ed25519 on manifests and policy, HMAC-SHA256 on telecommands,
  SHA-256 / CRC32C for integrity.
- **Status tells you what may change** (§0): *Frozen* needs a CR, *Impl* can change with a
  note in the gate report.
- **The code is the source of truth** for byte layouts: C headers in `contracts/include/oe/`,
  mirrored in Python and round-trip tested.

---

## 0. Conventions

| Topic | Rule |
|---|---|
| Byte order | Little-endian everywhere (both targets are LP64 little-endian: x86-64 and aarch64) |
| Binary structs | Natural alignment, sizes checked with `static_assert` in C++ and mirrored byte for byte in Python |
| CBOR | RFC 8949. One message = one CBOR map. **Canonical CBOR** (deterministic key order) wherever bytes are signed, hashed or MAC'd |
| Message type key | UDP/FC/link messages carry `t` (string). Store API requests carry `op`. Journal records carry `r` |
| Time | `*_ns` fields are **FC mission time** in nanoseconds (u64) unless named `ts_wall_*`. Mission logic never uses wall clock |
| Sizes | Bytes, u64 |
| Hashes | SHA-256 as 32 raw bytes on the wire; lower-case hex in the index and logs. CRC32C (Castagnoli) as u32 |
| Unknown keys | Receivers ignore unknown keys in CBOR maps (additive changes are non-breaking) |

**Status values used below**

| Status | Meaning | How it changes |
|---|---|---|
| **Frozen** | A BRIEF §6 contract | Only through a CR in a gate report |
| **CR-n** | A change request, accepted or proposed (§15) | Through review of that CR |
| **Impl** | Implementation-defined: internal to one component, or a decision recorded in a gate report | Without a CR, but noted in the gate report |

**Source of truth per contract**

| What | Where |
|---|---|
| C headers | `contracts/include/oe/` |
| Python mirrors | `py/orbitedge/contracts/` |
| Round-trip tests | `tests/unit/test_contracts_py.py`, `tests/unit/test_contracts_roundtrip.py`, `cpp/tests/` |

---

## 1. Interface map

| ID | From → To | Transport | Encoding | Status | Section |
|---|---|---|---|---|---|
| IF-RING | sim FPGA → adapter | POSIX shm `/oe_ring_<stream>` | binary struct | Frozen | §3 |
| IF-BLOCK | sim FPGA → adapter | inside a ring slot | binary struct + payload | Frozen (CR-1) | §4 |
| IF-FRAME | adapter → store, subscribers | UDS / shm offsets | binary struct (88 B) | Frozen | §5 |
| IF-SUB | adapter → live subscribers | UDS `SOCK_SEQPACKET` + `SCM_RIGHTS` | CBOR | Accepted at M2 | §5.2 |
| IF-STORE | all onboard roles → `oe-stored` | UDS `SOCK_SEQPACKET` + `SCM_RIGHTS` | CBOR | Frozen (CR-4, CR-5) | §6 |
| IF-MAN | store → everyone, ground | file + downlink | canonical CBOR, Ed25519 | Frozen | §7 |
| IF-DISK | `oe-stored` ↔ disk | filesystem | journal / segment / SQLite | Frozen layout, Impl detail | §8 |
| IF-PROD | producers → consumers | product objects | OEA1 / CBOR / PNG | Impl (M5 decision) | §9 |
| IF-PLUG | `oe-pipeline` ↔ plugin runner | stdin / result fd | CBOR | Impl | §10 |
| IF-FC | FC ↔ onboard services | UDP localhost | CBOR | Frozen (CR-3, CR-6) | §11 |
| IF-DL | `oe-downlink` → FC → link → ground | UDP | CBOR | Frozen (ADR 0003) | §12 |
| IF-TC | ground → link → FC → `oe-downlink` | UDP | CBOR + HMAC-SHA256 | Frozen | §12.3 |
| IF-GND | `oe-ground-gw` → disk / console | filesystem | JSON (STAC-like) | Frozen (shape), Impl (fields) | §13 |
| IF-HK | every process → FC HK sink | UDP | CBOR | Frozen | §14 |
| IF-SIM | tests / console → sims | UDP control ports, HTTP | CBOR, JSON | Impl (sim / ground only) | §11.4, §12.5, §12.8, §12.9 |

---

## 2. Identifiers and vocabularies

**In short:** the ids every message uses, the numeric codes in binary headers, and the fixed
string sets.

### 2.1 IDs

| ID | Width | Layout | Assigned by |
|---|---|---|---|
| `product_id` | u64 | `sat_id(16) \| boot_count(16) \| counter(32)`. The counter is recovered from the journal at boot | `oe-stored` at commit |
| `acq_id` | u64 | `sat_id(16) \| orbit(24) \| seq_in_orbit(24)`. Orbits count from 1 at the mission epoch; seq from 1 within an orbit. `acq_id 0` = orphan frames | FC, in `ACQ_CMD` |
| `segment_id` | u64 | Opaque store handle for one logical (stream, acq) segment. Not a product id | `oe-stored` |
| `handle` | u64 | Opaque staging handle, valid on the connection that created it | `oe-stored` |
| `pass_id` | int | Monotonic per contact plan | FC |
| `sat_id` | u16 | Config (`common.yaml: sat_id`) | config |

On disk and in the catalogue, ids are written as 16-digit lower-case hex (`%016x`).

### 2.2 Numeric wire values (`oe/ids.h`)

| Name | Values |
|---|---|
| Stream id | `1` sar0, `2` msi0, `10` sar0_cal, `11` sar0_noise (10/11 split out by the adapter) |
| Block kind (`oe_block_hdr_t.kind`) | `1` SAR_ECHO, `2` SAR_CAL, `3` SAR_NOISE, `4` MSI_LINES |
| Block flags | bit0 `END_OF_ACQUISITION` |
| Frame kind (`oe_frame_hdr_t.kind`) | `1` SAR_ECHO_BLOCK, `2` SAR_CAL, `3` SAR_NOISE, `4` MSI_LINE_BLOCK |
| Sample format | `1` BAQ4 (SAR: 4-bit I + 4-bit Q, block-float), `2` U12_IN_U16 (MSI) |
| Frame quality flags | bit0 `gap_before`, bit1 `crc_error`, bit2 `orphan`, bit3 `truncated` |

### 2.3 String vocabularies

| Name | Values |
|---|---|
| Level | `L0 ANC CAL L1 FUSED DERIVED LOG SCRATCH` |
| Retention class | `R0 R1 R2 R3 R4` |
| State | `STAGING STORED QUEUED TRANSMITTING TRANSMITTED ACKED EVICTABLE DELETED QUARANTINED` |
| Pressure | `green amber red black` |
| Mode | `IDLE IMAGING PROCESSING DOWNLINK SAFE` |
| Store error | `E_PERM E_NOENT E_EXISTS E_HASH E_NOSPACE E_STATE E_POLICY E_INTERNAL` |
| Store role | `adapter plugin pipeline downlink ground_cmd supervisor console_ro` |

### 2.4 Level → retention class (store-assigned)

| Level | Class |
|---|---|
| DERIVED, LOG | R0 |
| L1, FUSED | R1 |
| L0 | R2 |
| ANC, CAL | R3 |
| SCRATCH | R4 |

### 2.5 Product types in use

| Type | Level | Class | Producer | Object format |
|---|---|---|---|---|
| `sar.l0.echo` | L0 | R2 | store (segments from the SAR adapter) | segment `.bin` (§8.3) |
| `sar.l0.cal`, `sar.l0.noise` | CAL | R3 | store (segments from the SAR adapter) | segment `.bin` |
| `msi.l0.lines` | L0 | R2 | store (segments from the MSI adapter) | segment `.bin` |
| `anc.orbit`, `anc.attitude` | ANC | R3 | supervisor FC bridge via `put_ancillary` | CBOR (§8.4) |
| `msi.l1.toa` | L1 | R1 | `msi_l1` | OEA1, uint16 reflectance × 10⁴ |
| `msi.l1.rgb_preview` | L1 | R1 | `msi_l1` | PNG |
| `sar.l1.quicklook` | L1 | R1 | `sar_quicklook` | OEA1 |
| `mask.cloud` | DERIVED | R0 | `cloud_screen` | OEA1 |
| `det.ships` | DERIVED | R0 | `ship_detect` | CBOR (§9.2) |
| `alert.ship` | DERIVED | R0 | `ship_detect` (only when n > 0) | CBOR (§9.2) |
| `log.pipeline.step_failed` | LOG | R0 | `oe-pipeline` | CBOR (§9.3) |

What each type contains, and how long it is kept, is in [storage.md](storage.md) §2.

---

## 3. IF-RING: DMA ring

**Status:** Frozen (C1) · **Between:** `oe-sim-fpga` (the stand-in for the PCIe DMA engine) →
adapter · **Transport:** one POSIX shm object per stream, `/oe_ring_<stream>` (prefix from
`rings.shm_prefix`).

```c
#define OE_RING_MAGIC   0x4F45524E   // "OERN"
#define OE_RING_VERSION 1
#define OE_MAX_SLOTS    256          // slot_count <= this

typedef struct { uint32_t slot, length, status, reserved; } oe_cq_entry_t;   // 16 B

typedef struct {
  uint32_t magic, version, stream_id, slot_count;   // offsets 0, 4, 8, 12
  uint64_t slot_size;                                // offset 16
  uint64_t slots_offset;                             // offset of slot[0] from start of shm
  alignas(64) _Atomic uint64_t free_head;            // written by consumer
  alignas(64) _Atomic uint64_t free_tail;            // written by producer
  uint32_t free_q[OE_MAX_SLOTS];
  alignas(64) _Atomic uint64_t cq_head;              // written by producer
  alignas(64) _Atomic uint64_t cq_tail;              // written by consumer
  oe_cq_entry_t cq[OE_MAX_SLOTS];
  alignas(64) _Atomic uint64_t blocks_produced;      // monotonic producer counters
  _Atomic uint64_t blocks_dropped, bytes_produced, producer_heartbeat_ns;
} oe_ring_ctrl_t;
```

**Rules**

| # | Rule |
|---|---|
| 1 | The producer writes only slots taken from the free list and never overwrites a slot that has not been returned |
| 2 | No free slot → **drop the whole block**, increment `blocks_dropped`; the next block carries `drops_since_last`. The producer never blocks |
| 3 | The consumer returns a slot only when every holder (store, live subscribers) has released it. The adapter keeps the refcount |
| 4 | Notification: the consumer polls `cq_head` with a bounded sleep (≤ 1 ms) |
| 5 | Sizing: ≥ 8 s of the stream's peak rate at `rate_scale` (`rings.<stream>.slot_count`, `slot_size`) |

---

## 4. IF-BLOCK: block header

**Status:** Frozen (C1; CR-1: 72 bytes) · **Where:** the first bytes of every ring slot,
followed by `payload_len` payload bytes.

| Off | Field | Type | Meaning |
|---|---|---|---|
| 0 | `magic` | u32 | `0x4F45424B` "OEBK" |
| 4 | `version` | u16 | 1 |
| 6 | `stream_id` | u16 | §2.2 |
| 8 | `seq` | u64 | +1 per block produced; dropped blocks consume a seq |
| 16 | `fpga_time_ns` | u64 | FPGA time tag: `round((mission − epoch)·(1 + drift_ppm·1e-6)) + offset` |
| 24 | `payload_len` | u32 | bytes after the header |
| 28 | `drops_since_last` | u32 | blocks dropped before this one |
| 32 | `kind` | u16 | block kind |
| 34 | `flags` | u16 | bit0 end of acquisition |
| 36 | `lines` | u32 | echo lines (SAR) / image lines (MSI) |
| 40 | `samples_or_px` | u32 | range samples / pixels per line |
| 44 | `bands` | u32 | MSI 7, SAR 1 |
| 48 | `first_line_index` | u32 | index within the acquisition |
| 52 | `crc32c` | u32 | CRC32C of the payload |
| 56 | `reserved` | u8[16] | zero |

**Payload:** SAR BAQ4 (one byte per complex sample, block-float exponents per block); MSI
12-bit DN in u16, band-interleaved by line.

---

## 5. IF-FRAME: frame header and live subscribers

**In short:** the adapter turns each block into an 88-byte frame header, which goes to the
store and to live subscribers. The payload stays in the ring.

### 5.1 Frame header (88 bytes)

**Status:** Frozen (C2)

| Off | Field | Type | Meaning |
|---|---|---|---|
| 0 | `stream_id` | u32 | sensor or split cal/noise id |
| 4 | `kind` | u8 | frame kind |
| 5 | `sample_fmt` | u8 | 1 BAQ4, 2 U12_IN_U16 |
| 6 | `reserved` | u16 | 0 |
| 8 | `t_start_ns` | u64 | mission time, offset/drift corrected |
| 16 | `t_end_ns` | u64 | `t_start + lines × line period` |
| 24 | `seq_first` | u64 | first block seq |
| 32 | `seq_last` | u64 | last block seq (MVP: one frame per block, so equal) |
| 40 | `dims[3]` | u32×3 | SAR: samples, lines, 1 · MSI: px, lines, bands |
| 52 | *(pad)* | 4 B | natural alignment |
| 56 | `acq_id` | u64 | active acquisition, 0 = orphan |
| 64 | `quality_flags` | u32 | §2.2 |
| 68 | `payload_bytes` | u32 | |
| 72 | `ring_slot` | u32 | for refcount release |
| 76 | *(pad)* | 4 B | |
| 80 | `time_base_version` | u64 | from FC `TIME` |

**Adapter duties per block**
- Verify the CRC (keep the block and flag `crc_error`).
- Check `seq`: a gap sets `gap_before`; never stitch across a gap.
- Map FPGA time to mission time.
- Route CAL/NOISE to their own stream ids.
- Attach `acq_id`; outside any acquisition, flag `orphan`.
- Publish to the L0 writer and to live subscribers.

### 5.2 Live-subscriber protocol

**Status:** Accepted at M2 · **Socket:** `run_dir/adapter-<stream>.sock`, `SOCK_SEQPACKET`, one
CBOR map per packet.

| Dir | Message | Fields |
|---|---|---|
| A → S | `HELLO` (+ read-only ring shm fd) | `stream, slot_count, slot_size, map_size, frame_deadline_ms` |
| A → S | `FRAME` | `frame` (88-byte C2 header, bstr), `offset`, `len`, `seq`. Payload is at `offset` in the ring mapping |
| S → A | `RELEASE` | `ring_slot, seq` |
| A → S | `REVOKED` | `ring_slot, seq`. Sent past `frame_deadline_ms` (default 2000); the reference is dropped, `OE-ADPT-REVOKE` logged; a late RELEASE is ignored |

A subscriber whose socket is full misses that frame (counted). The adapter never waits.

---

## 6. IF-STORE: store API

**Status:** Frozen (CR-4, CR-5) · **Between:** every onboard role → `oe-stored` ·
**Transport:** Unix socket per role, CBOR, fd passing. How the store executes each operation
is in [storage.md](storage.md) §6.

### 6.1 Transport and envelope

| Topic | Rule |
|---|---|
| Socket | `run_dir/stored-<role>.sock` (`/run/orbitedge` on the Jetson, `/tmp/orbitedge/run` in dev). The socket a client connects to **is** its role |
| Access (Jetson, M8) | Each socket is mode 0660 and owned by the role's unix group (`store.socket_groups`: `oe-adapter`, `oe-plugin`, `oe-pipeline`, `oe-downlink`, `oe-groundcmd`, `oe-supervisor`, `oe-console`). `SO_PEERCRED` checks stay a stretch item. Adapter live-subscriber sockets belong to `oe-live` (`adapter.sub_socket_group`) |
| Framing | `SOCK_SEQPACKET`; one CBOR map per message; inbound messages capped at 64 KiB. File descriptors travel with `SCM_RIGHTS` |
| Request | `{op, req_id, ...}` |
| Response | `{req_id, ok: true, ...}` or `{req_id, ok: false, err, msg}` |

**Errors**

| Error | When |
|---|---|
| `E_PERM` | op not allowed for this role |
| `E_NOENT` | unknown product / handle / segment, or not owned by this connection |
| `E_EXISTS` | duplicate |
| `E_HASH` | claimed SHA-256 does not match the staged bytes (staging deleted), or wrong hash on ACK |
| `E_NOSPACE` | pressure Black, or the retention class quota is full |
| `E_STATE` | illegal lifecycle transition for this role |
| `E_POLICY` | policy signature, version or schema rejected |
| `E_INTERNAL` | malformed request, unknown op or field, internal failure |

### 6.2 Operations

| op | Roles | Request fields | Response fields | fd |
|---|---|---|---|---|
| `open_segment` | adapter | `stream_id`, `acq_id`, `ring?` (name, default = stream id) | `segment_id` | in: ring shm fd (once per ring per connection) |
| `append_frame` | adapter | `segment_id`, `frame` (88-byte header, bstr), `offset`, `len` (= `payload_bytes`) | `dup: true` if the frame was already stored | — (payload read from the mapped ring at `offset`) |
| `seal_segment` | adapter | `segment_id`, `reason` | `product_id` (last L0 product of the segment), if any | — |
| `begin_product` | plugin, pipeline | `type`, `level`, `acq_id`, `parents: {requires: [u64], derived_from: [u64]}`, `component?` | `handle` | out: staging fd (RW) |
| `commit` | plugin, pipeline | `handle`, `sha256` (32 B), `manifest_fields?` (§6.3) | `product_id` | — |
| `abort` | plugin, pipeline | `handle` | — | — |
| `put_ancillary` | supervisor | `acq_id`, `type` (`anc.*`), `records` (non-empty list of maps), `component?` | `product_id` | — |
| `query` | all | `filter: {acq_id?, type?, level?, state?, t_from?, t_to?}`, `limit` (≤ `query_limit_max`, 500) | `products: [summary]` (§6.4) | — |
| `open` | all | `product_id` | `manifest` (map), `manifest_cbor` (signed bytes) | out: object fd (RO) |
| `subscribe` | all | `topics: [committed, quarantined, state_changed, pressure]` | `topics` (accepted), `unsupported` | — |
| `set_state` | downlink, ground_cmd | `product_id`, `to`, `reason?`, `sha256?` (required for `ACKED`) | — | — |
| `set_priority` | pipeline, ground_cmd | `product_id`, `priority` (float), `reason?` | — | — |
| `tag_acquisition` | pipeline | `acq_id`, `tags: [str]` (e.g. `rejected_scene`) | — | — |
| `pin` / `unpin` | ground_cmd | `product_id` **or** `acq_id`, `reason?` | `products: [u64]` affected | — |
| `delete` | ground_cmd | `product_id` **or** `acq_id`, `reason?` | `products: [u64]` deleted | — |
| `apply_policy` | ground_cmd, supervisor | `policy_cbor` (bstr), `signature` (bstr, 64 B) | `policy_version` | — |
| `usage` | all | — | §6.5 | — |

- `frame:<stream>` subscriptions are served by the adapters (§5.2), not by the store, and come
  back in `unsupported`.
- **Plugins never call lifecycle ops.** They return *requests* (tags, priorities) that
  `oe-pipeline` applies with the pipeline role (M5 decision 1).

### 6.3 `manifest_fields` accepted by `commit`

Any other key → `E_INTERNAL`. Everything else in the manifest is filled by the store.

| Key | Type | Maps to manifest |
|---|---|---|
| `time` | `{start_ns, end_ns, time_base_version?}` | `time` |
| `config_hash` | str | `config_hash` |
| `cal_version` | str | `cal_version` |
| `footprint` | `[[lat, lon], ...]` | `footprint` |
| `priority` | float | `priority_initial` |
| `quality_flags` | `[str]` | `quality_flags` |
| `extra` | map | `extra` |
| `compression` | `none` \| `zstd` | `compression` |
| `producer_version` | str | `producer.version` |

### 6.4 Product summary (query results, `committed` events)

```yaml
product_id: u64        acq_id: u64          type: str            level: str
state: str             retention_class: str pinned: bool         drop_reason: str
state_mt: u64          priority: float      # current priority (mutable, journaled)
size: u64              sha256: str (hex)    start_ns: u64        end_ns: u64
quality_flags: [str]   parents: {requires: [u64], derived_from: [u64]}
```

### 6.5 `usage` response

```yaml
capacity: u64            # policy capacity_bytes, or statvfs when 0
usable: u64              # capacity minus reserve
reserve: u64             reserve_released: bool
used: u64                fill: float            # used / usable
by_class: {R0..R4: u64}  quotas: {R0..R4: float}
open_segment_bytes: u64  pressure: green|amber|red|black
journal_lag: u64         policy_version: u64    ack_backlog: u64   # products in TRANSMITTED
priority:                # CR-4 — the active policy's priority formula
  class_base: {R0..R4: float}
  weights: {plugin_score: float, age_per_hour: float}
  bounds: {min: float, max: float}
downlink:                # CR-5 — ack-loop values for oe-downlink
  ack_timeout_passes: int
  max_retries: int
evictions_by_reason: {reason: count}
products: u64            quarantined: u64       fs_free: u64       boot_count: u64
```

### 6.6 Events (on a subscribed connection)

Pushed as unsolicited maps (no `req_id`) with `event` naming the topic. A slow subscriber
misses events (counted); the store never waits.

| `event` | Fields |
|---|---|
| `committed` | `product` (summary, §6.4) |
| `state_changed` | `product_id, from, to, reason` |
| `quarantined` | `product_id, reason` |
| `pressure` | `level, from, fill` |

### 6.7 Lifecycle transitions by role

| Transition | Who |
|---|---|
| → `STORED` | store, at the journal `COMMIT` |
| `STORED → QUEUED`, `QUEUED → TRANSMITTING`, `TRANSMITTING → TRANSMITTED` | downlink |
| `TRANSMITTING → QUEUED`, `QUEUED → STORED`, `TRANSMITTED → QUEUED` (LOS, reconcile, ack timeout, NAK) | downlink |
| `TRANSMITTED → QUEUED` | ground_cmd |
| `TRANSMITTED \| TRANSMITTING \| QUEUED \| STORED → ACKED` (hash must match, M6 decision 4) | ground_cmd |
| `→ EVICTABLE` (with `drop_reason`), `EVICTABLE → DELETED` (tombstone kept) | store (policy engine, GC) |
| `→ DELETED` | ground_cmd `delete` (authenticated) |
| `→ QUARANTINED` | store (hash or manifest check failed) |

**Rules:** `downlink` can never set `ACKED`. R0 is never evicted, even after ACK. Pins override
every rule except Black.

---

## 7. IF-MAN: product manifest

**Status:** Frozen · **Encoding:** canonical CBOR; Ed25519 signature over the canonical CBOR of
every field except `signature` · **Path:** `manifests/<acq:016x>/<pid:016x>.cbor`.

The brief's `orbitedge-manifest --json` debug tool is not built yet; `tools/fsck.py` verifies
manifests.

| Field | Type | Filled by |
|---|---|---|
| `product_id` | u64 | store |
| `acq_id` | u64 | producer (`begin_product`) |
| `type` | str | producer |
| `level` | enum | producer |
| `parents` | `{requires: [u64], derived_from: [u64]}` | producer |
| `producer` | `{component, version, image_hash}` | store (+ `producer_version`) |
| `config_hash` | str | producer (sha256 of effective plugin config + policy version) |
| `cal_version` | str | producer |
| `time` | `{start_ns, end_ns, time_base_version}` | producer (store for L0/ANC) |
| `footprint` | `[[lat, lon], ...]` | optional, producer |
| `size` | u64 | store |
| `sha256` | bytes[32] | store (verified against the producer's claim) |
| `compression` | `none` \| `zstd` | producer |
| `retention_class` | `R0..R4` | store (§2.4) |
| `priority_initial` | float | producer; immutable (current priority lives in the index) |
| `quality_flags` | `[str]` | producer (L0: from frame flags) |
| `created` | `{mission_time_ns, boot_count}` | store |
| `extra` | map | producer (type-specific) |
| `signature` | bytes[64] | store |

**`extra` by type**

| Type | `extra` keys |
|---|---|
| L0 segments | `stream_id, frames, seq_first, seq_last, gaps, crc_errors, seal_reason, record_align, idx` |
| `anc.*` | `n_records` |
| `det.ships`, `alert.ship` | `n_detections, score` |
| `log.pipeline.step_failed` | `pipeline, step, plugin, reason` |
| others | plugin-defined (`score`, `cloud_fraction`, ...) |

**Ground verification:** Ed25519 with the onboard public key (`keys/dev/onboard_ed25519.pub`),
then SHA-256 of the reassembled object against `sha256`.

---

## 8. IF-DISK: store on-disk formats

**In short:** the files `oe-stored` writes. The layout and commit order are frozen; record and
segment details are Impl. The full walkthrough is in [storage.md](storage.md).

### 8.1 Layout

**Status:** Frozen

```
<store root>/                     /srv/orbitedge/store (dev: /tmp/orbitedge/store)
  journal/wal-<n>.log             append-only records (§8.2)
  index/index.db                  SQLite cache (§8.5)
  segments/<acq:016x>/<stream>/seg-<n>.bin + .idx   L0 (§8.3); the .bin IS the L0 object
  objects/<level>/<acq:016x>/<pid:016x>.bin         non-L0 objects
  manifests/<acq:016x>/<pid:016x>.cbor              signed manifests (truth)
  staging/                        wiped at boot
  quarantine/
  reserve/reserve.bin             fallocated; released only for R0 + journal at Black
  state/boot_count, state/policy.cbor
```

**Commit order (frozen)**

```
data → fsync → hash check → manifest → fsync → rename both → fsync parent dirs
     → journal COMMIT + fsync (commit point) → index.db transaction → committed event
```

### 8.2 Journal

**Status:** Frozen framing, Impl records · **Framing:** `[len u32 LE][crc32c u32 LE of the
CBOR][CBOR map]`. Replay stops at the first bad CRC and truncates the tail. Paths are relative
to the store root. Every record has `r`:

| `r` | Fields |
|---|---|
| `BOOT` | `boot_count` |
| `SEG_OPEN` | `product_id, stream_id, acq_id, n, bin` |
| `COMMIT` | `product_id, acq_id, type, level, object, manifest, size, manifest_size, sha256, rc, priority, created_mt, requires, derived_from, l0?: {stream_id, seq_last}` |
| `SEG_DROP` | `product_id, reason` |
| `QUARANTINE` | `product_id, reason` |
| `STATE` | `product_id, from, to, reason, by` (role), `mt` |
| `PRIORITY` | `product_id, priority, reason` |
| `TAG` | `acq_id, tags, mt` |
| `PIN` | `product_id, pinned, reason` |
| `PRESSURE` | `level, from, fill, mt` |
| `POLICY` | `policy_version, sha256` (of the policy CBOR), `by` |

### 8.3 L0 segments

**Status:** Impl (M3)

- **`seg-<n>.bin`:** append-only records, each **4096-byte aligned**:
  `[C2 frame header 88 B][payload][zero pad to a 4096 multiple]`. Written with `O_DIRECT` when
  supported. The product SHA-256 covers the `.bin` exactly as stored.
- **`seg-<n>.idx`:** one **56-byte** entry per frame:

| Off | Field | Type |
|---|---|---|
| 0 | `offset` | u64 (record offset in `.bin`) |
| 8 | `seq_first` | u64 |
| 16 | `seq_last` | u64 |
| 24 | `t_start` | u64 |
| 32 | `t_end` | u64 |
| 40 | `len` | u32 (payload bytes) |
| 44 | `flags` | u32 (frame quality flags) |
| 48 | `crc32c` | u32 (payload) |
| 52 | `entry_crc` | u32 (CRC32C of bytes 0–51) |

- **Sealed** at `segment_max_bytes` (default 256 MiB) or at the end of the acquisition.
- **Recovery** keeps records up to the last one whose idx entry and payload CRC both verify,
  and seals it as `truncated`.

### 8.4 Ancillary object

**Status:** Impl · **Encoding:** canonical CBOR `{type, acq_id, records: [map]}`. Records may
carry `mission_time_ns` and `time_base_version`; the manifest `time` spans their min/max.

### 8.5 `index.db`

**Status:** Impl (rebuildable cache) · SQLite, `PRAGMA journal_mode=WAL`, `synchronous=FULL`.
Never the truth: on an `integrity_check` failure (or any schema change) it is rebuilt from
`manifests/` plus the journal. Invariant I3: rebuilt == live (ignoring cache fields).

```sql
CREATE TABLE products (
  product_id INTEGER PRIMARY KEY,  acq_id INTEGER NOT NULL,   type TEXT NOT NULL,
  level TEXT NOT NULL,             state TEXT NOT NULL,       retention_class TEXT NOT NULL,
  priority_initial REAL NOT NULL,  priority_current REAL NOT NULL,
  size INTEGER NOT NULL,           sha256 TEXT NOT NULL,      -- hex
  start_ns INTEGER NOT NULL,       end_ns INTEGER NOT NULL,   time_base_version INTEGER NOT NULL,
  created_mt INTEGER NOT NULL,     boot_count INTEGER NOT NULL,
  object TEXT NOT NULL,            manifest TEXT NOT NULL,    -- paths relative to root
  quality_flags TEXT NOT NULL,     parents TEXT NOT NULL,     -- JSON
  pinned INTEGER NOT NULL,         drop_reason TEXT NOT NULL, state_mt INTEGER NOT NULL
);
CREATE INDEX products_acq   ON products(acq_id);
CREATE INDEX products_type  ON products(type);
CREATE INDEX products_state ON products(state);
```

| Columns | Source |
|---|---|
| identity, size, sha256, time, parents, flags, priority_initial, created | manifest |
| `state`, `state_mt`, `priority_current`, `pinned`, `drop_reason` | journal |

Deleted products keep their row and manifest (tombstone).

### 8.6 Signed mission policy

**Status:** Frozen (§6.8), bundle format Impl (M4)

| Item | Where / how |
|---|---|
| Source | `config/policy/mission-policy.yaml` |
| Signing | `tools/sign_policy.py` validates it (exact key set), encodes it as canonical CBOR and signs it with the dev Ed25519 key |
| Bundle | `build/policy/`, `state/policy.cbor`: canonical CBOR `{policy: bstr, signature: bstr}` |

```yaml
policy_version: 1                 # strictly increasing; identical re-send is idempotent
capacity_bytes: 0                 # 0 = statvfs
reserve_bytes: 268435456
quotas: {R0: 0.05, R1: 0.30, R2: 0.55, R3: 0.05, R4: 0.05}
pressure: {amber: 0.70, red: 0.85, black: 0.95}
rejected_scene_grace_s: 600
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

---

## 9. IF-PROD: product object formats

**Status:** Impl (M5 decision 3) · **In short:** rasters are OEA1 arrays, detections and logs
are canonical CBOR, previews are PNG.

### 9.1 OEA1 array container

Used for rasters, masks and quick-looks.

```
b"OEA1" | u32 LE header_len | canonical CBOR header | zero pad to 64-byte boundary | raw C-order data
header = {dtype: str, shape: [int], order: "C", meta: map}
dtype ∈ uint8 uint16 int16 uint32 int32 float32 float64 complex64
```

Self-describing, so readers (including the ground) memory-map the data in place without
knowing the producer.

### 9.2 Detections and alerts (canonical CBOR)

```yaml
# det.ships
detections: [ {id, az, rg, peak_az, peak_rg, n_px, snr_db, along_track_m, slant_range_m,
               lat: null, lon: null} ]          # lat/lon null until ANC geolocation (M7)
n_detections: int
cfar: {guard, train, pfa, alpha, cells}
quicklook: u64                                  # product_id of the input quick-look
grid: "quicklook (azimuth_ml, range)"

# alert.ship  (only when n_detections > 0)
detections: [...]          n_detections: int
chip_px: int               chip_dtype: "uint8"
chips: [bstr]              # chip_px × chip_px each, one per detection
quicklook: u64             scale: {db_lo, db_per_count}
```

Both carry `quality_flags: [geolocation_unavailable]` in the manifest while lat/lon are null.

### 9.3 Pipeline failure LOG (`log.pipeline.step_failed`)

```yaml
pipeline: str   step: str   plugin: str   reason: str   exit_code: int|null
inputs: [u64]   stderr_tail: str   mission_time_ns: u64
```

---

## 10. IF-PLUG: pipeline and plugin runner

**Status:** Impl (M5) · **Between:** `oe-pipeline` ↔ one `python -m orbitedge.pipeline.runner`
process per step. Pipeline DAGs (`config/pipelines/*.yaml`) and `plugin.yaml` are specified in
BRIEF §6.9.

**Job** (one CBOR map on the runner's stdin)

```yaml
plugin: str   plugin_version: str   entry: "module:function"   plugin_root: path
config: map   config_hash: str      acq_id: u64   inputs: [{product_id: u64}]
run_dir: path mission_time_ns: u64  gpu_mode: off|auto|on   mem_mb: int
rlimit_as: bool   cpu_threads: int   timeout_s: float   kind?: live
```

**Result** (one CBOR map on the fd named by `OE_RESULT_FD`)

```yaml
ok: bool
outputs: [ ... ]                 # products committed by the step
requests: {tags: [str], priorities: [{product_id, priority, reason}]}
metrics: {wall_s, maxrss_mb, ...plugin metrics}
backend: str                     # numpy | cupy
error?: str                      # when ok is false
```

- **Live plugins** (`kind: live`) stream stats maps back on the result fd, each framed
  `[u32 LE length][CBOR map]`, until stopped.
- The runner connects to the store as `plugin`; if it dies, the store aborts whatever it had
  staged.

---

## 11. IF-FC: flight computer

**Status:** Frozen (CR-3, CR-6) · **Transport:** UDP on localhost, one CBOR map per datagram,
`t` = message type. Each service listens on its own endpoint (§16); `oe-sim-fc` routes each
type to its consumers (`config/services/oe-sim-fc.yaml: routes`).

### 11.1 FC → onboard

| `t` | Rate | Routed to | Fields |
|---|---|---|---|
| `TIME` | 1 Hz + on every rate change | all | `mission_time_ns, time_base_version, fpga_offset_ns, fpga_drift_ppm, rate` (mission ns per wall ns; CR-3) |
| `ORBIT` | 1 Hz | supervisor | `mission_time_ns, r_ecef_m [3], v_ecef_mps [3], lat_deg, lon_deg, alt_m` |
| `ATTITUDE` | 10 Hz | supervisor | `mission_time_ns, q_ecef_body [4], frame: "ECEF", pointing: "NADIR"` |
| `ACQ_CMD` | on command | sim FPGA, adapters, store, supervisor, downlink (raw-hold, M7) | `acq_id, mode` (`SAR`/`MSI`), `scene, start_ns, end_ns`. Sent right after a fresh `TIME`; `start = now + lead`. Mission time runs at 1× from here until `acq_hold_ms` after `end` |
| `CONTACT_PLAN` | on change + every `publish_period_s` | downlink, sim link | `generated_ns, passes: [{pass_id, aos_ns, los_ns, rate_bytes_per_s, uplink_latency_ms}]` (next 24 h; ended passes kept for `history_s`) |
| `TC` | per uplinked TC | downlink (TC bridge) | `tc`: the ground telecommand map, unchanged (§12.3) |
| `LINK_STATUS` | `status_hz` + on change | downlink | `up, cut, pass_id` (CR-6; relayed from the link) |

### 11.2 Onboard → FC

| `t` | To | Fields |
|---|---|---|
| `REQ_NO_L0_ACQ` | `fc.rx_addr` | `active` (true at Red and Black), `pressure`, `source`. Sent on change and at 1 Hz |
| `REFUSE_ACQ` | `fc.rx_addr` | `active` (true at Black), `pressure`, `source` |
| `HK` | HK sink | §14 |
| `MODE` | `fc.rx_addr` | `mode` (`SAFE IMAGING DOWNLINK PROCESSING IDLE`), `reason`, `mission_time_ns`. Sent on change and at 1 Hz (M7) |

**Acquisition refusal.** While either signal is active, or the mode is SAFE, the FC refuses
acquisitions (every MVP acquisition records L0). A SAFE refusal replies
`{t: SIM_ACQUIRE_REFUSED, reason: SAFE}`.

**Mode precedence:** SAFE (latched: a critical child gave up, or operator) > IMAGING (inside an
acquisition window ± margin) > DOWNLINK (inside a pass) > PROCESSING (pipeline runs) > IDLE.

**HK forwarding (M7, Impl).** The FC HK sink keeps the latest frame per component and forwards
each as `{t: HK, hk}` to `routes.HK` (the supervisor: heartbeat watch, pipeline `running`) and
to `hk_debug_addr` (the console's DEBUG source). During a pass with the link locked it sends one
`HK_FRAME` per `hk_link.period_s` down the space link (§12.7).

### 11.3 Space-link relay (inside `oe-sim-fc`)

| In | Out |
|---|---|
| `fc.dl_rx_addr` ← `oe-downlink` datagrams | forwarded **unparsed** to `link.onboard_rx` |
| `fc.link_rx_addr` ← link | `ACK/NAK/PIN/UNPIN/DELETE/POLICY` → wrapped as `{t: TC, tc}`; `LINK_STATUS` → passed on; anything else counted (`uplink_other`) |

### 11.4 FC sim control port (`fc.ctrl_addr`)

**Status:** Impl, sim only

| Request | Reply |
|---|---|
| `{t: SIM_ACQUIRE, scene, after_ns?}` | `{t: SIM_ACQUIRE_OK, acq_id, mode, scene, start_ns, end_ns}` or `{t: SIM_ACQUIRE_REFUSED, reason}`. `after_ns` (M8): start no earlier than this mission time; oe-sim-fpga queues a window that starts after the running one ends (back-to-back acquisitions, oe-bench) |
| `{t: SIM_STATUS}` | `{t: SIM_STATUS_OK, mission_time_ns, rate, active, passes, mode, link_up, acquisitions}`; `acquisitions` (M9) = the last 24 commanded `{acq_id, mode, scene, start_ns, end_ns}`, oldest first |
| `{t: SIM_ADD_PASS, in_s, duration_s, rate_bytes_per_s, uplink_latency_ms?}` (mission seconds from now) | `{t: SIM_ADD_PASS_OK, pass_id, aos_ns, los_ns, rate_bytes_per_s, uplink_latency_ms}` |
| anything else / error | `{t: SIM_ERROR, err}` |

---

## 12. IF-DL / IF-TC: downlink, telecommands, ground control ports

**Status:** Frozen (ADR 0003, 0004) for §12.1–12.4; Impl for §12.5–12.9 · **Transport:** UDP,
one CBOR map per datagram.

### 12.1 Path

```
downlink: oe-downlink → fc.dl_rx_addr → (FC relay) → link.onboard_rx
          → (oe-sim-link: windows, rate cap, loss) → link.gw_addr (oe-ground-gw)
uplink:   gateway → link.ground_rx → (link, uplink_latency_ms) → fc.link_rx_addr
          → {t: TC} → oe-downlink
```

### 12.2 Onboard → ground packets

One CBOR map per UDP datagram (≤ 65 507 bytes).

| `t` | Fields |
|---|---|
| `MANIFEST` | `product_id`, `manifest_cbor` (signed manifest bytes) |
| `CHUNK` | `product_id, pass_id, idx, total, len, crc32c` (of `data`), `data` |
| `EOF` | `product_id`, `sha256` (32 B, whole object) |
| `HK_FRAME` | sent by the FC, not oe-downlink (§12.7) |

**Chunking**
- `C = downlink_protocol.chunk_bytes` = **61 440** (60 KiB, ADR 0003; same value both ends).
- `total = max(1, ceil(size / C))`; chunk `i` covers bytes `[i·C, min((i+1)·C, size))`.
- `C + 128` (CBOR overhead) must fit one datagram.

**Order**
- Per product: MANIFEST, then the chunks not yet sent, then EOF.
- Per pass: R0 first (alerts first within R0: `first_types: ["alert."]`), then the other
  products' manifests, then data by current priority; packed to
  `rate × (los − aos) × pass_fill` (0.9).

### 12.3 Ground → onboard telecommands

Every TC carries `hmac` = HMAC-SHA256(key, canonical CBOR of the map **without** `hmac`). Key:
32 raw bytes, `cmd_auth.hmac_key` (dev: `keys/dev/cmd_hmac.key`). Unknown type or bad MAC →
rejected, counted, `OE-DL-TC-AUTH`.

| `t` | Fields | Onboard action |
|---|---|---|
| `ACK` | `product_id, sha256, hmac` | `set_state(ACKED, sha256)` as ground_cmd; hash must match; a repeat ACK is harmless |
| `NAK` | `product_id, missing: [[from, to], ...], hmac` | Ranges inclusive, clamped to `[0, total)`, junk ignored; clears those bitmap bits and re-queues the product at the head of the pass queue. **`missing: []`** = resend MANIFEST + EOF only |
| `PIN` / `UNPIN` | `product_id` or `acq_id`, `reason?`, `hmac` | store `pin` / `unpin` |
| `DELETE` | `product_id` or `acq_id`, `reason?`, `hmac` | store `delete` (journaled); drops its transfer state |
| `POLICY` | `policy_cbor, signature, hmac` | store `apply_policy`; reloads ack values from `usage.downlink` |

**Ground side**

| Outcome after EOF | Gateway sends |
|---|---|
| Chunks missing | NAK of the missing ranges |
| Signature failure | `NAK []` |
| Hash failure | NAK of all chunks |
| Success | catalogue the product, then ACK |

**Ack timeout:** no ACK within `ack_timeout_passes` → probe (MANIFEST + EOF, not a full
resend); after `max_retries` the product is kept and flagged (`ack_overdue` in HK). Never
deleted. No anti-replay counter yet (known gap; every TC is idempotent).

### 12.4 Link status (CR-6)

`{t: LINK_STATUS, up: bool, cut: bool, pass_id: int|null}` from `oe-sim-link` to
`fc.link_rx_addr`, at `status_hz` (5) and on change. The downlink sends only while `up` and the
last status is younger than `link_status_timeout_ms` (1000).

### 12.5 Link sim control port (`link.ctrl_addr`)

**Status:** Impl, sim only

| Request | Reply |
|---|---|
| `{t: SIM_LINK_CUT, cut: bool}` | `{t: SIM_LINK_OK, ...status}` |
| `{t: SIM_LINK_SET, loss_pct?, uplink_loss_pct?}` | `{t: SIM_LINK_OK, ...status}` |
| `{t: SIM_LINK_STATUS}` | `{t: SIM_LINK_OK, ...status}` |

### 12.6 Downlink resume state

**Status:** Impl · **Path:** `downlink.state_path` (dev `/tmp/orbitedge/downlink/state.cbor`),
outside the store, written atomically (temp + fsync + rename + dir fsync) every
`checkpoint_ms`.

```yaml
v: 1
passes_completed: int
last_closed_pass: int|null
tx:
  <product_id>:
    size: u64   chunk_bytes: int   sha256: bytes[32]
    sent: bytes                  # bitmap, bit i = chunk i sent (LSB first within a byte)
    retries: int   transmitted_pass: int|null   probe: bool   resend: bool
    flagged: bool  chunks_sent: int
```

### 12.7 HK over the space link

**Status:** Impl (M7) · `HK_FRAME` is a third onboard → ground datagram, sent by the FC (not
oe-downlink) through the same link, at most `hk_link.max_bytes` (16 KiB) CBOR.

```yaml
t: "HK_FRAME"   seq: u64   mission_time_ns: u64   mode: str   # spacecraft mode (MODE)
components: { <name>: { mode, heartbeat, ts_mission_ns, age_ms,
                         fields?: map,          # dropped largest-first to fit (trimmed: true)
                         stale?: true } }       # no HK for hk_link.stale_s
```

- **Raw hold.** oe-downlink holds an acquisition's products (all but R0) out of the plan:
  - while it is still recording (ACQ_CMD window + `hold_raw.settle_s`);
  - while oe-pipeline reports runs for it (HK `active_acqs`, forwarded by the FC);
  - until its pipeline trigger has a derived product.

  The hold is bounded by `hold_raw.max_hold_s` (config, Impl).
- **Budget.** oe-downlink paces at `max(rate - hk_reserve_bytes_per_s, rate / 2)` so HK fits.
- **Gateway.** It counts frames (`hk_frames_rx`) and forwards them raw, plus
  `{t: GW_EVENT, event, product_id, ...}` for manifest / verified / verify_failed / ack / nak,
  to `ground_net.console_rx`.

### 12.8 Supervisor control port (`ground_net.supervisor_ctrl`)

**Status:** Impl, sim / test only

| Request | Reply |
|---|---|
| `{t: SUP_STATUS}` | `{t: SUP_STATUS_OK, mode, reason, safe_reason, children: {name: {state, restarts, pid, ...}}, fill, bridge}` |
| `{t: SUP_KILL, name, signal?: 9}` | `{t: SUP_OK}`; the exit then takes the normal restart path |
| `{t: SUP_SAFE, on, reason?}` | `{t: SUP_OK, safe}`; clearing also resets FAILED children |
| `{t: SUP_FILL, level: amber\|red\|black\|clear}` | `{t: SUP_OK}`; runs `oe-sim-fill`: junk L0 / L1 / R0 products at priority 0 until the pressure level; `clear` deletes them |
| error | `{t: SUP_ERROR, err}` |

oe-sim-fpga's control port (`ctrl_addr`) adds `{cmd: corrupt_next, stream}` (flip a byte of
the next block) next to `status`. The console's `POST /api/fault/{name}` maps onto these.

### 12.9 Console HTTP API (`ground_net.console_http`)

**Status:** Impl, ground / dev

| Method, path | Body / reply |
|---|---|
| `GET /` | The dashboard (static files sent `Cache-Control: no-cache`) |
| `GET /events` | SSE: `state` (snapshot, every `sse_period_s`) and `log` (one console event) |
| `GET /api/state` | Snapshot JSON: mission time and its source, mode, link, HK (LINK vs DEBUG), store, rings, pipeline, downlink, `acquisitions` (`footprint`, `commanded`, `on_ground`), `ships`, `alerts`, `story`, … |
| `GET /api/catalogue` · `GET /api/track` · `GET /files/<path>` | Ground catalogue items (newest first) · ground track `{past, future}` of `[lat, lon]` · catalogue files |
| `POST /api/fault/<name>` | `{ok, reply}`; `name` as in 12.8 (sim / ground test only) |
| `GET /api/story` | Demo narration (M9): `{active, step, total, title, say, look, manual, status, next_seq, ts_wall_ns}` |
| `POST /api/story` | JSON object with any of `active step total title say look manual status`; merged; another key → 400. A new step/title adds a `story` console event |
| `POST /api/story/next` | The presenter's **Next**: `next_seq += 1`; `oe-demo --manual` waits for it to change |

---

## 13. IF-GND: ground catalogue

**Status:** Frozen shape (§6.10), Impl fields · **Written by:** `oe-ground-gw`, one directory
per verified product.

```
ground_data/catalogue/
  index.jsonl                               one line per verified product
  <acq:016x>/<pid:016x>/
    data.<png|oea|cbor|bin>                 the verified object
    manifest.cbor                           signed manifest as received
    item.json                               STAC-like item
    preview.png                             L1 rasters, RGB preview, alert chip mosaic
```

**`item.json`**

```yaml
stac_version: "1.0.0"
type: Feature
id: "<pid:016x>"
geometry: GeoJSON Polygon from manifest footprint (lon, lat), or null
properties:
  product_id, acq_id, product_type, level, retention_class,
  start_datetime, end_datetime, created_mission,      # ISO 8601 from mission time
  producer, config_hash, cal_version, priority_initial, quality_flags, extra,
  verified: true, received (ISO wall time), pass_ids: [int]
assets:
  data:    {href, size, sha256 (hex), ...}
  preview: {href: preview.png, format: png}           # when generated
lineage: {requires: [u64], derived_from: [u64]}
```

**`index.jsonl` line:** `{id, product_id, acq_id, type, level, path, received, preview: bool}`.

---

## 14. IF-HK: housekeeping

**Status:** Frozen · **Transport:** every process sends one CBOR map per second over UDP to
the FC HK sink (`supervisor.yaml: hk_addr`, passed as `OE_HK_ADDR`).

```yaml
component: str      pid: int        mode: str       heartbeat: u64
ts_wall_ns: u64     ts_mission_ns: u64|null
fields: map         # component-specific counters
```

**`fields` per component** (as implemented at M7–M8)

| Component | Fields |
|---|---|
| oe-stored | `capacity, usable, reserve, reserve_released, quotas, journal_lag, ack_backlog, fs_free` (M7, from `usage`), `used, fill, pressure, storage_amber, by_class, evictions_by_reason, quarantined, products, frames, dup_frames, l0_bytes, open_segments, staged, commits, hash_mismatch, aborts, journal_records, recovery_ms, boot_count, policy_version, connections, events_dropped, stale_appends_dropped` |
| oe-sim-fpga (ring producer) | per stream: `blocks_dropped`, `locked` (ring held in RAM by `mlock`), ... |
| adapters | `stream, ring_attached, producer_alive, producer_age_ms, retiring, slots_reclaimed, rings_replaced, frames_discarded, fill, held_slots, frames, gaps, missing_blocks, crc_errors, orphans, truncated`, ... |
| oe-pipeline | `active_acqs` (M7), `running, failed, last_latency_ms, store_connected, live: {plugin: stats}` + run counters |
| oe-downlink | `pass_id, in_pass, link_up, bytes_sent, budget, queue_depth, waiting, passes_completed, ack_overdue, packets_sent, bytes_sent_total, chunks_sent, chunks_resent, manifests_sent, eofs_sent, acks, naks, tc_rejected, tc_errors, tc_applied, ack_timeouts, send_blocked, store_errors, tc_held, held, store_connected, time_valid` |
| oe-sim-link | `down_rx, down_tx, down_bytes, down_drop_closed, down_drop_loss, down_drop_rate, down_send_errors, up_rx, up_tx, up_drop_closed, up_drop_loss` |
| oe-sim-fc | `passes, sc_mode, link_up, lat_deg, lon_deg, hk_frames: {sent, trimmed, ...}, relay: {dl_packets, dl_bytes, dl_send_errors, tc, link_status, uplink_other}`, ... |
| oe-supervisor | `mode`, per child `state, restarts`, bridge counters, `sys: {ram_used_mb, ram_total_mb, cpu_pct, load1, temps: {zone: °C}}` (M8, `/proc` + `/sys/class/thermal`) |
| oe-ground-gw | ... `hk_frames_rx, console_send_errors` |

**Gaps against BRIEF §6.12**
- `write_rate` is not computed.
- GPU load is not in HK: tegrastats is sampled by oe-bench only; the supervisor reads `/proc`
  and the thermal zones.

---

## 15. Contract change log

| CR | Gate | Change | Status |
|---|---|---|---|
| CR-1 | M1 | Block header is **72 bytes** (the brief's "80" was a typo) | Accepted |
| CR-2 | M1 | Optional `sample_fmt = 3 (I8Q8)` for SAR CAL | Deferred |
| CR-3 | M2 | `rate` field in `TIME` | Accepted |
| — | M2 | Live-subscriber protocol (§5.2) | Accepted |
| CR-4 | M5 | `usage.priority` (policy priority formula) | Proposed, awaiting review |
| CR-5 | M6 | `usage.downlink {ack_timeout_passes, max_retries}` | Proposed, awaiting review |
| CR-6 | M6 | `LINK_STATUS {up, cut, pass_id}` in the FC ICD | Proposed, awaiting review |
| CR-7 | M7 | `MODE {mode, reason, mission_time_ns}` exchanged; `HK_FRAME` on the space link; `{t: HK, hk}` forwarding | Proposed, awaiting review |
| CR-8 | M7 | Store HK adds the `usage` capacity / quota / backlog fields | Proposed, awaiting review |

Implementation decisions that shape interfaces without changing a frozen contract are in the
"Decisions for review" sections of `docs/gates/M2.md` to `M7.md`, and ADRs 0001–0004.

---

## 16. Endpoint map

Dev defaults. All UDP on `127.0.0.1` unless noted; tests remap every port
(`tests/integration/chain.py`).

**UDP ports**

| Endpoint | Port | Purpose |
|---|---|---|
| HK sink | 52001 | all → FC |
| `fc.ctrl_addr` | 52002 | FC sim control |
| `fc.rx_addr` | 52003 | store → FC pressure signals |
| `fc.dl_rx_addr` | 52004 | downlink → FC relay |
| `fc.link_rx_addr` | 52005 | link → FC (TCs, LINK_STATUS) |
| oe-sim-fpga | 52010 | FC inbound |
| oe-adapter-sar / -msi | 52011 / 52012 | FC inbound |
| oe-stored | 52013 | FC inbound |
| oe-supervisor | 52014 | FC inbound (FC bridge) |
| oe-pipeline | 52015 | FC inbound |
| oe-downlink | 52016 | FC inbound |
| oe-sim-link | 52017 | FC inbound (TIME, CONTACT_PLAN) |
| `link.onboard_rx` | 52020 | FC → link |
| `link.ground_rx` | 52021 | ground → link |
| `link.ctrl_addr` | 52022 | link sim control |
| `ground_net.supervisor_ctrl` | 52023 | supervisor control (fault injection) |
| oe-sim-fpga `ctrl_addr` | 52024 | FPGA sim control (was 52020: clashed with the link, M7) |
| `link.gw_addr` | 52030 | link → ground gateway |
| `hk_debug_addr` | 52040 | FC → console (DEBUG HK, not the space link) |
| `ground_net.console_rx` | 52041 | gateway → console (HK_FRAME, GW_EVENT) |

**Other endpoints**

| Endpoint | Where | Purpose |
|---|---|---|
| `ground_net.console_http` | 0.0.0.0:8080 (TCP) | oe-console web UI, SSE |
| Store API | `run_dir/stored-<role>.sock` | UDS |
| Live frames | `run_dir/adapter-<stream>.sock` | UDS |
| Rings | `/dev/shm/oe_ring_<stream>` | shm |
