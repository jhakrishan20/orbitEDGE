# Architecture Decision Records

One short ADR per deviation from `docs/MVP_BRIEF.md` (BRIEF §13). Name them
`NNNN-short-title.md`.

| ADR | Milestone | Title |
|---|---|---|
| [0001](0001-msi-flat-field-from-scene.md) | M5 | msi_l1 estimates the flat-field from the scene, not from a CAL table |
| [0002](0002-ship-geolocation-needs-anc.md) | M5 | ship_detect reports lat/lon only once ancillary geometry exists |
| [0003](0003-chunk-60-kib.md) | M6 | Downlink chunks are 60 KiB, not 64 KiB |
| [0004](0004-ack-loop-details.md) | M6 | Ack loop: TC bridge placement, probes, late ACKs, link status |
