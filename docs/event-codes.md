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
| `ring_lock_failed` | OE-RING-LOCK | oe-sim-fpga | `rings.lock_memory` set but `mlock` refused (raise RLIMIT_MEMLOCK); the ring works, but may be swapped |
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
| `ring_slots_reclaimed` | **OE-ADPT-RECLAIM** | adapters | On attach: slots a crashed previous adapter held were returned to the free list (`slots`, `slot_ids`) |
| `ring_reclaim_deferred` | OE-ADPT-RECLAIM | adapters | Reclaim postponed: the producer's heartbeat is not moving (retried each second) |
| `ring_replaced` | **OE-ADPT-RING** | adapters | The producer re-created (`recreated`) or removed (`removed`) the ring; the old one is drained and its segments sealed `ring_replaced` |
| `ring_retired` / `ring_retire_forced` | OE-ADPT-RING | adapters | Old ring dropped, new one attached next / drain timed out: `frames_discarded` |
| `acq_cmd_sent` | OE-FC-ACQ | oe-sim-fc | ACQ_CMD issued (start/end mission time) |
| `fc_rate` | OE-FC-RATE | oe-sim-fc | Mission clock rate changed (20x <-> 1x) |

Planned (reserved for later milestones): `OE-DL-NAK`, `OE-DL-ACK`.

## Store (M3)

| `event` | Code | Emitted by | Meaning |
|---|---|---|---|
| `store_recovered` | **OE-STORE-RECOVERY** | oe-stored | Boot recovery done (§6.6 order): `duration_ms`, journal records/truncation, quarantined, orphans deleted, segments recovered/dropped, frames dropped, index rows fixed / rebuilt, `boot_count` |
| `store_ready` | OE-STORE-READY | oe-stored | Role sockets listening (only after recovery) |
| `stale_append_dropped` | **OE-STORE-STALE** | oe-stored | `append_frame` from an adapter that had already hung up: not read (its slot may hold another block) |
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
| `pipeline_loaded` | — | oe-pipeline | Boot: DAGs, plugins and live plugins loaded (`gpu_mode`) |
| `store_connected` / `store_unavailable` / `store_disconnected` | — | oe-pipeline | Store API connection state (subscribed to `committed`) |
| `run_queued` | — | oe-pipeline | A committed product matched a DAG trigger (`pipeline`, `trigger`, `acq_id`) |
| `run_done` | OE-PIPE-RUN | oe-pipeline | Every step of a run succeeded (`wall_ms`) |
| `run_aborted` | OE-PIPE-RUN | oe-pipeline | A run stopped because the service is shutting down (no LOG product) |
| `run_crashed` | **OE-PIPE-CRASH** | oe-pipeline | The runtime itself raised while running a DAG (a bug; the service keeps going) |
| `step_start` / `step_done` | — | oe-pipeline | A step subprocess started / succeeded (`outputs`, `metrics`: wall, max RSS, backend) |
| `step_failed` | **OE-PIPE-STEP-FAIL** | oe-pipeline | A step failed: error, crash (`signal N`), timeout, or missing input (`reason`) |
| `step_failure_logged` | **OE-PIPE-STEP-FAIL** | oe-pipeline | The failure was committed as a `log.pipeline.step_failed` LOG product (`product_id`) |
| `step_failure_log_failed` | OE-PIPE-STEP-FAIL | oe-pipeline | The LOG product itself could not be written (store error) |
| `step_skipped` | OE-PIPE-SKIP | oe-pipeline | A step not run because an earlier step of the run failed |
| `plugin_failed` | OE-PIPE-STEP-FAIL | oe-pipeline/<plugin> | The plugin raised inside its subprocess (`error`) |
| `acquisition_tagged` | OE-PIPE-TAG | oe-pipeline | A step's tag request applied (`tags`, e.g. `rejected_scene`) |
| `priorities_set` | OE-PIPE-PRIO | oe-pipeline | A step's priority requests applied with `set_priority` (`n`) |
| `request_failed` | **OE-PIPE-REQ** | oe-pipeline | The store refused a tag/priority request (`error`) |
| `live_plugin_started` / `live_plugin_exited` | OE-PIPE-LIVE | oe-pipeline | A live plugin subprocess started / died (restarted with back-off) |
| `live_subscribed` / `live_unsubscribed` | — | oe-pipeline/live_stats | Connected to / lost an adapter subscriber socket |
| `live_frame_revoked` | **OE-LIVE-REVOKED** | oe-pipeline/live_stats | The adapter revoked a frame held past `frame_deadline_ms` (adapter side: OE-ADPT-REVOKE) |
| `quicklook_done`, `ships_detected`, `msi_l1_done`, `cloud_screened`, `priorities_computed` | — | oe-pipeline/<plugin> | Plugin results (backend and runtime, detections, cloud fraction, ...) |

