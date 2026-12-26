#!/usr/bin/env bash
# Copy what the ground needs from the Jetson's provisioned keys (two-box demo, M8):
#   onboard_ed25519.pub  verifies manifest signatures (public)
#   cmd_hmac.key         authenticates telecommands (SECRET: move it like a password)
#   sudo deploy/jetson/export-ground-keys.sh > ground-keys.tar
# On the laptop: mkdir -p twobox/keys && tar -C twobox/keys -xf ground-keys.tar
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "export-ground-keys.sh: run as root" >&2; exit 1; }
[ -t 1 ] && { echo "export-ground-keys.sh: redirect the output to a file" >&2; exit 2; }
tar -C /etc/orbitedge/keys -cf - onboard_ed25519.pub cmd_hmac.key
