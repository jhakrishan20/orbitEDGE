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

Planned (reserved for later milestones): `OE-RING-DROP`, `OE-ADPT-GAP`, `OE-ADPT-CRC`,
`OE-STORE-COMMIT`, `OE-STORE-EVICT`, `OE-STORE-QUARANTINE`, `OE-DL-NAK`, `OE-DL-ACK`.
