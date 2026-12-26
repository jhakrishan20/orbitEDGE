#!/usr/bin/env bash
# Run the §2 demo scenario (`make demo` does the dev case).
#
#   scripts/run-demo.sh                       dev: whole stack on this machine
#   sudo scripts/run-demo.sh --jetson [--ground-url http://<laptop>:8080] [--keep]
#
# --jetson: uses the native install (/opt/orbitedge, deploy/jetson/install.sh) with the
# jetson profile and per-service accounts; stops orbitedge.target first and starts it again
# afterwards. Two-box: put the onboard overlay from `oe-twobox` at /etc/orbitedge/overlay.yaml
# (picked up from /etc/orbitedge/orbitedge.env) and start the ground on the laptop
# (scripts/ground-up.sh) before this. The demo policy is signed with this checkout's ground
# key (keys/dev/policy_ed25519), the one install.sh gave the Jetson the public half of.
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
JETSON=0; ARGS=()
while [ $# -gt 0 ]; do
  case "$1" in
    --jetson) JETSON=1 ;;
    *) ARGS+=("$1") ;;
  esac; shift
done

if [ "$JETSON" -eq 0 ]; then
  cd "$REPO"; exec "${PYTHON:-python3}" -m orbitedge.tools.demo "${ARGS[@]}"
fi

[ "$(id -u)" -eq 0 ] || { echo "run-demo.sh --jetson: run as root (sudo)" >&2; exit 1; }
[ -f /etc/orbitedge/orbitedge.env ] || { echo "not installed (deploy/jetson/install.sh)" >&2; exit 1; }
WAS_ACTIVE=0
if systemctl is-active --quiet oe-supervisor.service 2>/dev/null; then
  WAS_ACTIVE=1; echo "[run-demo] stopping orbitedge.target for the demo" >&2
  systemctl stop oe-supervisor.service
fi
restore() { [ "$WAS_ACTIVE" -eq 1 ] && systemctl start orbitedge.target || true; }
trap restore EXIT
set -a; . /etc/orbitedge/orbitedge.env; set +a
export OE_POLICY_KEY="$REPO/keys/dev/policy_ed25519"
cd /opt/orbitedge
/opt/orbitedge/venv/bin/python -m orbitedge.tools.demo \
  --scenario /opt/orbitedge/config/scenario/demo.yaml "${ARGS[@]}"
