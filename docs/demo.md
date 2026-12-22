# The OrbitEdge demo scenario

`make demo` runs the BRIEF §2 scenario end to end, hands-off, on accelerated mission time (one
orbit in a few minutes). It is built across M6 (downlink loop) and M7 (supervisor, console and
the scripted run).

## The story

1. **Cloudy MSI scene.** It is acquired, screened by `cloud_screen` and **rejected**. Its raw data
   is tagged `rejected_scene` and becomes eligible for early eviction.
2. **Clear MSI scene.** It is accepted: `msi_l1` produces the calibrated L1 product and an RGB
   preview.
3. **SAR maritime scene.** `sar_quicklook` focuses the image onboard and `ship_detect` finds the
   ships. The result is a **ship alert**, which gets the highest priority.
4. **The ground pass opens.** The alert goes down first and reaches the ground within seconds,
   with its hash verified.
5. **The link drops mid-pass.** At the next pass, the transfer resumes from the chunk bitmap
   without resending everything.
6. **ACKs come back** over the uplink. Products move `ACKED → EVICTABLE → DELETED` and their
   storage is freed.
7. **Faults are injected** from the console: the store is killed mid-acquisition, storage is
   filled through Amber, Red and Black, and (on the Jetson) the power is pulled.

## What to look for

| Step | Evidence |
|---|---|
| 1 | `OE-STORE-TAG` with `rejected_scene`. At Amber, `OE-STORE-EVICT` with rule `rejected_scene`. |
| 3 | The alert product (R0, priority ~1050) with 12 ship chips |
| 4–5 | Ground gateway log: alert first; chunk resume with no full resend |
| 6 | `state_changed` events ending in `DELETED`; `fsck` I6 accepts every deletion |
| 7 | `store_recovered` with 0 acked loss; pressure events; FC refuses acquisitions at Red/Black |

Acceptance numbers for each plugin are in [`gates/M5.md`](gates/M5.md). Storage behaviour under
pressure is in [`gates/M4.md`](gates/M4.md).