## Downlink, link and ground (M6)

| `event` | Code | Emitted by | Meaning |
|---|---|---|---|
| `pass_added` | OE-FC-PASS | oe-sim-fc | A ground pass entered the contact plan (`pass_id`, `aos_ns`, `los_ns`, rate, uplink latency) |
| `downlink_ready` / `store_connected` / `store_lost` | — | oe-downlink | Boot (chunk size, tracked transfers); store API state (ack policy values) |
| `pass_start` / `pass_end` | **OE-DL-PASS** | oe-downlink | AOS: `budget`; LOS: `bytes_sent`, `capacity`, send `order`, `waiting` (did not fit) |
| `pass_plan` | OE-DL-PLAN | oe-downlink | A plan for the pass (items `[kind, product_id, max_chunks]`, `planned_bytes`, `waiting`) |
| `link_status` | — | oe-downlink | Link lock changed (LINK_STATUS from the link, via the FC) |
| `product_transmitted` | OE-DL-TX | oe-downlink | EOF sent (`total`, cumulative `chunks_sent`, `probe`, `retries`); state TRANSMITTED |
| `product_acked` / `ack_repeat` | **OE-DL-ACK** | oe-downlink | Authenticated ACK applied (`ACKED`, hash checked by the store) / ACK for an already-acked product |
| `product_naked` | **OE-DL-NAK** | oe-downlink | NAK applied: `missing` chunks marked unsent, product re-queued (repair goes next) |
| `ack_timeout` | **OE-DL-ACK-TIMEOUT** | oe-downlink | No ACK within `ack_timeout_passes`: re-queued as a probe (MANIFEST + EOF), `retry` n |
| `ack_overdue` | **OE-DL-ACK-OVERDUE** | oe-downlink | `max_retries` reached: kept, flagged in HK `ack_overdue`, never deleted |
| `tc_rejected` | **OE-DL-TC-AUTH** | oe-downlink | Telecommand refused: bad / missing HMAC or unknown type |
| `tc_applied` / `tc_failed` / `tc_dropped` / `tc_replayed` | OE-DL-TC | oe-downlink | PIN / UNPIN / DELETE / POLICY applied; refused by the store (`error`); hold queue (256) full while the store is down; a held TC applied after the reconnect |
| `product_gone` | OE-DL-GONE | oe-downlink | A product was evicted by signed policy mid-transfer (EVICTABLE/DELETED): its transfer state is dropped |
| `set_state_failed` / `open_failed` | — | oe-downlink | A lifecycle move or product open was refused |
| `state_save_failed` | **OE-DL-STATE** | oe-downlink | The bitmap/ack state file could not be written |
| `link_up` / `link_down` | OE-LINK-STATE | oe-sim-link | Link open/closed (pass window and cut) |
| `link_cut` / `link_restored` | **OE-LINK-CUT** | oe-sim-link | Fault: link cut / restored from the control port |
| `link_set` | — | oe-sim-link | Loss settings changed (`loss_pct`, `uplink_loss_pct`) |
| `gw_manifest` | OE-GW-MANIFEST | oe-ground-gw | First MANIFEST of a product received (`seq`: datagram order) |
| `gw_product_verified` | **OE-GW-VERIFIED** | oe-ground-gw | SHA-256 and Ed25519 manifest signature verified, catalogued (`passes`, `preview`) |
| `gw_ack_sent` / `gw_nak_sent` | OE-GW-ACK / OE-GW-NAK | oe-ground-gw | ACK (also re-ACK for a repeated EOF) / NAK with `ranges` and `chunks` missing |
| `gw_verify_failed` / `gw_catalogue_failed` | **OE-GW-VERIFY** | oe-ground-gw | Hash or signature check failed (re-asked) / the catalogue write failed |
| `gw_preview_failed` | — | oe-ground-gw | A preview could not be made (the product is still catalogued and ACKed) |

