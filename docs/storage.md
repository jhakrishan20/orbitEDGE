# Product store: storage architecture and CRUD

How `oe-stored` keeps onboard data: **what** it stores, **where** it lives, the role of
SQLite, and how each create, read, update and delete happens. Message formats are in
[interface_contract.md](interface_contract.md). The system context is in [architecture.md](architecture.md) §8.

**Contents**
1. [At a glance](#1-at-a-glance)
2. [What we store](#2-what-we-store)
3. [Where the data lives](#3-where-the-data-lives) (and [sizing the store](#sizing-the-store))
4. [On-disk layout](#4-on-disk-layout)
5. [SQLite: the index](#5-sqlite-the-index)
6. [CRUD: create, read, update, delete](#6-crud-create-read-update-delete)
7. [Boot and recovery](#7-boot-and-recovery)
8. [Why it is built this way](#8-why-it-is-built-this-way)

---

## 1. At a glance

- **Bytes are plain files that never change.** Each product is one file (or one L0 segment).
- **The truth is the journal plus signed manifests.** The journal is an append-only,
  checksummed log of every fact. Each product also has one Ed25519-signed manifest.
- **Decisions come from memory.** At boot the store replays the journal into in-memory state.
  Every lifecycle, eviction and pressure decision is made from that state.
- **SQLite is only a query cache.** `index/index.db` is written after the journal and serves
  the `QUERY` operation. It is rebuilt from the journal if it is missing, corrupt or out of
  date.
- **One writer.** `oe-stored` is the only process that writes the store. Every other service
  sends requests over a Unix socket and gets file descriptors back, so bytes never pass
  through the socket.

---

## 2. What we store

Everything the store holds is a **product**: a file of bytes plus its signed manifest. Every
product has:
- a **type**, which says what it is (e.g. `sar.l1.quicklook`);
- a **level**, which says what stage of processing it is;
- a **retention class**, which the store derives from the level and which decides how long it
  is kept and when it may be evicted.

### Product types

| Type | What it is | Level | Class | Written by | Format |
|---|---|---|---|---|---|
| `sar.l0.echo` | Raw SAR echo lines (BAQ-compressed) | L0 | **R2** | adapter (sar0) | L0 segment: frames + `.idx` |
| `sar.l0.cal` | SAR calibration pulses | CAL | **R3** | adapter (sar0) | L0 segment |
| `sar.l0.noise` | SAR noise measurements | CAL | **R3** | adapter (sar0) | L0 segment |
| `msi.l0.lines` | Raw 7-band MSI lines (12-bit DN) | L0 | **R2** | adapter (msi0) | L0 segment |
| `msi.l1.toa` | Calibrated, band-registered top-of-atmosphere reflectance cube | L1 | **R1** | `msi_l1` plugin | OEA1 array (uint16) |
| `msi.l1.rgb_preview` | True-colour preview image | L1 | **R1** | `msi_l1` plugin | PNG |
| `sar.l1.quicklook` | Focused, multilooked SAR image | L1 | **R1** | `sar_quicklook` plugin | OEA1 array (uint8, dB scale) |
| `mask.cloud` | Per-pixel cloud mask and cloud fraction | DERIVED | **R0** | `cloud_screen` plugin | OEA1 array (packed bits) |
| `det.ships` | Ship detections (positions, sizes, CFAR settings) | DERIVED | **R0** | `ship_detect` plugin | CBOR |
| `alert.ship` | Ship alert: detections plus small image chips | DERIVED | **R0** | `ship_detect` plugin (only if ships are found) | CBOR |
| `anc.orbit` | Orbit samples around an acquisition | ANC | **R3** | supervisor (FC bridge) | CBOR records |
| `anc.attitude` | Attitude samples around an acquisition | ANC | **R3** | supervisor (FC bridge) | CBOR records |
| `log.pipeline.step_failed` | Record of a failed pipeline step (reason, exit code, stderr tail) | LOG | **R0** | `oe-pipeline` | CBOR |

The `live_stats` and `prioritiser` plugins write no products: `live_stats` sends housekeeping
and `prioritiser` asks for priority changes. OEA1 is the array container in
[sdk/arrays.py](../py/orbitedge/sdk/arrays.py). The type rules are in
[store.cpp](../cpp/stored/src/store.cpp) (`retention_class_for`, `l0_type_for`) and
[sdk/plugin.py](../py/orbitedge/sdk/plugin.py) (`LEVEL_CLASS`). Plugins cannot write L0.

### Retention classes

| Class | Levels | Holds | Quota | Downlink | Can be evicted? |
|---|---|---|---|---|---|
| **R0** | DERIVED, LOG | Alerts, detections, masks, failure logs: small and most valuable | 5% (+ reserve) | **First** | **Never** by policy. Only an authenticated ground `DELETE` |
| **R1** | L1, FUSED | Processed images and previews | 30% | By priority | After ACK. Unacked only at Red, if the policy allows (off by default) |
| **R2** | L0 | Raw sensor data: the bulk of the bytes | 55% | By priority | After ACK, after its L1 is ACKed, if the scene is rejected, or at Red (lowest priority first) |
| **R3** | ANC, CAL | Orbit, attitude, calibration | 5% | By priority | After ACK, or at Red once no product depends on it |
| **R4** | SCRATCH | Temporary working data | 5% | Never downlinked | At Amber |

Quotas are fractions of the usable store and come from the signed policy
([mission-policy.yaml](../config/policy/mission-policy.yaml)). No shipped component writes
SCRATCH yet; the class exists so plugins have somewhere to put temporary data that is the first
to go.

### Bookkeeping data (not products)

| Data | Purpose |
|---|---|
| **Journal** (`journal/wal-*.log`) | Every fact: commits, state changes, priorities, pins, tags, policy, pressure, boots |
| **Manifests** (`manifests/…/<pid>.cbor`) | Signed metadata per product: type, level, size, SHA-256, times, parents, class |
| **SQLite index** (`index/index.db`) | One row per product, for queries |
| **Signed policy** (`state/policy.cbor`) | Quotas, pressure thresholds, eviction rules, priorities |
| **Boot counter** (`state/boot_count`) | Makes product ids unique across reboots |
| **Reserve** (`reserve/reserve.bin`) | Pre-allocated space, released only at Black for R0 and the journal |

---

## 3. Where the data lives

| | Jetson | Dev container |
|---|---|---|
| Medium | The 64 GB eMMC (the OS drive; the AGX Orin dev kit has no NVMe fitted) | the laptop's disk, via Docker |
| Container | `/var/lib/orbitedge/store.img`: an 8 GB ext4 image, `setup-store.sh --size` | none |
| Mounted at | `/srv/orbitedge/store` (loop, `noatime`, `errors=remount-ro`) | `/tmp/orbitedge/store` |
| Before mount | `oe-store-fsck.service` runs `e2fsck` on every boot | — |

- **Why a loopback image:** it gives the store its own filesystem without a second drive. The
  store has its own fill level, which drives the Green/Amber/Red/Black pressure levels, and it
  can never fill the OS. On a satellite this would be a dedicated device.
- **Data in flight is in RAM, not on disk.** The DMA rings in `/dev/shm` hold at least 8 s of
  sensor data between the FPGA and the adapters (13–17 s on the Jetson, see
  [memory_utilization.md](memory_utilization.md) §5). That buffer is why a store restart within
  it loses nothing.
- **eMMC on this board.** The store image shares the 64 GB eMMC with JetPack (~25–30 GB with
  CUDA and the runtime components *est.*), so 8 GB fits with room to spare and up to ~20 GB is
  reasonable. Whether the eMMC keeps up with the sensor rate (~77 MB/s) is measured by
  `sudo scripts/bench-ingest.sh --jetson`.

### Sizing the store

The 8 GB image is a **demo default**. A full demo run peaks at about 0.4 GB, and the
storage-fill test has to fill the store to ~95% to reach Black, which stays quick at 8 GB.

**Nothing in the design is tied to that size:**
- the store reads its capacity from the filesystem (`capacity_bytes: 0` in the signed policy
  means `statvfs`);
- the class quotas are fractions (R0 5%, R1 30%, R2 55%, R3 5%, R4 5%);
- only the reserve is fixed (256 MiB).

A larger image therefore gives every class proportionally more room, with no code or policy
change.

**What 8 GB means:** raw data (R2, 55%) gets about 4.2 GB. At the full simulated sensor rate
(~76 MB/s, measured in the dev container) that is under a minute of continuous recording before
the policy starts evicting.

**How a real mission sizes it:** by what the store must hold between ground contacts.

```
store size ≈ (data acquired per orbit − data downlinked per pass) × orbits you must hold
             + headroom for the Amber threshold (70%)
```

The headroom term means: keep the expected backlog below the Amber line, so
`store ≈ backlog ÷ 0.70 + reserve`. Above 70% (Amber) the policy starts evicting. Above 85%
(Red) the flight computer is told to stop raw acquisitions.

**Example.**
- 10 minutes of imaging per orbit at 76 MB/s is 600 s × 76 MB/s ≈ **45 GB per orbit**.
- Holding two orbits without contact needs ≈ **90 GB** of data.
- Staying under the 70% Amber line, 90 GB ÷ 0.70 ≈ **130 GB of store**.

Leave the OS drive enough room for JetPack, logs and builds (about 30–40 GB; check
`df -h /`).

**Changing the size on the Jetson.** For a new install, or if losing the stored data is
acceptable:

```bash
sudo deploy/jetson/setup-store.sh --size 128G --recreate   # --recreate destroys the existing store
```

To grow an existing store and keep its data (ext4 grows safely while unmounted):

```bash
sudo systemctl stop orbitedge.target srv-orbitedge-store.mount
sudo truncate -s 128G /var/lib/orbitedge/store.img
sudo e2fsck -f /var/lib/orbitedge/store.img
sudo resize2fs /var/lib/orbitedge/store.img
sudo systemctl start orbitedge.target
```

---

## 4. On-disk layout

```
store/
  journal/wal-NNNNNN.log         the truth: [len u32][crc32c u32][canonical CBOR record] …
  manifests/<acq>/<pid>.cbor     one per product, canonical CBOR, Ed25519-signed
  objects/<level>/<acq>/<pid>.bin  product bytes (L1, previews, masks, alerts, ancillary …)
  segments/<acq>/<stream>/seg-N.bin + .idx   raw L0 sensor frames + frame index
  index/index.db (+ -wal, -shm)  SQLite query cache: rebuildable
  staging/                       half-written products; wiped at boot
  quarantine/<pid>/              products that failed verification (moved, never deleted)
  reserve/reserve.bin            pre-allocated space, released only at Black (R0 + journal)
  state/boot_count, state/policy.cbor   boot counter; the active signed policy
```

**What happens if each part is lost or damaged:**

| Part | Mutable? | If lost or damaged |
|---|---|---|
| **Journal** | Append-only | Data loss: this is the truth |
| **Manifest** | Never rewritten | The product is quarantined |
| **Object / segment** | Never modified; only unlinked when DELETED | The hash check fails and the product is quarantined |
| **SQLite index** | Updated after the journal | **Rebuilt** from the journal at the next boot |
| **In-memory state** (`committed_`, states, children, tags, class usage) | Rebuilt at every boot | Replayed from the journal |

---

## 5. SQLite: the index

Code: [cpp/stored/src/index_db.cpp](../cpp/stored/src/index_db.cpp)
([header](../cpp/stored/include/oe/stored/index_db.hpp)).

**In short:** one table, one row per product, written after the journal, used only to answer
`QUERY`.

**Settings**

| Setting | Why |
|---|---|
| `PRAGMA journal_mode=WAL` | Readers do not block the writer |
| `PRAGMA synchronous=FULL` | A committed transaction survives power loss |
| `PRAGMA user_version` | Holds the schema version; a mismatch triggers a rebuild |
| `BEGIN IMMEDIATE … COMMIT` | Each change is one transaction |

**Schema**

```sql
CREATE TABLE products (
  product_id        INTEGER PRIMARY KEY,   -- 64-bit id: boot | sequence (BRIEF §6.5)
  acq_id            INTEGER NOT NULL,      -- acquisition it belongs to
  type              TEXT NOT NULL,         -- e.g. sar.l1.quicklook, alert.ship (§2)
  level             TEXT NOT NULL,         -- L0 L1 DERIVED ANC CAL LOG …
  state             TEXT NOT NULL,         -- lifecycle state (§6)
  retention_class   TEXT NOT NULL,         -- R0 … R4
  priority_initial  REAL NOT NULL,
  priority_current  REAL NOT NULL,         -- set by the prioritiser via SET_PRIORITY
  size              INTEGER NOT NULL,
  sha256            TEXT NOT NULL,
  start_ns, end_ns  INTEGER NOT NULL,      -- sensing window, FC mission time
  time_base_version INTEGER NOT NULL,
  created_mt        INTEGER NOT NULL,
  boot_count        INTEGER NOT NULL,
  object, manifest  TEXT NOT NULL,         -- relative paths
  quality_flags     TEXT NOT NULL,         -- JSON array
  parents           TEXT NOT NULL,         -- JSON {requires, derived_from}
  pinned            INTEGER NOT NULL,
  drop_reason       TEXT NOT NULL,
  state_mt          INTEGER NOT NULL       -- mission time of the last state change
);
CREATE INDEX products_acq   ON products(acq_id);
CREATE INDEX products_type  ON products(type);
CREATE INDEX products_state ON products(state);
```

**Every SQL statement the store runs**

| Purpose | SQL | Called from |
|---|---|---|
| Insert or refresh a row | `INSERT OR REPLACE INTO products (…) VALUES (…)` (`upsert`) | after `COMMIT`, after every state, priority or pin change, and in recovery |
| Read one row | `SELECT … FROM products WHERE product_id = ?` | the `committed` event payload; recovery reconcile |
| Filtered query | `SELECT … WHERE 1=1 [AND acq_id=?] [AND type=?] [AND level=?] [AND state=?] [AND end_ns>=?] [AND start_ns<=?] ORDER BY product_id LIMIT ?` | the `QUERY` operation |
| Remove a row | `DELETE FROM products WHERE product_id = ?` | quarantine; recovery, for rows with no journal commit |
| List ids | `SELECT product_id FROM products` | recovery reconcile |
| Health | `PRAGMA integrity_check`, `PRAGMA user_version` | boot |

- All parameters are bound (`sqlite3_bind_*`), never formatted into the SQL.
- A DELETED product **keeps its row** with `state = 'DELETED'`; only its bytes are reclaimed.
  The row is the queryable record that the deletion happened, and the journal `STATE` record
  is the evidence.

**What SQLite is *not* used for**
- Lifecycle, eviction and pressure decisions: these use the in-memory state replayed from the
  journal.
- `USAGE` (fill per class): counted in memory.
- `OPEN`: paths come from the in-memory commit records, not the index.

So a stale or corrupt index can make a query wrong until the next boot repairs it. **It can
never cause a wrong deletion.**

---

## 6. CRUD: create, read, update, delete

Clients never see SQL. They send CBOR requests over `SOCK_SEQPACKET`, one socket per role:
adapter, plugin, pipeline, downlink, ground_cmd, supervisor, console_ro. The socket a client
connects to **is** its role, and the store checks each request against that role. Bytes move
by **file-descriptor passing**, so they never go through the socket. Operations are in
[cpp/stored/src/main.cpp](../cpp/stored/src/main.cpp); the logic is in
[store.cpp](../cpp/stored/src/store.cpp) and [lifecycle.cpp](../cpp/stored/src/lifecycle.cpp).

**The rule for every write**

```
journal record + fsync  →  apply in memory  →  SQLite upsert  →  publish event
```

If power is lost between the journal and SQLite, recovery replays the journal and fixes the
row.

**Summary**

| | Operations | Who | Touches |
|---|---|---|---|
| **Create** | `BEGIN_PRODUCT` → `COMMIT`; `OPEN_SEGMENT` → `APPEND_FRAME` → `SEAL_SEGMENT`; `PUT_ANCILLARY` | plugins, pipeline, supervisor; adapters | staging, objects/segments, manifest, journal, SQLite |
| **Read** | `QUERY`, `OPEN`, `SUBSCRIBE`, `USAGE` | everyone (by role) | SQLite (`QUERY` only), memory, files |
| **Update** | `SET_STATE`, `SET_PRIORITY`, `TAG_ACQUISITION`, `PIN`/`UNPIN`, `APPLY_POLICY` | downlink, pipeline, ground_cmd | journal, memory, SQLite (metadata only) |
| **Delete** | ACK + retention, policy eviction, ground `DELETE` | store, ground_cmd | journal, unlink bytes, SQLite row marked DELETED |

### Create: products

`BEGIN_PRODUCT` → the client writes the bytes → `COMMIT`

1. **`BEGIN_PRODUCT`** (plugin, pipeline, supervisor). The store creates
   `staging/<handle>.bin` and passes the client a **writable fd** to it.
2. The client writes the bytes straight into that fd.
3. **`COMMIT`** with the claimed SHA-256 and the metadata. The store then:
   1. fsyncs the staged data;
   2. hashes it and compares it with the claim (`E_HASH` on mismatch);
   3. checks admission: the class quota from the signed policy; at Black only R0 is accepted
      (`E_NOSPACE`);
   4. builds the manifest, signs it with Ed25519, writes it in staging and fsyncs it;
   5. renames the object and manifest into `objects/` and `manifests/`, then fsyncs both
      directories;
   6. appends a **`COMMIT` journal record and fsyncs it. This is the commit point.**
   7. runs SQLite `BEGIN IMMEDIATE; INSERT OR REPLACE …; COMMIT;`;
   8. publishes the `committed` event (built from the new row) to subscribers.

- `ABORT` deletes the staging file.
- A crash **before** step 6 leaves only staging or orphan files, which are removed at boot.
- A crash **after** step 6 is a committed product.

### Create: raw L0 segments

`OPEN_SEGMENT` → `APPEND_FRAME` × n → `SEAL_SEGMENT` (adapters)

- `OPEN_SEGMENT` journals `SEG_OPEN` and creates `seg-N.bin` and `.idx`.
- `APPEND_FRAME` appends sensor frames as they come off the ring. Each frame gets an index
  entry with a CRC32C. Writeback runs in the background (`sync_file_range`), and the segment is
  fsynced at seal.
- `SEAL_SEGMENT` hashes the segment and goes through the same manifest and `COMMIT` path, with
  an `l0` section.

After a crash, an open segment is **truncated to its last good frame** and committed with
quality flag `truncated`, or dropped (`SEG_DROP`) if it holds no frames.

`PUT_ANCILLARY` (supervisor) commits orbit and attitude samples for an acquisition as a small
R3 product.

### Read

| Operation | Who | Served from |
|---|---|---|
| `QUERY {filter, limit}` | pipeline, downlink, console | **SQLite**: the filtered `SELECT`, capped by `query_limit` |
| `OPEN product_id` | plugins, downlink, … | In-memory commit record → the signed manifest plus a **read-only fd** to the object |
| `SUBSCRIBE topics` | pipeline (triggers), downlink, supervisor | Live events: `committed`, `state_changed`, `quarantined`, pressure |
| `USAGE` | supervisor, console, downlink | In memory: bytes per class, fill, pressure level, evictions by reason |

### Update (metadata only; bytes never change)

| Operation | Who | Journal record | Notes |
|---|---|---|---|
| `SET_STATE` | downlink, ground_cmd | `STATE {from, to, reason, by, mt}` | Only moves allowed for that role (table below). `ACKED` must carry the product's SHA-256 (`E_HASH` otherwise). Re-sending the same state is a no-op |
| `SET_PRIORITY` | pipeline (from the prioritiser plugin) | `PRIORITY` | Clamped to the policy's range. Plugins only *request* priority; oe-pipeline applies it |
| `TAG_ACQUISITION` | pipeline | `TAG` | e.g. `rejected_scene`, which makes the acquisition's raw data evictable early |
| `PIN` / `UNPIN` | ground_cmd | `PIN` | A pinned product is never evicted |
| `APPLY_POLICY` | ground_cmd | `POLICY` | A new signed policy; refused unless the Ed25519 signature verifies |

Each update then runs `index_update`: `BEGIN IMMEDIATE; INSERT OR REPLACE …; COMMIT;`.

**The lifecycle, and who may move it** (`kTransitions` in `lifecycle.cpp`)

```
STAGING → STORED → QUEUED → TRANSMITTING → TRANSMITTED → ACKED → EVICTABLE → DELETED
             ▲        │            │              │
             └────────┘ (LOS)      └── QUEUED ◄───┘ (NAK / ack timeout)      QUARANTINED (verify failed)
```

| Role | Allowed moves |
|---|---|
| downlink | STORED↔QUEUED, QUEUED→TRANSMITTING, TRANSMITTING→TRANSMITTED, TRANSMITTING→QUEUED, TRANSMITTED→QUEUED |
| ground_cmd | →ACKED from TRANSMITTED, QUEUED, TRANSMITTING or STORED (a late ACK with a matching hash proves the ground has it); TRANSMITTED→QUEUED |
| store itself | ACKED→EVICTABLE (retention rule met), →EVICTABLE by a policy rule, EVICTABLE→DELETED (GC) |

### Delete

Nothing is deleted unless one of these three is true (BRIEF §4). Each deletion is a journaled
`STATE … → DELETED` with its reason, which fsck invariant I6 checks.

| # | Reason | What happens |
|---|---|---|
| 1 | **The ground ACKed it** (hash-matched) and its retention rule is met | ACKED → EVICTABLE → DELETED. R0 is never made evictable this way |
| 2 | **The signed policy evicts it under pressure** | See the policy rules below |
| 3 | **An authenticated ground command** (`DELETE`, ground_cmd role) | Children are deleted before parents. Refused if a live product outside the request still requires a target (I7) |

**Policy rules.** The policy engine (`evaluate`) runs after every state change:
- `rejected_scene`: raw data of a rejected scene, after a grace period (at once at Amber or
  above);
- `l1_acked_raw_optional`: raw data whose L1 has been ACKed;
- at **Amber**, R4 scratch goes;
- at **Red**, unacked R2 goes, lowest priority first, then R1 if the policy allows, then R3
  whose dependents are gone. This stops as soon as the fill is back under Red;
- **R0 is never evicted.**

**Never evicted:** products that are pinned, TRANSMITTING, or required by a live child.

**How a delete executes** (`transition(…, "DELETED")`)
1. Journal `STATE → DELETED` and fsync.
2. Unlink the object (and the `.idx` for L0), then fsync the directory.
3. SQLite `INSERT OR REPLACE` with `state = 'DELETED'`. The row stays.
4. Publish `state_changed`.

The manifest is kept as evidence.

**Quarantine is not a delete.** The files move to `quarantine/<pid>/` and a `QUARANTINE`
record is journaled. Apart from recovery cleaning up rows that have no commit, this is the only
case where a SQLite row is removed.

---

## 7. Boot and recovery

`oe-stored` runs these steps in order, before it accepts any client:

| Step | What | Why |
|---|---|---|
| 1 | Wipe `staging/` | Half-written products were never committed |
| 2 | **Replay the journal** into memory, checking each record's CRC32C | Rebuild the state; replay stops at the first bad record, the torn tail of a power cut (`OE-STORE-JTRUNC`) |
| 3 | Load the signed policy from `state/policy.cbor` | Recovery commits need it for priorities |
| 4 | **Check commits:** each object and manifest must exist with the recorded size | Otherwise the product is quarantined. Full hash and signature checks are `make fsck` (I1) |
| 5 | **Delete orphans** under `objects/`, `manifests/`, `segments/` | Leftovers of a crash before the commit point |
| 6 | **Recover open L0 segments** | Truncate to the last good frame and commit, or drop |
| 7 | **Repair the index** | See below |
| 8 | Increment `boot_count` (the larger of `state/boot_count` and the journal, plus one) and journal `BOOT` | Product ids stay unique |
| 9 | Re-create the reserve file, then start serving | |

**Index repair (step 7)**
1. Open `index.db` and run `PRAGMA integrity_check`.
2. Check `user_version`.
3. If either fails, recreate the database and log `OE-STORE-IDX index_rebuild`.
4. In one transaction, upsert every product whose row is missing or differs from the journal
   (state, pin, priority, drop reason, state time), and delete rows that have no commit.

**Offline check.** `make fsck` verifies the same invariants without the daemon. The `kill -9`
and power-cut suites check them after every fault.

| Invariant | Checks that |
|---|---|
| I1 | every COMMIT verifies (hash and signature) |
| I2 | there are no orphans |
| I3 | the index can be rebuilt and matches |
| I4 | the L0 index matches its frames |
| I5 | product ids are unique |
| I6 | every deletion has its evidence |
| I7 | required parents are present |

---

## 8. Why it is built this way

| Choice | Reason |
|---|---|
| **Journal + manifests as truth** | An append-only, checksummed log with fsync and rename is the simplest design that survives power loss mid-write. Signed manifests let the ground verify each product on its own |
| **SQLite as a cache** | Filtered queries such as "everything QUEUED for this acquisition" are what SQL is good at, and a rebuildable index turns index corruption into a slow boot, not data loss |
| **Decisions from memory, not SQL** | Deletion decisions come from the same replayed journal that is the evidence, so the index can never cause a wrong delete |
| **One writer, fd passing** | No cross-process locks, one place enforces the lifecycle and policy, and gigabytes of sensor data are never copied through the socket |
| **Retention by level** | The class follows from what a product is, so a plugin cannot mark its output as more important than it is, and the most valuable products (alerts) are the smallest and are never evicted |
