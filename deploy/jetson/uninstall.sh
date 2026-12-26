#!/usr/bin/env bash
# Reverse install.sh. Keeps keys, state and the store image unless --purge.
#   sudo deploy/jetson/uninstall.sh [--purge]
set -euo pipefail
PURGE=0; [ "${1:-}" = "--purge" ] && PURGE=1
[ "$(id -u)" -eq 0 ] || { echo "uninstall.sh: run as root" >&2; exit 1; }
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
systemctl disable --now orbitedge.target oe-supervisor.service oe-powercut-check.service \
  srv-orbitedge-store.mount 2>/dev/null || true
for u in "$HERE"/systemd/*.service "$HERE"/systemd/*.target "$HERE"/systemd/*.mount; do
  rm -f "/etc/systemd/system/$(basename "$u")"
done
systemctl daemon-reload || true
rm -rf /opt/orbitedge
if [ "$PURGE" -eq 1 ]; then
  rm -rf /etc/orbitedge /var/lib/orbitedge /srv/orbitedge
  while read -r kind rest; do
    case "$kind" in
      user:)   set -- $rest; userdel "$1" 2>/dev/null || true ;;
    esac
  done < <(grep -E '^user:' "$HERE/accounts.conf")
  while read -r kind rest; do
    for g in $rest; do groupdel "$g" 2>/dev/null || true; done
  done < <(grep -E '^groups:' "$HERE/accounts.conf")
  echo "[uninstall] purged keys, state, store image, accounts"
else
  echo "[uninstall] removed code and units; kept /etc/orbitedge, /var/lib/orbitedge, accounts"
fi
