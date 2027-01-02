# Memory utilization on the Jetson

How OrbitEdge uses the memory of the **Jetson AGX Orin 64 GB** developer kit: **which part** of the software takes
memory, **how much**, **for what job**, **when** it takes it, and **when** it gives it back.
Every figure is for the **Jetson profile** (`jetson` in `config/services/*.yaml`): sensors at
full rate (`rate_scale: 1.0`), rings at the contract maximum, up to 4 acquisitions processed at
once, GPU on when available (`gpu_mode: auto`).

Figures come from the config and the code. Sizes marked *est.* are estimates, not measurements;
the bench run on the board (`oe-bench`, [deployment.md](deployment.md)) will replace them.

**Contents**
1. [At a glance](#1-at-a-glance)
2. [The 64 GB, mapped out](#2-the-64-gb-mapped-out)
3. [Kinds of memory used](#3-kinds-of-memory-used)
4. [When memory is taken and returned](#4-when-memory-is-taken-and-returned)
5. [The fast path: sensor rings](#5-the-fast-path-sensor-rings)
6. [Service by service](#6-service-by-service)
7. [Limits and guards](#7-limits-and-guards)
8. [Faults in shared memory, and how they are handled](#8-faults-in-shared-memory-and-how-they-are-handled)
9. [GPU and unified memory](#9-gpu-and-unified-memory)
10. [Peak budget](#10-peak-budget)
11. [Measuring it](#11-measuring-it)

---

## 1. At a glance

- **One pool.** The Orin's CPU and GPU share the same 64 GB of RAM (LPDDR5, 204.8 GB/s).
  Everything below draws from it.
- **The big blocks are taken once, at startup.** The two sensor rings (~1.14 GiB in `/dev/shm`)
  are created when the system starts and reused until it stops.
- **The fast path allocates nothing per block.** Sensor data is written into a ring slot, read
  in place by the adapter and the store, and the slot is reused.
- **Processing is the largest user, and it is capped.** Each plugin step is a separate process
  with its own limit (up to 3 GiB); at most 4 acquisitions are processed at once.
- **Sharing is crash-safe.** Each slot has one owner at a time; a crash on either side of a
  ring neither shrinks it, nor stalls it, nor stores the wrong bytes (§8).
- **Everything is returned automatically.** C++ objects free what they hold when they go away
  (RAII); a plugin's whole memory goes back to the system when its process exits.
- **Planned peak ≈ 15.5 GiB** for OrbitEdge, about a quarter of the board; the rest is left for
  JetPack, the file cache and future model-based plugins (§10).
- **RAM is not the limit on the rings.** The ring contract allows at most 256 slots
  (`OE_MAX_SLOTS`), so the rings stop at ~1.14 GiB however much RAM there is (§5).

```
┌──────────────────────── Jetson AGX Orin — 64 GB shared by CPU and GPU ─────────────────────────┐
│ JetPack  │ rings   │ services │ plugin steps │            free / file cache                      │
│ OS ~3 GB │ 1.1 GiB │ ~0.6 GiB │ ≤ 13.5 GiB   │  ~45 GiB: headroom for models, TensorRT, cache    │
│ always   │ always  │ always   │ processing   │                                                   │
└────────────────────────────────────────────────────────────────────────────────────────────────┘
```

---

## 2. The 64 GB, mapped out

| Block | Owner | Size (Jetson) | Present |
|---|---|---|---|
| **Sensor rings** in `/dev/shm` | `oe-sim-fpga` creates; adapters and `oe-stored` map | **~1.14 GiB** | Always, from startup |
| **Scene replay buffer** | `oe-sim-fpga` | 112 MiB (MSI) or 33 MiB (SAR) | During an acquisition only (simulator) |
| **Store working memory** | `oe-stored` | ~10 MiB + ~a few KB per stored product *est.* | Always |
| **Plugin steps** | `oe-pipeline` children | up to 3 GiB each, 4 runs at once | While an acquisition is processed |
| **Live plugin** (`live_stats`) | `oe-pipeline` child | ≤ 512 MiB | Always |
| **Python services** | downlink, supervisor, FC sim, pipeline, ground (one box) | tens of MB each *est.* | Always |
| **GPU buffers** (CuPy) | `sar_quicklook` | ~0.5–1 GiB *est.* | During SAR processing, if CuPy is installed |
| **File cache** | Linux kernel | Whatever is free | Reclaimed automatically when needed |

---

## 3. Kinds of memory used

```
  STACK                 HEAP                    SHARED MEMORY            FILE CACHE
  ┌─────────┐          ┌─────────────┐          ┌──────────────┐         ┌───────────────┐
  │ local   │          │ new / vector│          │ /dev/shm     │         │ kernel keeps  │
  │ values  │          │ make_unique │          │ ring buffers │         │ recently used │
  │ (bytes) │          │ (KB – GB)   │          │ (hundreds MB)│         │ file pages    │
  └─────────┘          └─────────────┘          └──────────────┘         └───────────────┘
  freed when the       freed by the owning      freed when the ring is   reclaimed by the
  function returns     object (RAII) or when    unmapped and removed     kernel on demand
                       the process exits
```

| Kind | Used for in OrbitEdge | Example |
|---|---|---|
| **Stack** | Short-lived values inside a function | The 56-byte index entry built for each L0 frame |
| **Heap** | Messages, records, objects, plugin arrays | CBOR messages, journal records, the store's product map, NumPy arrays |
| **Shared memory** | Sensor data between processes, without copying | The SAR and MSI rings |
| **Aligned heap** | Buffers that the disk reads directly (`O_DIRECT`) | The store's 4096-aligned write buffer |
| **GPU memory** | SAR focusing on the GPU (CuPy) | The echo cube during `sar_quicklook` |
| **File cache** | Recently written or read files | Products being downlinked (`pread`) |

---

## 4. When memory is taken and returned

```
 boot ──► startup ──► acquisition ──► processing ──► downlink pass ──► … ──► shutdown
   │         │              │               │               │                    │
   │    rings created   scene loaded    plugin steps     60 KiB reads      rings removed,
   │    (1.14 GiB)      (sim, ≤112 MiB) (≤ 3 GiB each)   per chunk         everything freed
   │    store state     write buffer    exit = all       (file cache)
   │    replayed        (≤ 3.5 MiB)     returned
```

| Phase | Taken | Returned |
|---|---|---|
| **Startup** | Rings (1.14 GiB); store state replayed from the journal (one journal file of ≤ 64 MiB in memory at a time); SQLite cache; each service's base memory | — |
| **Acquisition** | Scene replay buffer (simulator); store write buffer for each open segment | Scene buffer when the replay ends; write buffer when the segment is sealed |
| **Processing** | Each plugin step's arrays (up to its cap); GPU buffers for SAR | **All of it** when the step's process exits |
| **Downlink** | One 60 KiB chunk read at a time; open file handles for products in the pass | Handles closed at LOS |
| **Steady state** | Small messages: KB each, created and freed within milliseconds | Immediately |
| **Shutdown** | — | Rings unmapped and removed; every object's destructor runs |

**The rule:** memory that is large is taken **once** (rings) or **per job in its own process**
(plugins). Nothing large is allocated per sensor block.

---

## 5. The fast path: sensor rings

### How big, and why

```
ring size = slot size × slot count

slot size  ≥ 72-byte header + largest block      (fits the biggest block)
slot count ≥ 8 s × blocks per second             (floor: holds 8 seconds of data)
slot count ≤ 256                                 (OE_MAX_SLOTS, frozen ring contract)
```

| Ring | Largest block | Slot size | Blocks/s | 8 s floor | Slots | Holds | Size |
|---|---|---|---|---|---|---|---|
| **SAR** (`sar0`) | 256 lines × 32 × 130 B = 1,064,960 B | 1,114,112 B | 5000 / 256 = 19.5 | 156.3 | **256** | **13.1 s** | **272 MiB** |
| **MSI** (`msi0`) | 128 lines × 7 bands × 2048 px × 2 B = 3,670,016 B | 3,674,112 B | 1960 / 128 = 15.3 | 122.5 | **256** | **16.7 s** | **897 MiB** |
| | | | | | | **Total** | **~1.14 GiB** |

Why a buffer at all: the store can restart, or the disk can pause, for a few seconds without
losing data. 8 s is the floor (`min_buffer_s`; `oe-sim-fpga` warns below it). On the 64 GB board
the rings are sized to the contract maximum instead, because the store sits on the **eMMC**,
whose write stalls are longer than an NVMe's; the extra 0.5 GiB costs nothing on this board.
Values: `rings:` in `config/services/common.yaml`, Jetson profile.

**Why not bigger.** 30 s would need ~585 SAR slots. `OE_MAX_SLOTS` is 256 in the frozen ring
contract (`contracts/include/oe/ring.h`), so that needs a contract change, requested in
[gates/M8.md](gates/M8.md). A buffer only buys time: if the eMMC's sustained write speed is below
the sensor rate (~77 MB/s), no ring size prevents drops in a long acquisition. The ingest bench
(`bench-ingest.sh --jetson`) answers that.

### Who takes it, when, how

| Part of the program | Call | When |
|---|---|---|
| `oe-sim-fpga` → `ShmRing::create` ([shm_ring.cpp](../cpp/common/src/shm_ring.cpp)) | `shm_open` + `ftruncate` + `mmap(MAP_SHARED)` | At startup, once per stream |
| Adapters → `ShmRing::attach` | `shm_open` + `mmap` | When the adapter starts |
| `oe-stored` → `RingMap` ([main.cpp](../cpp/stored/src/main.cpp)) | `mmap` of the fd the adapter passes (read-only) | Once per ring per adapter connection |
| Live plugins | `mmap` of the fd in the adapter's `HELLO` | When they subscribe |

All of them see the **same physical memory**: 1.14 GiB in total, not per process.

### The life of one slot (zero allocation)

```
           ┌──────────── free list ◄──────────────────────────────────┐
           ▼                                                          │
 oe-sim-fpga takes a free slot ─► writes block ─► completion queue    │
                                                       │              │
                                                       ▼              │
                                       adapter reads it in place      │
                                       refcount = store + live subs   │
                                          │                  │        │
                                          ▼                  ▼        │
                          oe-stored copies it into     live_stats reads│
                          its aligned buffer, writes   it in place     │
                          to disk (O_DIRECT)                │          │
                                          │                  │        │
                                          └── release ───────┴── refcount 0 ─┘
```

- **One copy only:** the store copies the frame into its 4096-aligned buffer so the disk can
  take it straight from memory (`O_DIRECT`, no file cache).
- **Ring full:** the FPGA drops the whole new block and counts it. It never waits and never asks
  for more memory.

### Released

When the processes stop: each one unmaps its view, and `oe-sim-fpga` removes the shm object.

---

## 6. Service by service

### `oe-sim-fpga` (C++, simulator)

| What | Part of the code | Size | Taken | Released |
|---|---|---|---|---|
| Two rings | `ShmRing::create` | 1.14 GiB (shared) | Startup | Shutdown |
| Scene being replayed | `load_scene` → `std::vector` ([sim_fpga/main.cpp](../cpp/sim_fpga/main.cpp)) | MSI scene 112 MiB, SAR scene 33 MiB | Start of each acquisition (`replay`) | When the replay ends (`unique_ptr` goes out of scope) |
| Stream state, queues | `make_unique<StreamState>` | KB | Startup | Shutdown |

The scene buffer exists only because the FPGA is simulated: a real FPGA streams from the sensor.

### `oe-adapter-sar` / `oe-adapter-msi` (C++)

| What | Part of the code | Size | Taken | Released |
|---|---|---|---|---|
| Ring view | `ShmRing::attach` | (shared, counted above) | Startup | Shutdown |
| Socket receive buffers | `seq_recv` → `std::vector` ([net.cpp](../cpp/common/src/net.cpp)) | 64 KiB, reused | First message | Shutdown |
| Frame headers, refcounts | per slot | bytes per slot | Startup | Shutdown |
| Subscriber list | `subs_` | KB | Per subscriber | When it disconnects |

The adapter never copies sensor payloads; it passes offsets into the ring.

### `oe-stored` (C++)

| What | Part of the code | Size | Taken | Released |
|---|---|---|---|---|
| Ring views | `RingMap` | (shared) | Adapter connects | Adapter disconnects |
| **Aligned write buffer** | `SegmentWriter::append` → `posix_memalign` ([segment.cpp](../cpp/stored/src/segment.cpp)) | One frame: ≤ 3.5 MiB per open segment | First frame of a segment; grown if a bigger frame arrives | Segment sealed |
| Journal file during boot replay | `Journal` → `read_file` ([journal.cpp](../cpp/stored/src/journal.cpp)) | ≤ 64 MiB, one file at a time | Boot | After that file is replayed |
| **Product state** | `committed_`, `ps_`, `children_`, `acq_tags_` ([store.hpp](../cpp/stored/include/oe/stored/store.hpp)) | ~a few KB per product *est.* | Startup (journal replay), then per commit | Never shrinks while running (DELETED products keep a small record) |
| SQLite page cache | `index_db.cpp` (SQLite default) | ~2 MiB | Startup | Shutdown |
| Per-client outbound queue | `Conn::out` | ≤ 1024 messages (`max_pending_events`) | As events queue | As the client reads them |
| Receive buffer | `seq_recv` | 64 KiB, reused | Per read loop | — |
| Reserve file | `posix_fallocate` | 256 MiB **on disk**, not RAM | Startup | Released at Black for R0 |

**At boot** the store reads each journal file whole (`read_file`, at most 64 MiB:
`journal_max_bytes`), replays it, and frees it before the next file. Open L0 segments are
recovered by reading their small `.idx` file and then one frame at a time (`pread`). Products
are never loaded into memory.

### `oe-pipeline` and plugin steps (Python)

Each plugin step runs in **its own process**. The runner sets the memory cap (`RLIMIT_AS`) on
itself before NumPy loads, so a step that tries to take more fails cleanly instead of starving
the board.

| Plugin | Cap (`mem_mb`) | Main working set | Taken | Released |
|---|---|---|---|---|
| `msi_l1` | 3 GiB | 117 MiB uint16 raw → 235 MiB float32 cube + a registered copy | Step start | Step process exits |
| `sar_quicklook` | 3 GiB (**no cap when the GPU is used**, §9) | 256 MiB complex64 echo cube + chunk temporaries | Step start | Step process exits |
| `cloud_screen` | 1.5 GiB | The L1 cube + a bit mask | Step start | Step process exits |
| `ship_detect` | 1 GiB | The quick-look image + CFAR maps | Step start | Step process exits |
| `prioritiser` | 768 MiB | Product summaries | Step start | Step process exits |
| `live_stats` (live) | 512 MiB + its ring mappings (~1.15 GiB, added by `oe-pipeline`) | Counters; reads frames in the ring | Pipeline start | Pipeline stops |
| `oe-pipeline` itself | — | DAGs, run bookkeeping *est.* tens of MB | Startup | Shutdown |

Plugins read products through a file descriptor from the store and write outputs straight into
a staging file, so product bytes are never held twice.

### `oe-downlink`, `oe-supervisor`, `oe-sim-fc` (Python)

| Service | What it holds | Size | Released |
|---|---|---|---|
| `oe-downlink` | Plan, chunk bitmaps, one chunk being sent (`pread`, 60 KiB), open product fds and manifests for the pass | KB–MB | fds closed at LOS |
| `oe-supervisor` | Child table, latest HK per component, orbit/attitude buffer for ancillary products | MB *est.* | Shutdown |
| `oe-sim-fc` | Clock, contact plan, last 24 acquisitions, latest HK per component | MB *est.* | Shutdown |

### Ground services (one-box demo only)

In the one-box setup `oe-sim-link`, `oe-ground-gw` and `oe-console` also run on the Jetson; in
the two-box setup they move to the laptop. The gateway writes arriving chunks into a sparse
`.part` file **on disk**, so reassembly does not hold products in memory.

---

## 7. Limits and guards

| Guard | Value (Jetson) | Protects against |
|---|---|---|
| Ring size fixed at startup | 1.14 GiB (256 slots each, the contract maximum) | The fast path growing without bound; a full ring drops the newest block |
| Per-step memory cap (`RLIMIT_AS`) | `mem_mb` per plugin; 2 GiB default | One plugin starving the board |
| Parallel runs (`max_parallel_runs`) | 4 (2 in dev) | Too many plugin steps at once |
| GPU steps at once (`gpu_concurrency`) | 1 | Two GPU plugins fighting over GPU memory |
| Store event queue (`max_pending_events`) | 1024 per client | A slow client making the store grow; extra events are dropped and counted |
| Query result cap (`query_limit_max`) | 500 summaries | Large query replies |
| Store pressure levels | Amber 70%, Red 85%, Black 95% | Disk, not RAM: full storage stops acquisitions before it can back up the rings |

---

## 8. Faults in shared memory, and how they are handled

Four processes touch the same ring memory at once: `oe-sim-fpga` writes it; the adapter,
`oe-stored` and `live_stats` read it. This section lists everything that can go wrong with
that sharing, and what stops it from doing damage.

### The one rule behind all of it

**Every slot has exactly one owner at a time, and only the owner may write it.**

```
        FPGA owns it                 adapter owns it                  free list
 take_free ──► write block ──► post ──► read, count references ──► release ──► (FPGA again)
                                          │
                              store + live_stats read it (read-only),
                              each holding one reference until done
```

- The ring has no locks. Each of its counters has exactly one writer, so a crashed process
  can never leave a lock held and freeze the others.
- The FPGA never waits. If no slot is free, it drops the new block and counts it.
- Nobody except the FPGA can write ring memory: everyone else maps it **read-only**.

### At a glance: what is covered

| Kind of fault | Handled by | Section |
|---|---|---|
| Two processes using one slot at the same time | Ownership + reference counts | [A](#a-sharing-the-memory-safely) |
| A process crashes or restarts | Reclaim, ring switch, stale-append guard | [B](#b-when-a-process-crashes) |
| Data in a slot is wrong or missing | CRC, sequence numbers, flags | [C](#c-when-the-data-itself-is-bad) |
| Memory runs short or is swapped out | Reserve at start, lock in RAM | [D](#d-when-memory-runs-short) |

### A. Sharing the memory safely

| What could happen | What it would cause | How it is prevented |
|---|---|---|
| **Half-written block is read** | A corrupt frame is stored | The FPGA publishes a slot only after writing all of it (release/acquire memory ordering) |
| **FPGA overwrites a slot still being read** | Silent corruption | The FPGA writes only slots on the free list; the adapter frees a slot only when its reference count reaches 0 |
| **Store or plugin writes into the ring** | The live data path is corrupted | They get a read-only mapping (`PROT_READ`); `live_stats` gets a read-only fd of the exact ring the adapter uses |
| **A slow or hung plugin keeps slots** | The ring fills; blocks are dropped | After `frame_deadline_ms` (2 s) the adapter takes its reference back (`OE-ADPT-REVOKE`) |
| **A slot is released twice** | Two writers in one slot | The reference count refuses to go below 0 (`refcount_underflow` logged) |
| **A queue overflows** | Entries overwritten | At most 256 entries can be outstanding, and each queue has 256 places |
| **Attaching to a ring that is half set up** | Garbage sizes are trusted | Magic number and version checked on attach; not ready yet → try again |
| **Ring and reader disagree on size or version** | Reading past the end | Sizes are checked against the mapping; a mismatch is refused |
| **Another account reads or writes the ring** | Tampering | The ring is mode 0660, group `oe-sensor` only |

### B. When a process crashes

| Who crashes | What would go wrong | What happens now | Data lost |
|---|---|---|---|
| **The store** | Frames it had not confirmed | The adapter keeps holding those slots, resends the frames when the store is back, and the store recovers its open segment | None if it is back within the ring buffer (13–17 s) |
| **The adapter** | The slots it held would be lost for good: the ring would run smaller until the FPGA restarts | The restarted adapter finds slots that are neither free, queued nor its own, checks twice 50 ms apart while the FPGA's heartbeat moves, and returns them (`OE-ADPT-RECLAIM`) | The blocks the dead adapter held |
| **The adapter, while the store is still busy** | The store could read a dead adapter's queued request *after* its slot was reclaimed and refilled, and store the wrong bytes | The store checks that the adapter is still connected before reading a slot; if it has hung up, the request is dropped (`OE-STORE-STALE`) | Those same blocks (not stored wrongly) |
| **The FPGA** | On restart it creates a new ring under the same name; the adapter would keep reading the old, dead one and no data would arrive again | Every 500 ms the adapter checks that the name still points to its ring. If not, it delivers what the old ring holds, seals those segments (`ring_replaced`), then switches (`OE-ADPT-RING`) | Only blocks in flight inside the FPGA when it died |
| **A live plugin** | Its slots stay referenced | Its socket closes; the adapter releases everything it held | None (it only reads) |
| **The whole board** | Rings are in RAM | Lost with everything else in RAM; the store recovers from disk at boot | The blocks in the rings |

The last column is why the store should come back quickly: **the ring buffer is the only
place unsaved data survives a crash.**

### C. When the data itself is bad

| What could happen | How it is caught | What is done |
|---|---|---|
| **Bit flip or corrupt payload** | CRC32C over every block | Kept and flagged `crc_error` (`OE-ADPT-CRC`) |
| **Block shorter than its header says** | Size check | Flagged `truncated` |
| **Blocks missing** (dropped by a full ring) | Sequence numbers | The next block is flagged `gap_before`; the number missing is logged (`OE-ADPT-GAP`) |
| **Block outside every acquisition** | Time check against the commanded windows | Kept and flagged `orphan` |
| **Sequence restarts after an FPGA restart** | The adapter resets its counter with the new ring | Not reported as a false gap |

Bad data is **kept and labelled, never hidden or silently dropped**: the ground decides.

### D. When memory runs short

| What could happen | What it would cause | How it is prevented |
|---|---|---|
| **`/dev/shm` too small** | The FPGA would crash (SIGBUS) at its first write, in the middle of an acquisition | Every page is reserved when the ring is created (`posix_fallocate`): it fails **at startup** with a clear message instead |
| **Ring pages swapped out** (JetPack enables compressed swap, zram) | Delays on the fast path | The FPGA locks the rings in RAM (`mlock`, `rings.lock_memory: true` on the Jetson; `LimitMEMLOCK=infinity` in the systemd unit). If refused, it logs `OE-RING-LOCK` and carries on |
| **Ring full because the disk is slow** | Blocks dropped | Dropped at the FPGA, counted and flagged (above). A bigger ring only delays this: see §5 |
| **A plugin uses too much memory** | The board runs out | Each step has its own cap (`RLIMIT_AS`, §7) |

### How it is tested

| Test | What it proves |
|---|---|
| `Ring.*` in `cpp/tests/test_ring.cpp` | Ownership across threads; a crashed reader's slots are found exactly; a re-created ring is detected; pages are reserved at creation |
| `test_adapter_crash_while_holding_slots_then_ring_is_reclaimed` | kill -9 the adapter while it holds every slot: all 6 slots come back and the next acquisition arrives complete, with no new drops |
| `test_fpga_restart_recreates_ring_and_adapter_switches_to_it` | kill -9 the FPGA mid-acquisition: what was delivered is intact and sealed, and the next acquisition arrives complete on the new ring |
| `test_store_does_not_read_appends_from_an_adapter_that_hung_up` | The store discards a dead adapter's queued request instead of reading the slot |
| M2 chain tests, M3 store-kill suite | Full ring, CRC faults, revoked subscribers, store killed mid-acquisition |

The fault tests are in `tests/faults/test_ring_faults.py`; each one fails on the code before
these fixes.

### Not covered

- **The blocks a crashed adapter held are lost.** The new adapter does not know which ones
  they were, so the next segment does not carry a `gap_before` flag; the missing sequence
  numbers are visible between segments.
- **A `live_stats` read can race a reclaim** for a moment after an adapter crash. It only
  counts statistics, and it reconnects within a second.
- **Reclaim assumes the FPGA holds a slot only for one block copy** (milliseconds, far under
  the 50 ms check). It reclaims nothing while the FPGA's heartbeat is not moving.

---

## 9. GPU and unified memory

```
        discrete GPU (PC)                          Jetson Orin (unified)
  ┌──────────┐  PCIe  ┌──────────┐            ┌──────────────────────────────┐
  │ CPU RAM  │◄──────►│ GPU VRAM │            │   64 GB LPDDR5, one pool     │
  └──────────┘  copy  └──────────┘            │   CPU ◄──── same RAM ────► GPU│
                                              └──────────────────────────────┘
```

- **Only `sar_quicklook` uses the GPU**, through CuPy (if JetPack's CuPy is installed). CuPy
  takes GPU memory with `cudaMalloc` through its memory pool and keeps it until the step's
  process exits.
- **GPU memory comes out of the same 64 GB** as everything else. The AGX Orin's GPU (2048 CUDA
  cores) can in principle use most of it; nothing in OrbitEdge comes close.
- **No memory cap for GPU steps.** CUDA reserves a very large virtual address range, which an
  `RLIMIT_AS` cap would refuse, so the pipeline turns the cap off for a GPU step
  (`rlimit_as: false`). `gpu_concurrency: 1` keeps it to one such step at a time.
- **The C++ services use no GPU memory**; they do not link CUDA.
- **Copies stay inside the same RAM.** CuPy copies the echo cube to a GPU buffer and the result
  back. On the Orin that is a copy within one memory, not across PCIe. A zero-copy path (the
  GPU reading straight from the ring) is possible but not built.

---

## 10. Peak budget

Worst case allowed by the configuration, during processing of four acquisitions at once:

| Item | Amount |
|---|---|
| Rings | 1.14 GiB |
| Scene replay (simulator, one MSI acquisition) | 0.11 GiB |
| Store working memory | ~0.1 GiB *est.* |
| Four plugin steps at their caps (`sar_quicklook` on the GPU + three `msi_l1`; `gpu_concurrency: 1` allows only one GPU step) | 12 GiB |
| GPU buffers beyond the CPU cap (SAR on GPU) | ~0.5–1 GiB *est.* |
| `live_stats` (own memory; its ring view is the rings above) | 0.5 GiB |
| Python services (one box, ground included) | ~0.6 GiB *est.* |
| **OrbitEdge peak** | **≈ 15–15.5 GiB** |
| JetPack OS with desktop | ~3 GB *est.* |
| **Left free** (file cache, and headroom) | **≈ 45 GiB** |

In practice steps use much less than their caps (the `msi_l1` working set is under 1 GiB), so
typical use is well below this.

### What the headroom is for

| Use | Memory | Notes |
|---|---|---|
| A model-based detector plugin (for example a CNN ship detector with TensorRT) | ~0.5–2 GiB per step | Its own process and `mem_mb` cap like any plugin; GPU plugins are limited by `gpu_concurrency` |
| More parallel runs | ~3 GiB each at the caps | `max_parallel_runs`; CPU (12 cores) and the GPU become the limit first |
| Larger ring buffers | ~0.15 GiB per second of both streams | Needs the `OE_MAX_SLOTS` contract change (§5) |
| File cache | whatever is free | Speeds up downlink reads and plugin input reads; reclaimed on demand |

The plugin caps (`mem_mb`) were **not** raised for the 64 GB board: they guard against a runaway
step and are sized to each plugin's working set, not to the board.

---

## 11. Measuring it

| Source | What it shows | Where |
|---|---|---|
| Supervisor HK `sys.ram_used_mb`, `sys.ram_total_mb` | Whole-board RAM, once a second | Console, and `HK_FRAME` during passes |
| Plugin step `metrics.maxrss_mb` | Peak memory of each step | Pipeline run results, `oe-bench` |
| Ring HK `fill`, `blocks_dropped` | Whether the rings are big enough | Adapter and FPGA HK |
| Store HK `events_dropped` | Slow clients hitting the queue cap | Store HK |
| Adapter HK `producer_alive`, `slots_reclaimed`, `rings_replaced`, `frames_discarded` | Ring faults handled (§8) | Adapter HK |
| FPGA HK `locked`; store HK `stale_appends_dropped` | Rings held in RAM; dead-adapter requests discarded (§8) | FPGA and store HK |
| `df -h /dev/shm`, `free -h`, `tegrastats` | Rings in RAM (JetPack's `/dev/shm` allows up to half the RAM, 32 GB); total and GPU-side use | On the board |

**Gaps:** GPU memory is not in HK (only `tegrastats`, sampled by `oe-bench`), and per-service RSS
is not reported. Measured Jetson figures will come from the `oe-bench` run ([deployment.md](deployment.md) §9).
