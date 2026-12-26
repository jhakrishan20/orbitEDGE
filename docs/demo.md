# The OrbitEdge demo scenario

`make demo` runs the BRIEF §2 scenario end to end, hands-off, on accelerated mission time (one
orbit in a few minutes). It is built across M6 (downlink loop) and M7 (supervisor, console and
the scripted run), and polished for presenting in M9 (story strip, pacing, presenter's page:
[demo-script.md](demo-script.md)).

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

## Running it

```bash
make demo                      # in the dev container; about 2 minutes of wall time
make demo DEMO_ARGS=--keep     # leave the stack running afterwards (Ctrl-C ends it)
make demo DEMO_ARGS=--present  # hold each finished step presenter.dwell_s (20 s): ~5 minutes
make demo DEMO_ARGS=--manual   # wait for the console's Next button before each step
# from the host (publishes the console port):
docker compose -f docker/compose.dev.yml run --rm --service-ports onboard make demo
```

Open **http://localhost:8080/** while it runs. The
runner prints each step and a PASS/FAIL line per check, and writes
`/tmp/orbitedge/demo/demo-summary.json`; every service's log is in
`/tmp/orbitedge/demo/logs/stack.log`. The scenario itself (scenes, passes, fault timeline,
timeouts) is `config/scenario/demo.yaml`.

On the console, each figure is labelled with where it came from: **LINK** (HK frames and
products that came down the simulated space link during a pass, which is what a real ground
segment sees) or **DEBUG** (a dev-only feed from the FC so the console stays alive between
passes). The fault buttons in the footer are the same ones the runner uses.

Between the scripted steps, the runner also checks two things the story depends on: the
store comes back from `kill -9` with **zero blocks dropped at the FPGA** and every L0
segment of the interrupted acquisition still processed. It also checks that Red really
happened: the FC was told to stop L0 acquisitions and the lowest-priority raw data was
evicted, even though the store drops back to Amber afterwards.

## Presenting (M9)

The runner narrates each step onto the console: `POST /api/story` with the step, its title,
what to say and which panel to look at (`story:` in the scenario). The console shows this in a
strip under the header and highlights that panel. `--present` and `--manual` pace the run
*between* steps, after a step's checks are done, so pacing never changes what is measured.
`--manual` waits for the **Next** button (`POST /api/story/next`), with no timeout.

The console also shows what the FC commanded before any data reaches the ground. Each
acquisition appears as a dashed footprint (*commanded, data still onboard*) from the FC's
`SIM_STATUS` (debug feed). It turns solid once its products are verified on the ground. The
SAR footprint is drawn on the look side, starting at the near-range ground distance, so the
ground-geolocated ships fall inside it.

`demo-summary.json` also records `/proc/uptime` at the start and end of the run
(`uptime_at_start_s`, `uptime_at_end_s`). On the Jetson, `uptime_at_end_s` is the
cold-start-to-finished-demo time that the M9 gate measures.

