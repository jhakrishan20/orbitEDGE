# Jetson deployment (BRIEF §3.2, §11 M8)

Runtime on the Jetson is **native under systemd**, not containerised. One unit,
`oe-supervisor.service`, runs the supervisor as root; the supervisor starts every service as
its own system account (`accounts.conf`, `config/services/supervisor.yaml` jetson profile)
with umask 007, so the M7 restart/back-off/mode logic stays in one place and no service holds
root.

| File | What it does |
|---|---|
| `install.sh` | build (Release) → `/opt/orbitedge/{bin,config,plugins,scenes,venv}`, accounts, keys, signed policy, state dirs, store, units. Idempotent; keeps keys, state and the store image. `--skip-build --no-systemd --no-store --start` |
| `accounts.conf` | system groups and users per role (read by install.sh, checked against supervisor.yaml by `tests/unit/test_m8_accounts.py`) |
| `setup-store.sh` | 8 GiB loopback ext4 `/var/lib/orbitedge/store.img` → `/srv/orbitedge/store` (`--size`, `--recreate`) |
| `systemd/oe-store-fsck.service` | `e2fsck -p` on the image before every mount (exit ≥ 4 blocks the mount) |
| `systemd/srv-orbitedge-store.mount` | loop, `noatime`, `errors=remount-ro` |
| `systemd/oe-powercut-check.service` | post-boot power-cut check (no-op unless a pull is armed) |
| `systemd/oe-supervisor.service` | the supervisor; `RuntimeDirectory=orbitedge` (2770 root:orbitedge) |
| `systemd/orbitedge.target` | all of the above; enabled at install |
| `export-ground-keys.sh` | onboard public key + TC HMAC key for the laptop (two-box) |
| `uninstall.sh` | remove code and units (`--purge`: also keys, state, store, accounts) |

## Accounts and permissions

| Account | Runs | Groups (beyond `orbitedge`) | Why |
|---|---|---|---|
| `oe-fc` | oe-sim-fc | — | |
| `oe-fpga` | oe-sim-fpga | `oe-sensor` (primary) | creates the rings in /dev/shm, 0660 |
| `oe-adapter` | both adapters | `oe-sensor`, `oe-adapter`, `oe-live` | reads rings; store `adapter` socket; owns the live-subscriber sockets |
| `oe-store` | oe-stored | every role group | creates each `stored-<role>.sock` and gives it to that role's group |
| `oe-pipeline` | oe-pipeline and its plugin steps | `oe-pipeline`, `oe-plugin`, `oe-live` | |
| `oe-downlink` | oe-downlink | `oe-downlink`, `oe-groundcmd`, `oe-cmdkey` | reads the TC HMAC key |
| `oe-ground` | sim-link, ground-gw, console (single box) | `oe-cmdkey` (gw) | |

Keys: `/etc/orbitedge/keys/onboard_ed25519` (oe-store, 0400; generated once, never leaves the
Jetson), `cmd_hmac.key` (root:oe-cmdkey 0440), `policy_ed25519.pub` (the policy signer stays
on the ground: this checkout's `keys/dev/policy_ed25519`).

## Runbook (on the AGX Orin)

```
sudo apt install build-essential cmake ninja-build python3-venv python3-dev  # if missing
make bootstrap && make scenes                 # scenes are copied to /opt/orbitedge/scenes
scripts/detect-target.sh --write              # fills docs/deployment.md §10
make jetson-install INSTALL_ARGS=--start      # = sudo deploy/jetson/install.sh --start
systemctl status orbitedge.target; journalctl -u oe-supervisor -f
```

- **Demo, one box:** `make jetson-demo` (stops the target, runs the §2 scenario with the
  jetson profile and accounts, starts the target again).
- **Demo, two boxes** (Jetson + laptop):
  1. `python -m orbitedge.tools.twobox --jetson <J> --laptop <L> --out twobox`
     (laptop in a container: add `--keys /twobox/keys`).
  2. Jetson: `sudo cp twobox/onboard.yaml /etc/orbitedge/overlay.yaml && make jetson-install`
     (re-run so the env file names the overlay).
  3. Jetson → laptop: `sudo deploy/jetson/export-ground-keys.sh > ground-keys.tar`; on the
     laptop `mkdir -p twobox/keys && tar -C twobox/keys -xf ground-keys.tar`.
  4. Laptop: `OE_OVERLAY=twobox/ground.yaml scripts/ground-up.sh`, or on Windows
     `docker compose -f docker/compose.dev.yml --profile twobox up ground`.
  5. Jetson: `make jetson-demo DEMO_ARGS="--ground-url http://<L>:8080"`; console at
     `http://<L>:8080/`. Keep both clocks on NTP (the alert-after-AOS figure compares them).
- **Benchmarks:** `sudo scripts/bench-ingest.sh --jetson` (stops the target for the run; GPU:
  install JetPack's CuPy first — the venv sees system packages) → `docs/bench/`.
- **Power pulls:** `scripts/powercut-procedure.md`.
