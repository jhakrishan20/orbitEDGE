# Product store: storage architecture and CRUD

How `oe-stored` keeps onboard data: where it lives, what is written in what order, the role of
SQLite, and how each create, read, update and delete happens. Message formats are in
[icd.md](icd.md). The system context is in [architecture.md](architecture.md) §6.

**In one paragraph.** Product bytes are plain immutable files. The truth about them is an
append-only **journal** plus one **signed manifest** per product. At boot the store replays the
journal into **in-memory state**, and every lifecycle and policy decision is made from that
state. **SQLite** (`index/index.db`) is a query cache over the same facts. It is written after
the journal, it serves the `QUERY` operation, and it is rebuilt from the journal if it is
missing, corrupt or out of date. One process, `oe-stored`, is the only writer. Every other
service sends requests over a Unix socket.

---

## 1. Where the data lives

| | Jetson | Dev container |
|---|---|---|
| Medium | NVMe SSD (the OS drive), assumed until `docs/target.md` is probed | the laptop's disk, via Docker |
| Container | `/var/lib/orbitedge/store.img`: an 8 GB ext4 image, `setup-store.sh --size` | none |
| Mounted at | `/srv/orbitedge/store` (loop, `noatime`, `errors=remount-ro`) | `/tmp/orbitedge/store` |
| Before mount | `oe-store-fsck.service` runs `e2fsck` on every boot | — |

A loopback image gives the store its own filesystem without a second drive. It has its own
fill level, which drives the Green/Amber/Red/Black pressure levels, and it can never fill the
OS. On a satellite this would be a dedicated device.

Data in flight is not on disk. The **DMA rings** in `/dev/shm` (RAM, about 8 s of sensor data)
carry blocks from the FPGA to the adapters. That buffer is why a store restart under 8 s loses
nothing.

### Sizing the store

The 8 GB image is a **demo default**. A full demo run peaks at about 0.4 GB, and the
storage-fill test has to fill the store to ~95% to reach Black, which stays quick at 8 GB.
Nothing in the design is tied to that size:
- the store reads its capacity from the filesystem (`capacity_bytes: 0` in the signed policy
  means `statvfs`);
- the class quotas are fractions (R0 5%, R1 30%, R2 55%, R3 5%, R4 5%);
- only the reserve is fixed (256 MiB).

A larger image therefore gives every class proportionally more room, with no code or policy
change.

At 8 GB, raw data (R2, 55%) gets about 4.2 GB. At the full simulated sensor rate (~76 MB/s,
measured in the dev container) that is under a minute of continuous recording before the
policy starts evicting. A real mission sizes the store by what it must hold between ground
contacts:

```
store size ≈ (data acquired per orbit − data downlinked per pass) × orbits you must hold
             + headroom for the Amber threshold (70%)
```

The headroom term means: keep the expected backlog below the Amber line, so
`store ≈ backlog ÷ 0.70 + reserve`. Above 70% the policy starts evicting, and above 85% (Red)
the flight computer is told to stop raw acquisitions.

**Example.**
- 10 minutes of imaging per orbit at 76 MB/s is 600 s × 76 MB/s ≈ **45 GB per orbit**.
- Holding two orbits without contact needs ≈ **90 GB** of data.
- Staying under the 70% Amber line, 90 GB ÷ 0.70 ≈ **130 GB of store**.

Leave the OS drive enough room for JetPack, logs and builds (about 30–40 GB; check
`df -h /`).

**Changing the size on the Jetson.** A new install, or if losing the stored data is acceptable:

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

## 2. On-disk layout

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

| Store | What it holds | Mutable? | If lost or damaged |
|---|---|---|---|
| **Journal** | Every fact: commits, state changes, priorities, pins, tags, policy, pressure | Append-only | Data loss: this is the truth |
| **Manifest** | Per-product metadata, signed: type, level, size, SHA-256, times, parents, retention class | Never rewritten | The product is quarantined |
| **Object / segment** | The bytes | Never modified; only unlinked when DELETED | The hash check fails and the product is quarantined |
| **SQLite index** | One row per product for queries | Updated after the journal | **Rebuilt** from the journal at the next boot |
| **In-memory state** | `committed_`, the per-product state map, children, tags, class usage | Rebuilt at every boot | Replayed from the journal |

