# Downlink: getting the most out of every ground pass

How OrbitEdge decides **what** to send, **in what order**, and **how fast**, so that each
contact between the satellite and the ground carries the most valuable data the link allows. It
also covers what happens when packets are lost or the link drops. Packet formats are in
[interface_contract.md](interface_contract.md) §12. What is stored and when it is deleted is in
[storage.md](storage.md).

Code: [py/orbitedge/downlink/](../py/orbitedge/downlink/) (`oe-downlink`): `planner.py` (what
fits and in what order), `__main__.py` (passes, pacing, ACK/NAK), `protocol.py` (packets),
`state.py` (resume bitmaps). Config: [config/services/oe-downlink.yaml](../config/services/oe-downlink.yaml).

**Contents**
1. [At a glance](#1-at-a-glance)
2. [The problem](#2-the-problem)
3. [Inputs: what the downlink knows](#3-inputs-what-the-downlink-knows)
4. [A pass, step by step](#4-a-pass-step-by-step)
5. [Budget: how much fits in a pass](#5-budget-how-much-fits-in-a-pass)
6. [Order: what goes first](#6-order-what-goes-first)
7. [Packing: filling the pass](#7-packing-filling-the-pass)
8. [Pacing: sending at exactly the link rate](#8-pacing-sending-at-exactly-the-link-rate)
9. [Reliability: losses, cuts and missing ACKs](#9-reliability-losses-cuts-and-missing-acks)
10. [Not wasting the link](#10-not-wasting-the-link)
11. [Worked example](#11-worked-example)
12. [Tuning](#12-tuning)
13. [Planned: onboard compression](#13-planned-onboard-compression)
14. [Monitoring](#14-monitoring)

---

## 1. At a glance

- **The link is the bottleneck.** The satellite can acquire data much faster than it can send
  it, and it can only send during short ground passes.
- **Every pass has a byte budget:** `rate × pass duration × 0.9`, minus a small reserve for
  housekeeping.
- **The most valuable data goes first.** Alerts and other R0 products lead every pass. The rest
  follows by a priority that the onboard processing sets (cloudy scenes rank low, scenes with
  detections rank high).
- **The pass is filled, not overfilled.** Products are packed greedily into the budget; one too
  big for any pass is sent in parts across several passes.
- **Sending is paced to the link rate** in mission time, and only while the radio reports lock.
- **Nothing that arrived is sent twice.** A per-product chunk bitmap survives link cuts and
  restarts; the ground asks only for the missing chunks (NAK).
- **Space is freed only by proof.** Onboard data becomes deletable only after the ground ACKs it
  with a matching SHA-256.

---

## 2. The problem

A satellite in low Earth orbit sees a ground station for only a few minutes at a time, a few
times a day. During those minutes the link has a fixed rate. Everything collected since the last
pass has to compete for that window.

| Constraint | What it means for the downlink |
|---|---|
| **Short contacts** | Only `los − aos` seconds per pass (AOS = acquisition of signal, LOS = loss of signal) |
| **Fixed bandwidth** | A known rate in bytes per second for that pass |
| **Lossy link** | Some packets never arrive; the link may drop mid-pass |
| **Slow uplink** | ACKs and NAKs come back with a delay, sometimes only in the next pass |
| **Data arrives faster than it leaves** | At ~76 MB/s per sensor, minutes of imaging produce far more than one pass can carry |

So the downlink must answer, for every pass: **which products, in what order, how many bytes,
at what pace**, and what to do about what did not make it.

---

## 3. Inputs: what the downlink knows

| Input | From | Gives |
|---|---|---|
| `CONTACT_PLAN` | flight computer (`oe-sim-fc`) | Every pass in the next 24 h: `pass_id, aos_ns, los_ns, rate_bytes_per_s, uplink_latency_ms` |
| `TIME` | flight computer | Mission time, so passes and pacing follow the spacecraft clock |
| `LINK_STATUS` | link (via the FC), 5 Hz | `up` / `cut`: whether the radio has lock right now |
| `ACQ_CMD` | flight computer | Acquisition windows, so data still being recorded is held back |
| Store `QUERY` / `OPEN` | `oe-stored` | Products waiting to go (`STORED`, `QUEUED`), their class, priority and size; read-only fds to their bytes |
| Store `usage` | `oe-stored` | Ack timeout and retry limits from the signed policy |
| Pipeline HK | `oe-pipeline` (via the FC) | Acquisitions still being processed |
| `TC` (ACK, NAK, …) | ground, via link and FC | What the ground received, verified, or is missing |

In flight, the contact plan would come from ground planning through the flight computer; in
the MVP the FC simulator publishes it.

---

## 4. A pass, step by step

```
            AOS                                                          LOS
             │                                                            │
 before ─────┼──── plan ── send (paced) ── replan every 0.5 s ── send ────┼──── after
             │                                                            │
             │  1. budget = rate × (los − aos) × 0.9                      │  6. unfinished → resume next pass
             │  2. order: R0 → alerts → priority                          │  7. count passes for ack timeouts
             │  3. pack greedily, mark planned products QUEUED            │  8. save bitmaps
             │  4. send MANIFEST → CHUNKs → EOF, paced at the rate        │
             │  5. ground: ACK (verified) or NAK (missing chunks)         │
```

| Step | What happens | Product state |
|---|---|---|
| **AOS** | Pass opens; the budget is computed. Joining late (after a restart) budgets only what is left | — |
| **Plan** | Eligible products are ordered and packed into the budget | `STORED → QUEUED` |
| **Send** | MANIFEST, then the unsent chunks, then EOF, paced at the rate | `QUEUED → TRANSMITTING → TRANSMITTED` |
| **Replan** | Every 0.5 s when idle: new products, NAK repairs and leftovers fill the remaining budget | `STORED → QUEUED` |
| **ACK** | The ground verified the product; it may now be evicted onboard | `→ ACKED` |
| **NAK** | The ground lists missing chunks; only those go, at the head of the queue | `TRANSMITTED → QUEUED` |
| **LOS** | Anything half-sent resumes next pass from its bitmap; planned but unsent goes back | `TRANSMITTING → QUEUED`, `QUEUED → STORED` |

---

## 5. Budget: how much fits in a pass

```
payload rate = max(pass rate − hk_reserve, pass rate ÷ 2)
pass budget  = payload rate × (los − aos) × pass_fill
```

| Term | Value | Why |
|---|---|---|
| `pass rate` | from the contact plan | The link's rate for this pass |
| `hk_reserve` | 8 KiB/s (`downlink_protocol.hk_reserve_bytes_per_s`) | Room for the FC's 1 Hz `HK_FRAME`, so the ground sees spacecraft health during the pass. Never more than half the rate |
| `los − aos` | from the contact plan | Contact time, in mission seconds |
| `pass_fill` | 0.9 | 10% margin for packet overhead, NAK repairs and timing jitter at the start and end of a pass |

**Cost of a product** in the budget:

```
cost = manifest bytes + unsent chunks × (61 440 + 128) + 80 (EOF)
```

Each chunk carries 60 KiB of data and ~128 bytes of header, so the protocol overhead is about
**0.2%**. A product already partly sent costs only its remaining chunks.

---

## 6. Order: what goes first

Products are sorted by four keys, in this order:

| # | Key | Effect |
|---|---|---|
| 1 | **Retention class R0 first** | Alerts, detections, cloud masks and failure logs: small and most valuable. They lead every pass |
| 2 | **`first_types`** (`alert.`) | Within that, ship alerts go first. In the demo the alert reaches the ground within a second of AOS |
| 3 | **Current priority**, highest first | Set onboard by the prioritiser plugin |
| 4 | **Product id**, oldest first | Ties go to the older product |

**Where the priority comes from** (values from the signed policy):

```
priority = class base + 50 × plugin score + 1.0 × age in hours      (× 0.1 if the scene was rejected)
           clamped to the policy bounds [0, 2000]
class base: R0 1000 · R1 100 · R3 50 · R2 10 · R4 0
```

- **Plugin score:** e.g. 1.0 if `ship_detect` found ships; `1 − cloud fraction` from
  `cloud_screen`.
- **Age:** the product's age when the prioritiser runs. It is computed once, at the end of the
  acquisition's pipeline run, not raised again while the product waits.
- **Rejected scenes** (`cloud_screen` above the cloud threshold) drop to a tenth.
- **The ground can override:** `PIN` keeps a product onboard; the policy can be replaced by a
  signed `POLICY` telecommand.

**Manifests before data.** R0 products go as one unit (manifest, chunks, EOF). For everything
else, all planned manifests go before any bulk data. The ground catalogue therefore learns early
in the pass about everything that is coming, even if the data itself arrives later.

---

## 7. Packing: filling the pass

The planner (`plan_pass`) walks the ordered list once:

| Case | Decision |
|---|---|
| The product's remaining cost fits the budget left | Take it whole |
| It is **bigger than a whole pass** budget | Take as many chunks as fit (**partial send**); the rest resumes next pass from the bitmap |
| It would fit a pass, but not what is left of this one | **Wait** for the next pass (listed as `waiting`), and carry on with smaller products further down |

- **Greedy with skipping:** a big product that does not fit does not block smaller ones behind
  it, so the budget is filled.
- **Replanning every 0.5 s** (`replan_ms`) during the pass picks up products committed after AOS
  (e.g. a new alert), NAK repairs, and budget freed when something finished early.
- **NAK repairs jump the queue:** they are small, and finishing a product lets the ground ACK it
  and the onboard store free its space.

---

## 8. Pacing: sending at exactly the link rate

Packets are paced by a **token bucket in mission time**:

| Rule | Why |
|---|---|
| Tokens accrue at the payload rate; a packet goes only if enough tokens are available | Never ahead of the link rate, not even by one packet, so the radio's buffer is never overrun |
| Bucket depth 16 chunks (~1 MiB, `burst_chunks`) | A short stall (an fsync, a store query) is caught up afterwards instead of losing pass capacity |
| Mission time, not wall time | Pacing follows the spacecraft clock, so it stays correct when the simulator runs time faster |
| Send only while `LINK_STATUS` says `up` and is younger than 1 s | No point transmitting into a link that has lost lock |
| A failed send retries the same packet | Nothing advances until the packet actually leaves |

The link simulator (`oe-sim-link`) enforces the same rate on its side with its own bucket
(2 MiB), so a sender that overran it would see drops.

---

## 9. Reliability: losses, cuts and missing ACKs

| Problem | How OrbitEdge handles it |
|---|---|
| **Packets lost** | After EOF the ground NAKs the missing chunk ranges. Only those are re-sent, first in the queue. Every chunk has a CRC32C |
| **Link cut mid-pass** | Sending stops while `LINK_STATUS` is down. At LOS, half-sent products go back to `QUEUED` and resume from the chunk bitmap next pass |
| **Downlink restarts** | The bitmaps are checkpointed every 250 ms to `state.cbor` (outside the store, written atomically), so a restart resumes where it stopped |
| **Store restarts** | Telecommands that arrive meanwhile are held and replayed on reconnect |
| **Ground got everything but the EOF** | The product is planned again with just MANIFEST + EOF |
| **No ACK arrives** | After `ack_timeout_passes` (3) the product is probed: MANIFEST + EOF only, not a full resend. The ground answers ACK or NAK with exactly what it lacks |
| **Still no ACK** | After `max_retries` (3) the product is flagged (`ack_overdue` in HK) and **kept**. It is never deleted for lack of an ACK |
| **Corrupted on arrival** | The ground checks the Ed25519 manifest signature and the SHA-256. A bad signature gets `NAK []`; a bad hash gets a NAK of every chunk |
| **Forged telecommand** | Every TC carries an HMAC-SHA256; a bad one is rejected and counted |

**ACK frees space.** Only a hash-matched ACK moves a product to `ACKED`, after which the
retention policy may evict it onboard. This closes the loop between the downlink and the store.

---

## 10. Not wasting the link

Bytes that should not go down never get into the plan:

| Mechanism | Effect |
|---|---|
| **Process onboard, send products** | A ship alert with 12 image chips is about 50 kB; the raw SAR echo it came from is tens of MB. The alert goes first, the raw waits |
| **Cloud screening** | A rejected scene's priority drops to a tenth, and its raw data becomes evictable after a grace period, so it rarely competes for the link |
| **Raw optional after L1 ACK** | Once the ground has the calibrated L1, the raw L0 it came from may be evicted instead of sent (`raw_optional_after_l1_ack`) |
| **Hold while processing** (`hold_raw`) | An acquisition's products (except R0) stay out of the plan while it is still recording or the pipeline is working on it, so they go down with their final priority and an ACK cannot free data a run still needs. Bounded by `max_hold_s` (30 min) |
| **Scratch never goes** | Level `SCRATCH` is excluded (`exclude_levels`) |
| **Probes, not resends** | On a missing ACK only MANIFEST + EOF are sent, not the whole product |
| **Bitmap resume** | A cut costs only the chunks in flight, not the product |

---

## 11. Worked example

**The demo pass** (`config/scenario/demo.yaml`): 768 KiB/s, a 10-minute pass.

| Step | Value |
|---|---|
| Pass rate | 786 432 B/s |
| Payload rate | 786 432 − 8 192 = **778 240 B/s** |
| Contact time | 600 s |
| Budget | 778 240 × 600 × 0.9 ≈ **420 MB (~401 MiB)** |
| Chunk overhead | 128 / 61 440 ≈ 0.2% |

In the demo, pass 1 is deliberately sized so the R0 products, the clear-scene L1, its preview
and the SAR quick-look fit, and the cloudy scene's L1 does not. The link is cut halfway and
resumes in pass 2.

**An illustrative flight case.** An X-band link at 150 Mbit/s (~18.75 MB/s) over an 8-minute
pass gives about 18.75 × 480 × 0.9 ≈ **8 GB per pass**. Ten minutes of imaging at 76 MB/s is
~45 GB ([storage.md](storage.md), "Sizing the store"). Sending everything raw would take about
six passes; this is why the downlink sends processed products and alerts first, and why
the store must hold the backlog between contacts.

---

## 12. Tuning

| Setting | Default | Where | Effect |
|---|---|---|---|
| `pass_fill` | 0.9 | `oe-downlink.yaml` | Share of the theoretical capacity that is planned |
| `burst_chunks` | 16 | `oe-downlink.yaml` | Catch-up depth after a stall. Needs UDP buffers ≥ 1 MiB on each hop (`net.core.rmem_max`) |
| `first_types` | `["alert."]` | `oe-downlink.yaml` | Types that lead within R0 |
| `exclude_levels` | `["SCRATCH"]` | `oe-downlink.yaml` | Levels never sent |
| `replan_ms` | 500 | `oe-downlink.yaml` | How often an idle pass looks for more to send |
| `checkpoint_ms` | 250 | `oe-downlink.yaml` | Bitmap save interval |
| `link_status_timeout_ms` | 1000 | `oe-downlink.yaml` | No `LINK_STATUS` for this long = link down |
| `hold_raw.*` | enabled; settle 120 s, max 1800 s | `oe-downlink.yaml` | Holding acquisitions that are still being processed |
| `chunk_bytes` | 61 440 | `common.yaml` (`downlink_protocol`) | Chunk size; same on both ends; must fit one datagram |
| `hk_reserve_bytes_per_s` | 8 192 | `common.yaml` | Bandwidth kept for housekeeping |
| `ack_timeout_passes`, `max_retries` | 3, 3 | signed policy | Probing and flagging of unacknowledged products |
| `priority.*` | see §6 | signed policy | Class bases and weights of the priority formula |

---

## 13. Planned: onboard compression

> **Status: planned.** The manifest already has a `compression` field (`none | zstd`), but
> every product is sent uncompressed today. The Jetson-accelerated codecs below come on top of
> that and get benchmarked on the board. nvCOMP is outside BRIEF §10, so it will be listed in a
> gate report as a new dependency.

**Why.** Compression multiplies what each pass carries. Doing it on the Orin's accelerators
keeps the CPU free for processing.

| | Onboard (Jetson AGX Orin) | Ground |
|---|---|---|
| **Science products** (L0 raw, L1 rasters, SAR imagery) | Lossless, GPU-accelerated with NVIDIA **nvCOMP** (e.g. zstd, LZ4, deflate, Bitcomp). Every bit is kept | The gateway decompresses (nvCOMP on a GPU, or standard CPU codecs) and checks the SHA-256 against the signed manifest |
| **Previews and quick-looks** (RGB preview, SAR quick-look, alert chips) | **Hardware JPEG** on the Orin's NVJPG engine | A standard JPEG decoder; the console shows the image right away |

**Rules**
- **Recorded in the manifest:** the codec, its parameters, and the sizes before and after, so
  the ground knows exactly how to restore each product.
- **After commit, off the fast path:** the raw product is committed first; ingest never waits on
  the encoder.
- **Integrity end to end:** the ground checks the decompressed result against the hash taken
  onboard *before* compression. Only a match is ACKed, and only then can eviction free the
  space.
- **Budget uses the compressed size:** the planner costs a product by what actually goes down,
  so more products fit each pass.
- **Same interface in dev:** without a Jetson, the codec interface falls back to CPU
  implementations (zstd; JPEG via a CPU encoder).

---

## 14. Monitoring

**Housekeeping** (`oe-downlink` HK, 1 Hz; on the ground console during a pass):
`pass_id, in_pass, link_up, budget, bytes_sent, queue_depth, waiting, held, chunks_sent,
chunks_resent, acks, naks, ack_timeouts, ack_overdue, tc_rejected, send_blocked`.

**Log events** ([event-codes.md](event-codes.md)):

| Code | When |
|---|---|
| `OE-DL-PASS` | `pass_start` (budget, rate, duration) and `pass_end` (bytes sent vs capacity, send order, waiting) |
| `OE-DL-PLAN` | Each plan: items, planned bytes, budget left, waiting products |
| `OE-DL-TX` | A product fully transmitted (chunks, probe, retries) |
| `OE-DL-ACK` / `OE-DL-NAK` | Ground acknowledged / asked for chunks |
| `OE-DL-ACK-TIMEOUT` / `OE-DL-ACK-OVERDUE` | Probe sent / product flagged after `max_retries` |
| `OE-DL-TC-AUTH` | Telecommand rejected (bad HMAC or unknown type) |

The `pass_end` line answers the key question for each pass: how much of the capacity was used,
in what order products went, and what is still waiting.
