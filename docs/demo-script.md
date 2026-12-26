# Demo script (presenter's page)

One page for presenting the OrbitEdge demo. Each step shows its title, what to say and where to
point in a strip at the top of the console. This page adds what the strip leaves out: what is
worth pointing at and what to say if something looks odd. How to start it: [README → Running
the demo](../README.md#running-the-demo). What each step proves: [demo.md](demo.md).

**Before the audience arrives:** stack stopped, console tab open at `http://<jetson>:8080/`, and
`make jetson-demo DEMO_ARGS=--present` (or `--manual`) typed in the terminal and not yet run. Say: *"Everything
outside the payload computer is simulated: the satellite, the sensors, the radio, the ground
station. Everything on the Jetson is the real flight software."*

| # | Strip title | Point at | Talking point | If asked / if it looks odd |
|---|---|---|---|---|
| 1 | The satellite is in orbit; the payload computer is up | **Services**: all *running*; RAM, CPU, temps | One supervisor starts every service and restarts it if it dies. Each heartbeats at 1 Hz. | The map has no tiles on purpose: it is drawn from the orbit model, the same one the flight computer uses. |
| 2 | Image a coast: it is cloudy | **Map**: a dashed cyan footprint appears | The dashed outline is a *command*. The pixels are on the satellite, not on the ground. | Nothing comes down yet: no ground contact. The cloud verdict is made onboard, in seconds. |
| 3 | Image the coast again: clear | **Pipeline & downlink**: runs done, 0 failed | Calibrated to reflectance onboard, with a preview, then ranked by a plugin. | Plugins only *request* tags and priorities; the platform applies them. A bad plugin cannot delete data. |
| 4 | Radar over the sea: 12 ships | **Map / zoom**: dashed orange SAR strip | The Jetson focuses the radar image and runs ship detection. 12 ships become an alert. | The SAR strip sits beside the ground track because radar looks sideways. |
| 5 | Ground contact: the alert goes first | **Alerts**: the red card with ship chips; header *SPACE LINK: UP* | The alert is the first product down, within about a second of the link coming up. Footprints turn solid as products are verified on the ground. | The cloudy scene does not fit this pass. That is the point: the rejected scene costs no downlink. |
| 6 | The link drops mid-pass | **Pipeline & downlink**: *resent N chunks*, NAK count | The link was cut mid-transfer. At the next pass only the missing chunks are re-sent. | The *LINK/DEBUG* tags say where each figure came from: down the space link, or a dev-only feed. |
| 7 | The ground confirms; only then is space freed | **Product store**: usage bar drops; *evictions* | Each product is acknowledged with its hash; only then does it become deletable. | R0 (alerts) is never evicted. The store fills again in step 9. |
| 8 | Fault: kill the store mid-acquisition | **DMA rings**: *dropped 0*; **Services**: *restarts 1*; store *boot count 2* | `kill -9` on the storage daemon while the radar is recording. It is back in under a second, inside the rings' 8 s buffer. | The new acquisition shows as dashed (data still onboard): there is no pass after it. |
| 9 | Fault: fill the storage | **Product store**: GREEN → AMBER → RED → BLACK → GREEN | Each level runs a signed-policy action. Amber evicts, Red tells the flight computer to stop raw acquisitions, Black refuses them. | *Pipeline: 30 failed* is expected: the fill injector writes junk L0 that the plugins rightly refuse. |

**The finish:** the strip reads *Demo complete — 17 of 17 checks passed*. The terminal prints
each check with its measured value and writes `demo-summary.json`. Close with: *"none of these
checks are hard-coded. Every number on screen came from the running system."*

**If it goes wrong:**
- **The strip shows `stopped: …`.** The run failed a step. The terminal says which one, and
  the evidence is in `/tmp/orbitedge/demo/logs/stack.log`. Restart it with the same command:
  each run starts from an empty store.
- **The console page is blank.** Reload it. The page reconnects by itself; the demo does not
  depend on it.
- **You need more time on a step.** Use `--manual`: nothing advances until you press **Next**.
