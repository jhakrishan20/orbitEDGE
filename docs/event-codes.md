# Event codes (BRIEF §13)

Every structured log line carries an `event` field. Operationally significant events use a
stable `event` code (also mirrored in an `OE-*` code here) so dashboards and tests can match on
them. This table grows as each milestone lands.

| `event` | Code | Emitted by | Meaning |
|---|---|---|---|
| `service_start` | OE-SVC-START | all services | Service entered its run loop |
| `service_stop` | OE-SVC-STOP | all services | Clean shutdown after a stop signal |
| `hk_send_failed` | OE-HK-DROP | all services | An HK datagram could not be sent (sink down / buffer full) |
| `hk_rx` | OE-HK-RX | oe-sim-fc | FC HK sink received a frame |
| `hk_sink_listening` | OE-HK-SINK | oe-sim-fc | FC HK sink bound and listening |
| `child_started` | OE-SUP-START | oe-supervisor | A child service was launched |
| `child_exited` | OE-SUP-EXIT | oe-supervisor | A child exited (unexpectedly, in M0) |
| `child_start_failed` | OE-SUP-NOEXE | oe-supervisor | A child could not be launched (missing executable) |
| `child_kill` | OE-SUP-KILL | oe-supervisor | A child ignored SIGTERM and was killed |
| `shutdown_begin` / `shutdown_done` | OE-SUP-DOWN | oe-supervisor | Supervisor shutdown sequence |

| `fatal` | OE-SVC-FATAL | C++ services | Startup/config error; process exits with code 2 |

## Data plane (M2)

| `event` | Code | Emitted by | Meaning |
|---|---|---|---|
| `ring_created` | OE-RING-CREATE | oe-sim-fpga | C1 ring created in POSIX shm (geometry logged) |
| `ring_undersized` | OE-RING-SIZE | oe-sim-fpga | slot_count below `min_buffer_s` of peak block rate |
| `ring_drop` | **OE-RING-DROP** | oe-sim-fpga | No free slot: whole block dropped and counted (seq consumed) |
| `acq_accepted` / `acq_rejected` | OE-FPGA-ACQ | oe-sim-fpga | ACQ_CMD accepted (lead logged) / refused (no TIME, stream busy) |
| `acq_replayed` | OE-FPGA-DONE | oe-sim-fpga | Replay finished: blocks, produced, dropped |
| `scene_load_failed` | OE-FPGA-SCENE | oe-sim-fpga | Scene file missing/invalid; acquisition produces nothing |
| `fault_armed` / `fpga_crc_injected` | OE-FAULT-CRC | oe-sim-fpga | CRC-corruption fault armed / applied to a block |
| `ring_attached` | OE-RING-ATTACH | adapters | Consumer attached to the stream's ring |
| `adapter_gap` | **OE-ADPT-GAP** | adapters | Seq gap: `missing`, `drops_since_last`, `consistent` |
| `adapter_crc_error` | **OE-ADPT-CRC** | adapters | Payload CRC mismatch; block kept and flagged `crc_error` |
| `adapter_orphan` | **OE-ADPT-ORPHAN** | adapters | Block outside every acquisition window; kept, flagged |
| `adapter_truncated` | OE-ADPT-TRUNC | adapters | Payload shorter than its header/dims say; flagged |
| `segment_opened` / `segment_sealed` | OE-ADPT-SEG | adapters | L0 segment opened / sealed (reason) |
| `segment_no_eoa` | OE-ADPT-NOEOA | adapters | Window ended without end-of-acquisition; sealed anyway |
| `l0_connected` / `l0_disconnected` | OE-ADPT-L0 | adapters | L0 writer link up / down (queued and in-flight counts) |
| `l0_append_failed` / `l0_open_failed` / `l0_seal_failed` | OE-ADPT-L0ERR | adapters | Store answered with an error |
| `subscriber_revoked` | **OE-ADPT-REVOKE** | adapters | Live subscriber held a frame past `frame_deadline_ms` |
| `subscriber_skipped` | OE-ADPT-SKIP | adapters | Subscriber socket full; it missed a frame (fast path never waits) |
| `acq_cmd_sent` | OE-FC-ACQ | oe-sim-fc | ACQ_CMD issued (start/end mission time) |
| `fc_rate` | OE-FC-RATE | oe-sim-fc | Mission clock rate changed (20x <-> 1x) |

Planned (reserved for later milestones): `OE-DL-NAK`, `OE-DL-ACK`.

## Store (M3)

