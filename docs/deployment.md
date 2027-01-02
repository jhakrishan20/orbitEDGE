# Deployment, updates and maintenance

How OrbitEdge gets onto the payload computer, how it is changed once it is there, and how its
health is watched and maintained from the ground. Each section says what is **built today**
(MVP, on the Jetson) and what is **planned** for flight.

The step-by-step install runbook is in [deploy/jetson/README.md](../deploy/jetson/README.md).
The OS choice (JetPack now, a custom Yocto distro for flight) is in
[architecture.md](architecture.md) §4.

**Contents**
1. [At a glance](#1-at-a-glance)
2. [The deployment platform](#2-the-deployment-platform)
3. [What gets installed, and where](#3-what-gets-installed-and-where)
4. [Shipping software to the target](#4-shipping-software-to-the-target)
5. [Updating in orbit](#5-updating-in-orbit)
6. [Health monitoring from the edge](#6-health-monitoring-from-the-edge)
7. [Self-healing onboard](#7-self-healing-onboard)
8. [Maintenance from the ground](#8-maintenance-from-the-ground)
9. [Known gaps](#9-known-gaps)
10. [Detected platform (probe)](#10-detected-platform-probe)

---

## 1. At a glance

- **Platform:** NVIDIA Jetson AGX Orin 64 GB developer kit running JetPack 6.2 or 7.2 (Linux). Flight target:
  the same software on a custom Yocto image.
- **Shipping today:** `make jetson-install` builds on the board and installs native services
  under systemd. It is idempotent and keeps keys, state and stored data.
- **Shipping for flight (planned):** a signed, versioned image written to an inactive A/B slot
  and switched only after it boots healthy.
- **Updating in orbit today:** the mission policy (quotas, eviction rules, priorities, ack
  limits) changes live through a signed telecommand. Product pins and deletes are telecommands
  too. Code and plugin updates are planned.
- **Health monitoring:** every process reports housekeeping once a second. During each pass the
  flight computer sends a health frame down the link, so the ground sees the payload's state in
  real time.
- **Self-healing:** crashed or hung services are restarted with back-off; a critical service
  that keeps failing puts the payload in SAFE mode; the store checks and repairs itself at
  every boot.
- **Traceability:** every product's signed manifest records the component version, the image
  hash and the config hash that produced it.

---

## 2. The deployment platform

| | MVP target (built) | Flight target (planned) |
|---|---|---|
| **Board** | Jetson AGX Orin 64 GB dev kit: 12-core Arm Cortex-A78AE CPU, 2048-core Ampere GPU, 64 GB LPDDR5, 64 GB eMMC (no NVMe fitted) | The payload computer (Orin-class module) |
| **OS** | JetPack 6.2 (Ubuntu 22.04) or 7.2 (Ubuntu 24.04), aarch64 | Custom Yocto Linux (`meta-tegra`), read-only root, A/B slots |
| **Runtime** | Native processes under systemd (no containers) | Same units, baked into the image |
| **Store** | 8 GB ext4 loopback image on the eMMC | A dedicated partition ([storage.md](storage.md) §3) |
| **GPU** | Optional (CuPy, if installed); CPU path always works | CUDA from the BSP |
| **Simulated around it** | Flight computer, sensors/FPGA, radio, ground station | Real hardware behind the same interfaces |

**Why native, not containers:** the data plane needs shared memory, Unix sockets with fd passing
and direct disk I/O; running natively under systemd avoids an extra layer between those and the
hardware, and matches how a flight image would run. The dev container is used only on laptops.

The probed facts of the actual board (JetPack line, CUDA, memory, power mode) are in
[§10](#10-detected-platform-probe), filled by `scripts/detect-target.sh --write`.

---

## 3. What gets installed, and where

| Path | Contents | Kept on reinstall? |
|---|---|---|
| `/opt/orbitedge/{bin,config,plugins,scenes,venv}` | Binaries, config, plugins, test scenes, Python env | Replaced |
| `/etc/orbitedge/keys/` | `onboard_ed25519` (manifest signing; generated once, never leaves the board), `cmd_hmac.key` (telecommand auth), `policy_ed25519.pub` | **Kept** |
| `/etc/orbitedge/overlay.yaml` | Site values (e.g. two-box IP addresses) | **Kept** |
| `/var/lib/orbitedge/` | `store.img`, downlink resume state | **Kept** |
| `/srv/orbitedge/store` | The mounted product store | **Kept** |
| `/run/orbitedge/` | Sockets (recreated at every start) | — |

**Accounts.** Each service runs as its own system account, never as root, with group-based
access to exactly the sockets and keys it needs (`deploy/jetson/accounts.conf`). Only the
supervisor runs as root, to start the others.

**Boot order** (`orbitedge.target`):

```
oe-store-fsck  →  srv-orbitedge-store.mount  →  oe-supervisor  →  every service (as its own account)
(e2fsck the image)  (loop, errors=remount-ro)     (restarts, modes)
```

`oe-powercut-check.service` runs after boot during power-pull testing only.

---

## 4. Shipping software to the target

### Today: build and install on the board

```bash
make bootstrap && make scenes
scripts/detect-target.sh --write          # records the platform in this doc (§10)
make jetson-install INSTALL_ARGS=--start  # = sudo deploy/jetson/install.sh --start
systemctl status orbitedge.target
```

| Property | How |
|---|---|
| **Idempotent** | Re-running the installer updates code and units and leaves keys, state, overlay and the store alone |
| **Same code everywhere** | One C++/Python tree builds for x86-64 (dev) and aarch64 (Jetson); config profiles (`dev`, `jetson`) and an optional overlay select site values |
| **Signed policy shipped with it** | The installer installs the signed mission policy; the store refuses an unsigned one |
| **Clean removal** | `deploy/jetson/uninstall.sh` (`--purge` also removes keys, state, store, accounts) |

### Planned for flight: signed images, A/B slots

| Step | What happens |
|---|---|
| 1. **Build** | The Yocto build produces a versioned image: kernel, drivers, CUDA runtime, OrbitEdge, units, config |
| 2. **Sign** | The image is signed on the ground; the board only accepts images signed by the mission key |
| 3. **Uplink** | Sent in chunks over the existing downlink/uplink machinery, resumable across passes (same bitmap and hash checks as products, in the other direction) |
| 4. **Stage** | Written to the inactive slot while the active slot keeps running; verified against its hash |
| 5. **Switch** | On command, at a quiet time (no acquisition, no pass): reboot into the new slot |
| 6. **Confirm or roll back** | The new slot must boot and report healthy (all services running, store mounted) within a deadline; otherwise the bootloader falls back to the old slot automatically |

The store lives on its own partition, outside both slots, so data survives every update and
every rollback. Off-the-shelf A/B updaters for Yocto (e.g. RAUC, SWUpdate, Mender) provide steps
4–6; the choice is open.

---

## 5. Updating in orbit

What can be changed after launch, and how:

| What | How | Takes effect | Status |
|---|---|---|---|
| **Mission policy**: quotas, pressure thresholds, eviction rules, priority weights, ack timeout and retries | Signed `POLICY` telecommand (Ed25519 + HMAC) | Immediately; journaled; the downlink reloads its ack values | **Built** |
| **Keep or drop specific data** | `PIN` / `UNPIN` / `DELETE` telecommands | Immediately; journaled | **Built** |
| **Downlink order** | Indirectly, through the policy's priority weights | Next plan (every 0.5 s in a pass) | **Built** |
| **Plugin thresholds and settings** (e.g. cloud threshold, CFAR false-alarm rate) | Edit `plugin.yaml` and reinstall; `oe-pipeline` loads plugins at start | After the pipeline restarts | Built on the ground; **planned** in orbit |
| **Plugin code or a new plugin** (e.g. a new detector or ML model) | As above | After the pipeline restarts | Built on the ground; **planned** in orbit |
| **Services, OS, kernel** | Full image update (§4) | After reboot into the new slot | **Planned** |

**Planned in-orbit plugin update.** A plugin bundle (code, `plugin.yaml`, optional model
weights) is uplinked as a signed product, verified, and installed side by side with the current
version. The pipeline switches between runs, never during one. Because each product's manifest
records the plugin version and `config_hash`, the ground can always tell which version produced
which product.

**Rules every update follows**

| Rule | Why |
|---|---|
| Signed, and checked onboard before use | Nothing unauthenticated changes behaviour; the policy path already works this way |
| Staged, then switched atomically | A half-received update can never be half-applied |
| Applied at a quiet time | Not during an acquisition or a pass (the supervisor's mode says when) |
| Reversible | The previous version stays until the new one is confirmed healthy |
| Recorded | Journaled onboard (`POLICY` record) and visible in every product's manifest |

---

## 6. Health monitoring from the edge

### What is measured

Every process sends a housekeeping (HK) record once a second to the flight computer: its
component name, mode, a heartbeat counter, times, and component-specific fields.

| Area | Key fields | Tells you |
|---|---|---|
| **System** (supervisor) | `ram_used_mb`, `ram_total_mb`, `cpu_pct`, `load1`, `temps` per thermal zone | Is the board overloaded or overheating? |
| **Services** (supervisor) | Per child: `state` (running / backoff / failed), `restarts`, hung kills; payload `mode` | Is anything crashing, hung or given up? Is the payload in SAFE? |
| **Store** | `fill`, `pressure`, `by_class`, `evictions_by_reason`, `quarantined`, `recovery_ms`, `boot_count`, `fs_free`, `journal_lag` | Is storage filling? Was data lost or quarantined? How long did recovery take? |
| **Sensor rings** | `fill`, `blocks_dropped`, `gaps`, `crc_errors` | Is the fast path keeping up with the sensors? |
| **Pipeline** | `running`, `failed`, `last_latency_ms`, `active_acqs` | Is onboard processing keeping up? Are plugins failing? |
| **Downlink** | `in_pass`, `link_up`, `bytes_sent`, `budget`, `queue_depth`, `ack_overdue`, `naks` | Is each pass used well? Are products stuck without an ACK? |
| **Link and FC** | drops by reason, relayed packets, HK frames sent and trimmed | Is the radio path healthy? |

Full field lists: [interface_contract.md](interface_contract.md) §14.

### How it reaches the ground

```
every process ──HK 1 Hz──► FC HK sink ──► supervisor (heartbeats, mode)
                               │
                               └──during a pass──► HK_FRAME (1/s, ≤16 KiB) ──space link──► gateway ──► console
```

| Path | When | What the ground sees |
|---|---|---|
| **`HK_FRAME` over the space link** | During every pass | The latest HK of every component, trimmed to fit; labelled **LINK** on the console. This is what a real ground segment gets |
| **Debug side channel** | Dev and demo only | The same HK between passes, labelled **DEBUG** |
| **Failure products** | Whenever a pipeline step fails | A `log.pipeline.step_failed` product (R0: sent first, never evicted) with the reason, exit code and stderr tail |
| **Logs** | Always, onboard | Structured JSON lines in journald, with stable event codes ([event-codes.md](event-codes.md)) |

Bandwidth for health is reserved: the downlink keeps `hk_reserve_bytes_per_s` (8 KiB/s) free for
`HK_FRAME`s, so health data never competes with products ([downlink.md](downlink.md) §5).

Between passes the console shows link figures as stale: in flight, health is only as fresh as
the last contact. Problems that cannot wait for a pass are handled onboard (§7).

---

## 7. Self-healing onboard

Most faults are handled on the board without waiting for the ground (the full list, area by
area, is in [fault_handelling.md](fault_handelling.md)):

| Fault | Automatic response | Values (`supervisor.yaml`) |
|---|---|---|
| **A service crashes** | Restarted with exponential back-off | 0.5 s, ×2 per failure, capped at 30 s |
| **A service hangs** (alive but silent) | No heartbeat for 5 s → killed, then restarted | `heartbeat_timeout_s: 5` |
| **A service keeps failing** | More than 5 restarts in 120 s → given up (`failed`) | `max_restarts: 5`, `window_s: 120` |
| **A critical service gives up** (FC link, adapters, store) | Payload enters **SAFE**: the flight computer stops commanding acquisitions | `critical: true` |
| **The supervisor itself dies** | systemd restarts it | `Restart=on-failure` |
| **Power cut / reboot** | `e2fsck` before mount; the store replays its journal, truncates torn L0 segments to the last good frame, repairs the index | [storage.md](storage.md) §7 |
| **Store filling up** | Policy eviction at Amber; raw acquisitions stopped at Red; only R0 accepted at Black | Signed policy |
| **Corrupt product** | Quarantined, never deleted | — |
| **Downlink restarts mid-pass** | Resumes from the saved chunk bitmaps | [downlink.md](downlink.md) §9 |

SAFE latches: it stays on until an operator clears it, which also resets the failed services.

---

## 8. Maintenance from the ground

A playbook: what the operator sees, what it means, what to do.

| Symptom (in HK or the console) | Likely cause | Action |
|---|---|---|
| `restarts` climbing on one service | A recurring crash | Check the event codes in the next pass's data; fix in a plugin or service update |
| Mode **SAFE** | A critical service gave up | Read `safe_reason` and the children's states; clear SAFE once understood |
| `temps` high, `cpu_pct` pinned | Processing load or thermal limits | Lower the load through policy (fewer raw recordings) or change the power mode in an update |
| Store `pressure` amber or red | Backlog grows faster than passes drain it | Add passes, change priorities or quotas by `POLICY`, `DELETE` what is not needed |
| `ack_overdue` > 0 | Products sent but never acknowledged | Check the ground gateway; re-ACK, or `PIN` and investigate |
| `quarantined` > 0 | A product failed verification | Investigate onboard; quarantined data is kept for analysis |
| Ring `blocks_dropped` or `gaps` | The fast path fell behind the sensors | Check CPU and storage load; review the recording policy |
| Pipeline `failed` and LOG products | A plugin step failed | Read the LOG product (reason, stderr); fix the plugin |
| `boot_count` jumped | Unplanned reboot | Check `recovery_ms` and truncated segments in the store HK |

**Offline checks** when the board is accessible: `make fsck` (store invariants I1–I7),
`journalctl -u oe-supervisor`, and `oe-bench` for performance baselines (`docs/bench/`).

---

## 9. Known gaps

| Gap | Status |
|---|---|
| In-orbit code, plugin and OS updates (§4, §5) | Planned |
| Telecommand anti-replay counter | Not built (every TC is idempotent meanwhile) |
| Operator SAFE clear as a flight telecommand | Exists only on the supervisor's test control port |
| GPU load and store write rate in HK | Not reported (tegrastats is sampled by `oe-bench` only) |
| Health history on the ground | The console shows live values; HK frames are not archived or trended yet |
| Onboard logs on the ground | Only failure LOG products go down; journald stays onboard |
| `SO_PEERCRED` checks on store sockets | Stretch item; group permissions are used |

---

## 10. Detected platform (probe)

Filled on the Jetson by `scripts/detect-target.sh --write`, which replaces everything between the
markers below with the probed values. Until then it is a template.

<!-- detect-target:begin -->
> **Not probed yet.** Run `scripts/detect-target.sh --write` on the Jetson.

- **L4T release** (`/etc/nv_tegra_release`): _TBD_ — R36.x = JetPack 6, R39.x = JetPack 7
- **JetPack meta-package** (`dpkg-query --show nvidia-jetpack`): _TBD_
- **Ubuntu** (`lsb_release -a`): _TBD_ — 22.04 (JP 6.2.x) / 24.04 (JP 7.2.x)
- **CUDA** (`nvcc --version` / `/usr/local/cuda`): _TBD_
- **Kernel** (`uname -r`): _TBD_
- **CPUs** (`nproc`): _TBD_
- **Memory** (`free -h`): _TBD_
- **Root FS** (`df -h /`): _TBD_
- **Power mode** (`nvpmodel -q`): _TBD_
- **Python / GCC / CMake**: _TBD_ (Python ≥ 3.10, GCC 11+ required)
- **CuPy** (`OE_GPU` path): _TBD_ — no milestone blocks on the GPU
- **Store mount**: _TBD_ — expected `/var/lib/orbitedge/store.img` on `/srv/orbitedge/store`
<!-- detect-target:end -->
