# Faults, failures and recovery

What can go wrong in OrbitEdge, what each failure would cause, and how the system detects it,
contains it and recovers from it. One table per area; each row is one fault.

For who owns which memory, see [memory_utilization.md](memory_utilization.md). For the store's
boot sequence in full, see [storage.md](storage.md) §7. Every event code named here is defined
in [event-codes.md](event-codes.md).

**Contents**
1. [At a glance](#1-at-a-glance)
2. [The rules every fault is handled by](#2-the-rules-every-fault-is-handled-by)
3. [Index: find a fault](#3-index-find-a-fault)
4. [Services crash or hang](#4-services-crash-or-hang)
5. [Shared-memory rings](#5-shared-memory-rings)
6. [Bad or missing sensor data](#6-bad-or-missing-sensor-data)
7. [Store crash and power cut](#7-store-crash-and-power-cut)
8. [Storage running out](#8-storage-running-out)
9. [Processing (plugin) failures](#9-processing-plugin-failures)
10. [Downlink and the space link](#10-downlink-and-the-space-link)
11. [Commands, policy and trust](#11-commands-policy-and-trust)
12. [Time](#12-time)
13. [What each fault can cost](#13-what-each-fault-can-cost)
14. [How faults are tested](#14-how-faults-are-tested)
15. [Not covered yet](#15-not-covered-yet)

---

## 1. At a glance

- **Most faults are handled on board**, without waiting for the ground: restart, recover,
  carry on, and report it in housekeeping (HK) and event logs.
- **Crashes lose only what was in flight.** Everything committed survives a crash or a power
  cut; the store rebuilds itself from its journal at boot.
- **Nothing is deleted to recover.** Data is deleted only after a ground ACK, by signed
  policy or by an authenticated command. Corrupt data is quarantined, not removed.
- **Bad data is labelled, never hidden.** A corrupt or incomplete block is kept and flagged;
  the ground decides what to do with it.
- **The sensor path never waits.** If something downstream is slow or down, new blocks are
  dropped at the FPGA and counted, rather than stalling everything.
- **When recovery keeps failing, the payload goes SAFE** and waits for an operator.

```
   DETECT                CONTAIN                RECOVER                 REPORT
 ┌──────────────┐     ┌────────────────┐     ┌──────────────────┐     ┌──────────────────┐
 │ heartbeat,   │ ──► │ drop / flag /  │ ──► │ restart, replay  │ ──► │ event code, HK   │
 │ CRC, seq,    │     │ refuse / hold, │     │ journal, resume, │     │ counter, LOG     │
 │ signature,   │     │ never block    │     │ reclaim, re-send │     │ product, console │
 │ exit code    │     │ the fast path  │     │ → SAFE if stuck  │     │                  │
 └──────────────┘     └────────────────┘     └──────────────────┘     └──────────────────┘
```

---

## 2. The rules every fault is handled by

| Rule | What it means in practice |
|---|---|
| **One writer** | Only `oe-stored` writes the store, so no two processes can corrupt it between them |
| **Journal first** | Every change is written to the journal (with a CRC) before it counts; recovery replays it |
| **Commit is atomic** | A product exists completely or not at all; a crash mid-write leaves nothing half-done |
| **Products never change** | Once committed, bytes are immutable; only metadata (state, priority, pins) changes |
| **The fast path never waits** | The FPGA drops new blocks when the ring is full; it never blocks on the store |
| **Each slot has one owner** | Shared ring memory is written only by its current owner (§5) |
| **Fail loud, keep the data** | A fault produces an event code and an HK counter; affected data is kept and flagged |
| **Escalate, don't loop** | Restarts back off; after too many, the service is given up and critical ones force SAFE |

---

## 3. Index: find a fault

| If this happens… | See |
|---|---|
| A service crashes, hangs, or keeps crashing | §4 |
| The adapter, FPGA or store dies while sharing ring memory | §5 |
| A block is corrupt, short, missing or outside an acquisition | §6 |
| Power is cut, or the store is killed mid-write | §7 |
| The disk fills up | §8 |
| A plugin crashes, times out or runs out of memory | §9 |
| Packets are lost, the link drops, or no ACK comes back | §10 |
| A forged command or a bad policy arrives | §11 |
| The flight computer's time is missing or jumps | §12 |

---

## 4. Services crash or hang

`oe-supervisor` starts every service, watches it, and restarts it. Values are in
`config/services/supervisor.yaml`.

| Fault | What would go wrong | Response | Event |
|---|---|---|---|
| **A service crashes** | Its job stops | Restarted with back-off: 0.5 s, doubling each failure, capped at 30 s | `OE-SUP-EXIT` |
| **A service hangs** (running but silent) | Its job stops without an exit | No HK heartbeat for 5 s → killed, then restarted | `OE-SUP-HUNG` |
| **A service keeps failing** | Endless restart loop | More than 5 restarts in 120 s → given up and left down | `OE-SUP-GIVEUP` |
| **A critical service gives up** (FC link, adapters, store) | The payload can't work safely | Mode **SAFE**: the flight computer stops commanding acquisitions. SAFE latches until an operator clears it | `OE-SUP-MODE` |
| **The supervisor dies** | Nobody restarts the others | systemd restarts the supervisor (`Restart=on-failure`) | — |
| **A service ignores shutdown** | A clean stop hangs | Killed after 5 s | `child_kill` |
| **A live plugin dies** (`live_stats`) | Live statistics stop | `oe-pipeline` restarts it with back-off | `OE-PIPE-LIVE` |
| **The pipeline or store restarts mid-run** | Triggers are missed | On reconnect the pipeline queues every trigger committed while it was away | `OE-PIPE-CATCHUP` |
| **The store is down when ancillary data is due** | Orbit/attitude not recorded | The supervisor retries for up to 120 s (`give_up_s`) | `OE-SUP-ANC` |

---

## 5. Shared-memory rings

Four processes touch the same ring memory: `oe-sim-fpga` writes it; the adapter, `oe-stored`
and `live_stats` read it. The rule behind all of it: **every slot has exactly one owner at a
time, and only the owner may write it.**

```
        FPGA owns it                 adapter owns it                  free list
 take_free ──► write block ──► post ──► read, count references ──► release ──► (FPGA again)
                                          │
                              store + live_stats read it (read-only),
                              each holding one reference until done
```

The ring has no locks, so a crashed process can never leave one held. Nobody but the FPGA can
write ring memory: everyone else maps it read-only.

### 5.1 Sharing the memory safely

| Fault | What would go wrong | How it is prevented |
|---|---|---|
| **A half-written block is read** | A corrupt frame is stored | The FPGA publishes a slot only after writing all of it (release/acquire memory ordering) |
| **The FPGA overwrites a slot still being read** | Silent corruption | The FPGA writes only free slots; the adapter frees a slot only when its reference count reaches 0 |
| **The store or a plugin writes into the ring** | The data path is corrupted | They get read-only mappings; `live_stats` gets a read-only fd of the exact ring the adapter uses |
| **A slow plugin keeps slots** | The ring fills; blocks dropped | After `frame_deadline_ms` (2 s) the adapter takes its reference back (`OE-ADPT-REVOKE`) |
| **A slot is released twice** | Two writers in one slot | The reference count refuses to go below 0 (`refcount_underflow`) |
| **A queue overflows** | Entries overwritten | At most 256 entries can be outstanding, and each queue has 256 places |
| **Attaching to a half-built ring** | Garbage sizes trusted | Magic number and version checked on attach; not ready → try again |
| **Ring and reader disagree on size** | Reading past the end | Sizes checked against the mapping; mismatch refused |
| **Another account touches the ring** | Tampering | Mode 0660, group `oe-sensor` only |

### 5.2 A process crashes while sharing

| Who crashes | What would go wrong | Response | Event |
|---|---|---|---|
| **The store** | Unconfirmed frames | The adapter keeps their slots, resends when the store is back; the store recovers its open segment | — |
| **The adapter** | The slots it held are lost until the FPGA restarts: the ring runs smaller | The restarted adapter finds slots that are neither free, queued nor its own, checks twice 50 ms apart while the FPGA's heartbeat moves, and returns them | `OE-ADPT-RECLAIM` |
| **The adapter, while the store is busy** | The store reads a dead adapter's queued request after its slot was refilled, and stores the wrong bytes | The store checks the adapter is still connected before reading a slot; if not, the request is dropped | `OE-STORE-STALE` |
| **The FPGA** | On restart it makes a new ring under the same name; the adapter keeps reading the dead one, and no data ever arrives | Every 500 ms the adapter checks the name still points to its ring. If not, it delivers what the old ring holds, seals those segments (`ring_replaced`) and switches | `OE-ADPT-RING` |
| **A live plugin** | Its slots stay referenced | Its socket closes; the adapter releases everything it held | — |

### 5.3 Ring memory runs short

| Fault | What would go wrong | Response | Event |
|---|---|---|---|
| **`/dev/shm` too small** | The FPGA crashes (SIGBUS) at its first write, mid-acquisition | Every page is reserved when the ring is created (`posix_fallocate`): it fails at startup, clearly | `fatal` |
| **Ring pages swapped out** (JetPack enables zram) | Delays on the fast path | Rings locked in RAM (`mlock`, `rings.lock_memory` on the Jetson). If refused, logged and carried on | `OE-RING-LOCK` |
| **Ring full: the store or disk is too slow** | No slot for the next block | The FPGA drops the newest block and counts it; the next block is flagged `gap_before` | `OE-RING-DROP` |

The ring buffer holds 13–17 s of data on the Jetson (8 s in dev). A store outage shorter than
that loses nothing; see [memory_utilization.md](memory_utilization.md) §5 for the sizing.

---

## 6. Bad or missing sensor data

The adapter checks every block before it goes to the store. Faulty blocks are **kept and
flagged**, not dropped.

| Fault | Detected by | Response | Event |
|---|---|---|---|
| **Bit flip or corrupt payload** | CRC32C over every block | Kept, flagged `crc_error` | `OE-ADPT-CRC` |
| **Block shorter than its header says** | Size check | Kept, flagged `truncated` | `OE-ADPT-TRUNC` |
| **Blocks missing** (ring was full) | Sequence numbers | The next block is flagged `gap_before`; the number missing is logged and checked against the FPGA's count | `OE-ADPT-GAP` |
| **Block outside every acquisition window** | Time against the commanded windows | Kept, flagged `orphan` | `OE-ADPT-ORPHAN` |
| **Acquisition ends without its end marker** | Window end + grace (5 s) | Segment sealed anyway | `OE-ADPT-NOEOA` |
| **Acquisition produced no data at all** | Window passed, nothing arrived | Logged; nothing is sealed | `acq_no_data` |
| **Sequence restarts after an FPGA restart** | New ring detected | Counter reset; not reported as a false gap | — |

---

## 7. Store crash and power cut

### 7.1 What happens at the moment of the crash

| Was happening | Result after recovery |
|---|---|
| A product being written (staging) | Discarded: it was never committed. The producer sees an error and may retry |
| A commit in progress | Either fully committed or not there at all (atomic) |
| An L0 segment being recorded | Cut back to its last complete frame and committed as `truncated` |
| A lifecycle change (state, pin, priority) | Applied if it reached the journal, otherwise not; never half-applied |
| The SQLite index mid-update | Repaired or rebuilt from the journal and manifests (it is only a cache) |

### 7.2 Boot recovery, in order

Before it accepts any client, `oe-stored` runs:

| Step | What | Why |
|---|---|---|
| 1 | Wipe `staging/` | Half-written products were never committed |
| 2 | Replay the journal, checking each record's CRC32C | Rebuild state; stop at the torn tail of a power cut (`OE-STORE-JTRUNC`) |
| 3 | Load the signed policy | Needed for priorities; an invalid one falls back to the initial policy (`policy_state_invalid`) |
| 4 | Check every commit's files exist with the right size | Missing or wrong → **quarantined**, kept for analysis (`OE-STORE-QUAR`) |
| 5 | Delete orphan files | Leftovers of a crash before the commit point (`OE-STORE-ORPHAN`) |
| 6 | Recover open L0 segments | Truncate to the last good frame and commit (`OE-STORE-SEGREC`) |
| 7 | Repair the index | `integrity_check`; rebuild if needed (`OE-STORE-IDX`) |
| 8 | Increment `boot_count` | Product ids stay unique across reboots |
| 9 | Re-create the reserve file, then serve | — |

Before the store even starts, `oe-store-fsck.service` runs `e2fsck` on the store's filesystem.
The report of every recovery is one event: `OE-STORE-RECOVERY` (duration, records, truncations,
quarantined, orphans, segments).

### 7.3 Proving nothing was lost

`make fsck` checks seven invariants offline; the crash suites check them after every fault:

| | Checks that |
|---|---|
| I1 | every commit verifies (hash and signature) |
| I2 | there are no orphan files |
| I3 | the index can be rebuilt and matches |
| I4 | each L0 index matches its frames |
| I5 | product ids are unique |
| I6 | every deletion has its evidence |
| I7 | required parent products are present |

Measured: 200 random `kill -9` crashes lost **0 acknowledged products** (M3, M4 gate reports).

---

## 8. Storage running out

The store reacts in steps as it fills (values in the signed policy):

| Level | Fill | Response | Event |
|---|---|---|---|
| **Green** | < 70% | Normal | — |
| **Amber** | ≥ 70% | Scratch data (R4) made evictable | `OE-STORE-PRESSURE`, `OE-STORE-EVICT` |
| **Red** | ≥ 85% | Raw (R2), then L1 (R1) and ancillary (R3) made evictable; the flight computer is asked not to record raw data | `OE-STORE-FCSIG` |
| **Black** | ≥ 95% | Only alerts and derived products (R0) accepted; the 256 MiB reserve is released for them; the flight computer refuses acquisitions | `OE-STORE-RESERVE`, `OE-FC-REFUSED` |

| Fault | Response |
|---|---|
| **A new product would not fit** | Refused (`E_NOSPACE`); the producer sees the error. Nothing already stored is touched to make room, except what policy marked evictable |
| **Pinned or unacknowledged data** | Never evicted by pressure alone unless the signed policy allows it |
| **A raw recording would fill the disk** | Prevented upstream: acquisitions stop at Red/Black, before the rings back up |

---

## 9. Processing (plugin) failures

Each plugin step runs in its own process, so a failing plugin cannot take the pipeline down.

| Fault | Response | Event |
|---|---|---|
| **A plugin raises an error** | The step fails; the rest of that run is skipped; a LOG product records the reason and stderr | `OE-PIPE-STEP-FAIL`, `OE-PIPE-SKIP` |
| **A plugin crashes** (segfault, kill) | Same; the reason says `signal N` | `OE-PIPE-STEP-FAIL` |
| **A plugin runs too long** | Killed at its `timeout_s`; same as above | `OE-PIPE-STEP-FAIL` |
| **A plugin uses too much memory** | Its memory cap (`RLIMIT_AS`, `mem_mb`) makes it fail cleanly instead of starving the board | `OE-PIPE-STEP-FAIL` |
| **A plugin dies mid-write** | Its connection closes; the store discards its staged output. Nothing half-written remains | `client_dropped` |
| **An input product never arrives** | Waits `requires_wait_s` (30 s), then the step fails as missing input | `OE-PIPE-STEP-FAIL` |
| **The LOG product itself can't be written** | Logged; the run is still marked failed | `step_failure_log_failed` |
| **A plugin asks for a tag or priority the store refuses** | Logged; the plugin's outputs stay committed | `OE-PIPE-REQ` |
| **The pipeline runtime itself fails** (a bug) | That run stops; the service keeps going | `OE-PIPE-CRASH` |
| **Two GPU plugins at once** | Prevented: `gpu_concurrency: 1` | — |

Plugins only *request* tags and priorities; they cannot delete or change stored products.

---

## 10. Downlink and the space link

| Fault | Response | Event |
|---|---|---|
| **Packets lost** | After EOF the ground NAKs the missing chunk ranges; only those are re-sent, first in the queue. Every chunk has a CRC32C | `OE-DL-NAK` |
| **Link cut mid-pass** | Sending stops while the link is down; at LOS, half-sent products go back to the queue and resume from their chunk bitmap next pass | `OE-LINK-CUT` |
| **The downlink service restarts** | Bitmaps are saved every 250 ms (atomically), so it resumes where it stopped | — |
| **The bitmap file can't be written** | Logged; the in-memory state continues | `OE-DL-STATE` |
| **The store restarts during a pass** | Telecommands arriving meanwhile are held (up to 256) and replayed on reconnect | `tc_replayed`, `tc_dropped` |
| **The ground got everything but the EOF** | The product is re-planned with just MANIFEST + EOF | — |
| **No ACK comes back** | After 3 passes, probed (MANIFEST + EOF only); the ground answers ACK or NAK | `OE-DL-ACK-TIMEOUT` |
| **Still no ACK** | After 3 retries the product is flagged `ack_overdue` and **kept**, never deleted | `OE-DL-ACK-OVERDUE` |
| **Product corrupted in transit** | The ground checks the Ed25519 manifest signature and the SHA-256; bad hash → NAK of every chunk; bad signature → empty NAK (send it again) | `OE-GW-VERIFY` |
| **A product is evicted mid-transfer** (by signed policy) | Its transfer state is dropped cleanly | `OE-DL-GONE` |
| **Sending faster than the link** | Prevented: pacing by token bucket at the pass rate, minus the HK reserve | — |

Only a hash-verified ACK moves a product to `ACKED`, and only then may policy free its space.
Details: [downlink.md](downlink.md) §9.

---

## 11. Commands, policy and trust

| Fault | Response | Event |
|---|---|---|
| **Forged or unsigned telecommand** | Every TC carries an HMAC-SHA256; a bad or missing one is rejected and counted | `OE-DL-TC-AUTH` |
| **Command refused by the store** (for example, deleting a missing product) | Logged with the error; nothing changes | `tc_failed` |
| **Bad policy upload** (unsigned, wrong key, older, malformed) | Refused; the active policy stays | `OE-STORE-POLICY` |
| **Stored policy corrupted at boot** | Falls back to the initial signed policy | `policy_state_invalid` |
| **A producer lies about a product's hash** | Commit refused (`E_HASH`), staging deleted | `OE-STORE-HASH` |
| **A client calls an operation its role may not** | Refused (`E_PERM`); sockets are per role, protected by Unix groups | — |

---

## 12. Time

Mission logic uses only the flight computer's mission time.

| Fault | Response | Event |
|---|---|---|
| **No TIME from the flight computer yet** | The FPGA refuses acquisitions until it has time | `acq_rejected` |
| **Blocks arrive before the adapter has time** | Kept and flagged `orphan` (no acquisition can be matched) | `OE-ADPT-ORPHAN` |
| **Time base changes** | Every frame carries its `time_base_version`, so data stamped under the old base stays identifiable | — |

---

## 13. What each fault can cost

| Fault | Data lost | Data kept |
|---|---|---|
| Store crash, back within the ring buffer | **Nothing** | Everything; the adapter resends |
| Store down longer than the ring buffer | Blocks beyond the buffer, counted and flagged as gaps | Everything already in the ring |
| Adapter crash | The blocks it held at that moment | The rest of the acquisition; committed data |
| FPGA crash | Blocks inside the FPGA at that moment | What the old ring held (delivered and sealed) |
| Power cut | The ring contents and the last partial frame of each open segment | Everything committed, and each open segment up to its last complete frame |
| Plugin failure | That step's outputs (none committed) | Its inputs and the raw data; a LOG product explains the failure |
| Link cut / packet loss | Nothing (resent) | Everything; only missing chunks go again |
| Disk full | New lower-priority data (refused at Black) | Alerts and derived products; anything pinned or not yet ACKed |

---

## 14. How faults are tested

| Test | Fault injected | Proves |
|---|---|---|
| `tests/faults/test_store_kill.py` (200 iterations) | `kill -9` of the store at random points and named crash points | Invariants I1–I7 hold; no acknowledged product lost |
| `tests/faults/test_store_kill_reopen.py` | Store killed and reopened | Recovery is repeatable |
| `tests/faults/test_ring_faults.py` | Adapter killed holding every slot; FPGA killed mid-acquisition; dead adapter's queued request | Ring capacity restored; switch to the new ring; no wrong bytes stored |
| `tests/faults/test_powercut_tool.py` + 20 real power pulls (M8, on the Jetson) | Power removed during ingest | Recovery + `boot_count` + fsck after each pull |
| `tests/integration/test_m2_chain.py` | Stalled consumer; CRC corruption; a subscriber holding frames | Drops counted, gaps flagged, CRC flagged, references revoked |
| `tests/integration/test_m3_chain.py` | Store killed mid-acquisition | The acquisition is stored complete, no duplicates |
| `tests/integration/test_m4_fill.py` | Store filled to Black | Pressure levels, eviction, FC signals, reserve |
| `tests/integration/test_m5_pipeline_faults.py` | Plugin error, crash, timeout, blown memory limit, missing input | Failed steps, no staging residue, service keeps running |
| `tests/integration/test_m6_downlink.py` | Packet loss, link cut, downlink killed mid-transfer, missing ACKs, forged TCs | NAK repair, resume without full resend, bitmap resume, probe then flag (never delete), TC rejected |
| `tests/e2e/test_m6_chain.py` | 1% packet loss on real products | Alert first, NAK repair, ACK loop |
| `make demo` / console fault buttons | Kill the store mid-acquisition, cut the link, fill the store | The whole system recovers live, with the events shown |
| `Ring.*` in `cpp/tests/test_ring.cpp` | Crashed reader; recreated ring | Leaked slots found exactly; recreation detected |

---

## 15. Not covered yet

| Gap | Why it matters |
|---|---|
| **The blocks a crashed adapter held are lost**, and the next segment has no `gap_before` flag for them | The missing sequence numbers are visible between segments, but not flagged |
| **Whole-board reboot loses the rings** | The last 13–17 s of unsaved sensor data; only a bigger ring *plus* fast recovery would help, and RAM is lost anyway |
| **A disk slower than the sensors** | No buffer size helps a long acquisition; measure with `bench-ingest.sh --jetson` |
| **Ring buffer capped at 256 slots** (13 s for SAR) | Longer outages need the `OE_MAX_SLOTS` contract change (CR-M8-1, `docs/gates/M8.md`) |
| **No hardware watchdog** | If the kernel itself hangs, nothing restarts the board (flight image item) |
| **No peer-credential checks on sockets** | Roles rely on Unix groups; `SO_PEERCRED` is a planned hardening |
| **GPU memory is not in HK** | A GPU memory problem shows only in `tegrastats` |
| **Single store device** | No mirror: a failed eMMC loses the store. A flight design would add redundancy |
