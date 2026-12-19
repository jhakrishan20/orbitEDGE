# Jetson deployment (BRIEF §3.2, §11 M8)

Authored in **M8**, once the full stack runs in dev. Planned contents:

- `install.sh` — build + install to `/opt/orbitedge`, create users/groups per store role
  (`adapter`, `plugin`, `pipeline`, `downlink`, `ground_cmd`, `supervisor`, `console_ro`), lay out dirs.
- `setup-store.sh` — create the 8 GiB loopback ext4 image `/var/lib/orbitedge/store.img` and a systemd
  `.mount` unit at `/srv/orbitedge/store` (noatime; fsck on boot).
- `systemd/*.service`, `*.mount`, `orbitedge.target` — native runtime under systemd.
- `uninstall.sh` — reverse the install.

Runtime on the Jetson is **native under systemd**, not containerised (BRIEF §3.2). This directory is
intentionally a stub at M0 so the referenced paths exist.
