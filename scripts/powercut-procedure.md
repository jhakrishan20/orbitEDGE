# Power-cut procedure (BRIEF §11 M8)

Gate: **20 physical power pulls during ingest**, each followed by a clean fsck and
invariants I1–I5 (the tool also checks I6–I7). The human pulls the power; the tooling
(`python -m orbitedge.tools.powercut`, run from `/opt/orbitedge/venv`) arms each pull,
keeps ingest going, and checks the store after the reboot, before the services start
(`oe-powercut-check.service`).

## Before the first pull

1. `sudo deploy/jetson/install.sh --start` done; `systemctl status orbitedge.target` active;
   `journalctl -u oe-supervisor -f` shows every service heartbeating.
2. Power the Jetson from a supply you can switch at the wall/DC jack (not the button:
   a button press is a clean shutdown). Note the supply on the result sheet.
3. Short alias for the shell (as root):
   ```
   alias pc='set -a; . /etc/orbitedge/orbitedge.env; set +a; /opt/orbitedge/venv/bin/python -m orbitedge.tools.powercut'
   ```

## Each pull (repeat 20×)

1. `pc arm --note "pull N, <what is happening>"` prints the pull number and current
   `boot_count`. One pull at a time: `arm` refuses while a pull is still unchecked.
2. `pc ingest` starts acquisitions back to back (the four scenes in turn) and writes
   `ingest-heartbeat.json` every second.
3. Wait a varying time so pulls land at different phases: vary it between 3 and 60 s
   after the line `ingest running`, and in some pulls during a SAR scene (high rate) and
   during a commit (just after an acquisition ends; `journalctl -u oe-supervisor | grep
   committed`). Write the phase in the note of the next arm if you want it in the table.
4. **Pull the power.** Wait at least 5 s. Restore power.
5. On boot, `oe-powercut-check.service` runs before the supervisor: e2fsck has already run
   on the store image (`oe-store-fsck.service`), oe-stored recovers alone, the result is
   written to `/var/lib/orbitedge/powercut/pull-NN.json` (store log beside it).
   `journalctl -b -u oe-powercut-check` shows `powercut_checked` with `ok` and the reasons.
6. Confirm the services came back: `systemctl is-active oe-supervisor` and the console.

A pull **passes** when oe-stored logs `store_recovered` and reaches READY, stops cleanly,
`boot_count` is exactly one more than at `arm` (I5), and fsck reports no violation
(I1–I7). Quarantined products are allowed (a commit cut half-way is quarantined by
design) and are counted in the table.

## Afterwards

```
pc report --out docs/bench/powercut-$(hostname)-$(date +%F).md
```
Copy the table into `docs/gates/M8.md`. Any FAIL: keep `/var/lib/orbitedge/powercut/` and the
store image (`/var/lib/orbitedge/store.img`) untouched and attach `pull-NN.json` and
`pull-NN.stored.log` to the report.

## Notes

- The ext4 image uses ordered data with barriers (defaults) and `noatime`; the store adds
  its own fsync order (BRIEF §6.6). Do not mount it with `nobarrier` or `data=writeback`.
- Pulling power while `pc check` itself runs is a different test; if it happens, the pull
  stays armed and is checked on the next boot.
- Dry run on a dev box (no real power cut): `pc arm`, `kill -9` the store, `pc check`.
  `tests/faults/test_powercut_tool.py` does exactly that.