## 3. SQLite: the index

Code: [cpp/stored/src/index_db.cpp](../cpp/stored/src/index_db.cpp)
([header](../cpp/stored/include/oe/stored/index_db.hpp)).

**Settings:**
- `PRAGMA journal_mode=WAL` means readers do not block the writer.
- `PRAGMA synchronous=FULL` means a committed transaction survives power loss.
- `PRAGMA user_version` holds the schema version. A mismatch triggers a rebuild.
- Each change runs as `BEGIN IMMEDIATE … COMMIT`.

**Schema** (one table):

```sql
CREATE TABLE products (
  product_id        INTEGER PRIMARY KEY,   -- 64-bit id: boot | sequence (BRIEF §6.5)
  acq_id            INTEGER NOT NULL,      -- acquisition it belongs to
  type              TEXT NOT NULL,         -- e.g. sar.l1.quicklook, alert.ship, msi.l0.raw
  level             TEXT NOT NULL,         -- L0 L1 DERIVED ANC CAL LOG …
  state             TEXT NOT NULL,         -- lifecycle state (§5)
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

**Every SQL statement the store runs:**

| Purpose | SQL | Called from |
|---|---|---|
| Insert or refresh a row | `INSERT OR REPLACE INTO products (…) VALUES (…)` (`upsert`) | after `COMMIT`, after every state, priority or pin change, and in recovery |
| Read one row | `SELECT … FROM products WHERE product_id = ?` | the `committed` event payload; recovery reconcile |
| Filtered query | `SELECT … WHERE 1=1 [AND acq_id=?] [AND type=?] [AND level=?] [AND state=?] [AND end_ns>=?] [AND start_ns<=?] ORDER BY product_id LIMIT ?` | the `QUERY` operation |
| Remove a row | `DELETE FROM products WHERE product_id = ?` | quarantine; recovery, for rows with no journal commit |
| List ids | `SELECT product_id FROM products` | recovery reconcile |
| Health | `PRAGMA integrity_check`, `PRAGMA user_version` | boot |

All parameters are bound (`sqlite3_bind_*`), never formatted into the SQL. A product that is
DELETED **keeps its row** with `state = 'DELETED'`: only its bytes are reclaimed. The row is
the queryable record that the deletion happened; the journal `STATE` record is the evidence.

**What SQLite is *not* used for:**
- Lifecycle, eviction and pressure decisions use the in-memory state replayed from the journal.
- `USAGE` (fill per class) is counted in memory.
- `OPEN` resolves paths from the in-memory commit records, not the index.

So a stale or corrupt index can make a query wrong until the next boot repairs it. It can never
cause a wrong deletion.

## 4. CRUD: what gets created, read, updated, deleted, and how

Clients never see SQL. They send CBOR requests over `SOCK_SEQPACKET`, one socket per role:
adapter, plugin, pipeline, downlink, ground_cmd, supervisor, console_ro. The socket a client
connects to **is** its role, and the store checks each request against that role. Bytes move
by **file-descriptor passing**, so they never go through the socket. Operations are in
[cpp/stored/src/main.cpp](../cpp/stored/src/main.cpp); the logic is in
[store.cpp](../cpp/stored/src/store.cpp) and [lifecycle.cpp](../cpp/stored/src/lifecycle.cpp).

**The rule for every write:** the journal record is written and fsynced first, then the change
is applied in memory, then SQLite is updated, then an event is published. If power is lost
between the journal and SQLite, recovery replays the journal and fixes the row.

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

   `ABORT` deletes the staging file. A crash before step 6 leaves only staging or orphan files,
   which are removed at boot. A crash after step 6 is a committed product.

### Create: raw L0 segments

`OPEN_SEGMENT` → `APPEND_FRAME` × n → `SEAL_SEGMENT` (adapters)

- `OPEN_SEGMENT` journals `SEG_OPEN` and creates `seg-N.bin` and `.idx`.
- `APPEND_FRAME` appends sensor frames as they come off the ring. Each frame gets an index
  entry with a CRC32C. Writeback runs in the background (`sync_file_range`), and the segment is
  fsynced at seal.
- `SEAL_SEGMENT` hashes the segment and goes through the same manifest and `COMMIT` path, with
  an `l0` section.

After a crash, an open segment is **truncated to its last good frame** and committed with
quality flag `truncated`, or dropped (`SEG_DROP`) if it holds no frames. Every L0 product is
**R2**.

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

**The lifecycle, and who may move it** (`kTransitions` in `lifecycle.cpp`):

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

Nothing is deleted unless one of these is true (BRIEF §4). Each deletion is a journaled
`STATE … → DELETED` with its reason, which fsck invariant I6 checks:

1. **The ground ACKed it** (hash-matched) and its retention rule is met. Then it goes ACKED →
   EVICTABLE → DELETED. R0 is never made evictable this way.
2. **The signed policy evicts it under pressure.** The policy engine (`evaluate`) runs after
   every state change:
   - `rejected_scene`: raw data of a rejected scene, after a grace period (at once at Amber+);
   - `l1_acked_raw_optional`: raw data whose L1 has been ACKed;
   - at **Amber**, R4 scratch goes;
   - at **Red**, unacked R2 goes, lowest priority first, then R1 if the policy allows, then R3
     whose dependents are gone. This stops as soon as the fill is back under Red.
   - **R0 is never evicted.**
3. **An authenticated ground command** (`DELETE`, ground_cmd role) asks for it. Children are
   deleted before parents. The command is refused if a live product outside the request still
   requires one of the targets (I7).

**How a delete executes** (`transition(…, "DELETED")`):
1. Journal `STATE → DELETED` and fsync.
2. Unlink the object (and the `.idx` for L0), then fsync the directory.
3. SQLite `INSERT OR REPLACE` with `state = 'DELETED'`. The row stays.
4. Publish `state_changed`.

The manifest is kept as evidence. Products that are pinned, TRANSMITTING, or required by a
live child are never evicted. **Quarantine** is not a delete: the files move to
`quarantine/<pid>/` and a `QUARANTINE` record is journaled. Apart from recovery cleaning up
rows that have no commit, this is the only case where a SQLite row is removed.

## 5. Boot and recovery

`oe-stored` starts in this order, before it accepts any client:

1. Wipe `staging/`.
2. **Replay the journal** into memory. Each record's CRC32C is checked; replay stops at the
   first bad record, which is the torn tail of a power cut (`OE-STORE-JTRUNC`).
3. Load the signed policy from `state/policy.cbor`, which recovery commits need for priorities.
4. **Check commits:** every committed product's object and manifest must exist with the
   recorded sizes; otherwise it is quarantined. Full hash and signature checks are `make fsck`
   (I1).
5. **Delete orphans:** files under `objects/`, `manifests/` and `segments/` with no journal
   commit, which are leftovers of a crash before the commit point.
6. **Recover open L0 segments:** truncate them to the last good frame and commit, or drop them.
7. **Repair the index:**
   - open `index.db` and run `PRAGMA integrity_check`;
   - check `user_version`;
   - if either fails, recreate the database and log `OE-STORE-IDX index_rebuild`;
   - then, in one transaction, upsert every product whose row is missing or differs from the
     journal (state, pin, priority, drop reason, state time) and delete rows that have no
     commit.
8. Increment `boot_count` (the larger of `state/boot_count` and the journal, plus one) and
   journal `BOOT`.
9. Re-create the reserve file, then start serving clients.

The offline check `make fsck` verifies the same invariants without the daemon:
- **I1:** every COMMIT verifies.
- **I2:** no orphans.
- **I3:** the index can be rebuilt and matches.
- **I4:** the L0 index matches its frames.
- **I5:** product ids are unique.
- **I6:** every deletion has its evidence.
- **I7:** required parents are present.

The `kill -9` and power-cut suites check them after every fault.

## 6. Why it is built this way

- **Journal + manifests as truth.** An append-only, checksummed log with fsync and rename is
  the simplest design that survives power loss mid-write. Signed manifests let the ground
  verify each product on its own.
- **SQLite as a cache.** Filtered queries such as "everything QUEUED for this acquisition" are
  what SQL is good at, and a rebuildable index turns index corruption into a slow boot, not
  data loss.
- **Decisions from memory, not SQL.** Deletion decisions come from the same replayed journal
  that is the evidence, so the index can never cause a wrong delete.
- **One writer, fd passing.** There are no cross-process locks, one place enforces the
  lifecycle and policy, and gigabytes of sensor data are never copied through the socket.
