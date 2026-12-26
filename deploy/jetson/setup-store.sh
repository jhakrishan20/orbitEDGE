#!/usr/bin/env bash
# Loopback ext4 store for oe-stored (BRIEF §3.2): /var/lib/orbitedge/store.img mounted at
# /srv/orbitedge/store by srv-orbitedge-store.mount, e2fsck'd before every mount by
# oe-store-fsck.service (a power pull is the normal case here, not the exception).
#   sudo deploy/jetson/setup-store.sh [--size 8G] [--recreate]
# Idempotent: an existing image is kept unless --recreate (which destroys the store).
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
IMG=/var/lib/orbitedge/store.img
MNT=/srv/orbitedge/store
SIZE=8G; RECREATE=0
while [ $# -gt 0 ]; do
  case "$1" in
    --size) SIZE="$2"; shift ;;
    --recreate) RECREATE=1 ;;
    *) echo "setup-store.sh: unknown option $1" >&2; exit 2 ;;
  esac; shift
done
[ "$(id -u)" -eq 0 ] || { echo "setup-store.sh: run as root" >&2; exit 1; }

if [ "$RECREATE" -eq 1 ] && [ -f "$IMG" ]; then
  systemctl stop orbitedge.target srv-orbitedge-store.mount 2>/dev/null || true
  rm -f "$IMG"
fi
install -d -m 755 /srv/orbitedge "$MNT"
if [ ! -f "$IMG" ]; then
  echo "[store] creating $SIZE ext4 image $IMG"
  fallocate -l "$SIZE" "$IMG"
  # data=ordered (default) + journal; no lazy init so first-use writes are not slowed.
  mkfs.ext4 -q -F -L oe-store -E lazy_itable_init=0,lazy_journal_init=0 "$IMG"
fi
install -m 644 "$HERE/systemd/srv-orbitedge-store.mount" "$HERE/systemd/oe-store-fsck.service" \
  /etc/systemd/system/
systemctl daemon-reload
systemctl enable srv-orbitedge-store.mount >/dev/null
systemctl start srv-orbitedge-store.mount
chown oe-store:orbitedge "$MNT"; chmod 750 "$MNT"
echo "[store] $(df -h "$MNT" | tail -1)"