| `event` | Code | Emitted by | Meaning |
|---|---|---|---|
| `store_recovered` | **OE-STORE-RECOVERY** | oe-stored | Boot recovery done (§6.6 order): `duration_ms`, journal records/truncation, quarantined, orphans deleted, segments recovered/dropped, frames dropped, index rows fixed / rebuilt, `boot_count` |
| `store_ready` | OE-STORE-READY | oe-stored | Role sockets listening (only after recovery) |
| `store_shutdown` | OE-STORE-STOP | oe-stored | Clean stop: open segments sealed (`shutdown`), staging aborted; final HK |
| `journal_truncated` | OE-STORE-JTRUNC | oe-stored | Journal replay stopped at a bad CRC; the tail was cut (`dropped_bytes`) |
| `product_quarantined` | **OE-STORE-QUAR** | oe-stored | A COMMIT's object or manifest is missing / wrong size; files moved to `quarantine/`, journaled |
| `orphan_deleted` | OE-STORE-ORPHAN | oe-stored | Object / manifest / segment file without a COMMIT deleted at boot |
| `segment_recovered` | OE-STORE-SEGREC | oe-stored | Unsealed segment rescanned: frames kept, entries/bytes dropped; sealed as `truncated` |
| `segment_committed` | OE-STORE-SEAL | oe-stored | L0 segment sealed and committed (`reason`: eoa / max_bytes / shutdown / recovery) |
| `commit_hash_mismatch` | OE-STORE-HASH | oe-stored | Producer's claimed SHA-256 differs; `E_HASH`, staging deleted |
| `index_open_failed` / `index_rebuild` | OE-STORE-IDX | oe-stored | `index.db` unreadable or failed `integrity_check`; rebuilt from manifests + journal |
| `signing_key_created` | OE-STORE-KEYGEN | oe-stored | Dev only (`dev_keygen`): Ed25519 seed generated on first start |
| `op_failed` | OE-STORE-OPERR | oe-stored | An API op failed internally (`E_INTERNAL`) |
| `client_dropped` | — | oe-stored | A client connection failed (send error); its staged products were aborted |

## Store lifecycle and policy (M4)

| `event` | Code | Emitted by | Meaning |
|---|---|---|---|
| `policy_active` | OE-STORE-POLICY | oe-stored | Boot: the active signed policy (`policy_version`), from `state/policy.cbor` or `initial_policy` |
| `policy_applied` | **OE-STORE-POLICY** | oe-stored | `apply_policy` accepted: new `policy_version`, `sha256`, `by` (role); journaled |
| `policy_rejected` | **OE-STORE-POLICY** | oe-stored | `apply_policy` refused (`E_POLICY`): unsigned, wrong key, non-canonical, bad content or not newer |
| `policy_state_invalid` | OE-STORE-POLICY | oe-stored | `state/policy.cbor` failed verification at boot; falls back to `initial_policy` |
| `pressure_changed` | **OE-STORE-PRESSURE** | oe-stored | Level change green/amber/red/black (`from`, `to`, `fill`, `used`, `usable`); journaled |
| `product_evicted` | **OE-STORE-EVICT** | oe-stored | Product made EVICTABLE by a policy rule (`rule`: pressure_amber_r4, pressure_red_r2/r1/r3, rejected_scene, l1_acked_raw_optional); journaled |
| `reserve_allocated` / `reserve_released` | OE-STORE-RESERVE | oe-stored | Emergency reserve file re-created after Black / given up on entering Black |
| `reserve_alloc_failed` | OE-STORE-RESERVE | oe-stored | `posix_fallocate` of the reserve failed (treated as released) |
| `acquisition_tagged` | OE-STORE-TAG | oe-stored | Pipeline tagged an acquisition (e.g. `rejected_scene`); journaled |
| `fc_pressure_signal` | **OE-STORE-FCSIG** | oe-stored | Change of `REQ_NO_L0_ACQ` (Red/Black) or `REFUSE_ACQ` (Black) sent to the FC; repeated each 1 s |
| `fc_no_l0_acq` / `fc_refuse_acq` | — | oe-sim-fc | Store pressure signal received (`active`, `pressure`) |
| `acq_refused` | OE-FC-REFUSED | oe-sim-fc | Acquisition (scheduled or `SIM_ACQUIRE`) refused while a store signal is active |

State transitions, pins, priority changes and deletions are not logged per product; they are
journaled (`STATE` / `PIN` / `PRIORITY` records) and published on the `state_changed` topic.