## Supervisor, modes and console (M7)

| `event` | Code | Emitted by | Meaning |
|---|---|---|---|
| `child_started` / `child_restarted` | OE-SUP-START | oe-supervisor | A child service launched / relaunched after back-off (`name`, `pid`) |
| `child_exited` | **OE-SUP-EXIT** | oe-supervisor | A child exited (`returncode`, `restart_in_s` back-off, `consecutive_failures`) |
| `child_hung` | **OE-SUP-HUNG** | oe-supervisor | No HK heartbeat (via the FC) for `heartbeat_timeout_s`: killed and restarted |
| `child_gave_up` | **OE-SUP-GIVEUP** | oe-supervisor | `max_restarts` inside `window_s`: left down; a critical child forces SAFE |
| `mode_changed` | **OE-SUP-MODE** | oe-supervisor | Mode SAFE / IMAGING / DOWNLINK / PROCESSING / IDLE changed (`reason`); MODE sent to the FC |
| `fault_kill` / `fault_fill` / `fault_fill_done` | **OE-SUP-FAULT** | oe-supervisor | Fault injection from the control port (sim / ground test only): kill a child, run oe-sim-fill |
| `child_kill` | — | oe-supervisor | Shutdown: a child ignored SIGTERM for 5 s and was killed |
| `anc_recorded` / `anc_empty` / `anc_failed` | OE-SUP-ANC | oe-supervisor | Orbit / attitude ancillary for an acquisition put into the store (`samples`, decimation) / no samples in the window / store refused for `give_up_s` |
| `fc_mode` | OE-FC-MODE | oe-sim-fc | Mode received from the supervisor; SAFE refuses acquisitions (`SIM_ACQUIRE_REFUSED`) |
| `hk_summary` | — | oe-sim-fc | Every 10 s: HK frames forwarded / sent down the link |
| `run_catch_up` | OE-PIPE-CATCHUP | oe-pipeline | A trigger committed while unsubscribed (store or pipeline restart) queued on reconnect |
| `console_fault` | OE-CON-FAULT | oe-console | An operator pressed a fault button (`name`, result) |
| `sim_fill_done` | — | oe-sim-fill | One JSON result line: phases, bytes written, final usage and pressure |

## Jetson deployment and evidence (M8)

| `event` | Code | Emitted by | Meaning |
|---|---|---|---|
| `acq_queued` | — | oe-sim-fpga | An ACQ_CMD for a busy stream whose window starts after the running one ends: replayed next, in order |
| `acq_rejected` (`reason: stream busy`) | — | oe-sim-fpga | An ACQ_CMD overlapping the stream's running or queued window (`busy_until_ns`) |
| `powercut_checked` | **OE-PWR-CHECK** | oe-powercut (post-boot) | An armed power pull was checked: `ok`, `why` (oe-stored recovery, boot_count +1, fsck I1–I7); result in `powercut.dir/pull-NN.json` |

## Demo presentation (M9)

| `event` | Code | Emitted by | Meaning |
|---|---|---|---|
| console event `kind: story` | — | oe-console | `oe-demo` moved the story strip to a new step (`step N: title`, source `demo`); shown in the console's event list, not a log line |

Link counters (`down_drop_loss`, `down_drop_rate`, `down_drop_closed`, `up_drop_*`) are in
oe-sim-link HK, not logged per datagram.

State transitions, pins, priority changes and deletions are not logged per product; they are
journaled (`STATE` / `PIN` / `PRIORITY` records) and published on the `state_changed` topic.
