#!/usr/bin/env bash
# M8 benchmarks -> docs/bench/<host>-<date>.{md,json} (orbitedge.tools.bench).
#
#   scripts/bench-ingest.sh [bench args]             dev: this checkout, dev profile
#   sudo scripts/bench-ingest.sh --jetson [args]     the native install, jetson profile
#
# --jetson stops orbitedge.target for the run (ports, rings, CPU) and starts it again.
# Bench args: all|sweep|write|quicklook (default all), --rates 1,1.5,2,3,4,6,8,
# --sustain-s 30, --write-mb 4096, --repeats 3.
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
JETSON=0; ARGS=()
for a in "$@"; do
  if [ "$a" = "--jetson" ]; then JETSON=1; else ARGS+=("$a"); fi
done
[ ${#ARGS[@]} -eq 0 ] || [[ "${ARGS[0]}" == -* ]] && ARGS=(all "${ARGS[@]}")
OUT="$REPO/docs/bench"

if [ "$JETSON" -eq 0 ]; then
  cd "$REPO"; exec "${PYTHON:-python3}" -m orbitedge.tools.bench "${ARGS[@]}" --out "$OUT"
fi
[ "$(id -u)" -eq 0 ] || { echo "bench-ingest.sh --jetson: run as root (sudo)" >&2; exit 1; }
WAS_ACTIVE=0
if systemctl is-active --quiet oe-supervisor.service 2>/dev/null; then
  WAS_ACTIVE=1; systemctl stop oe-supervisor.service
fi
restore() { [ "$WAS_ACTIVE" -eq 1 ] && systemctl start orbitedge.target || true; }
trap restore EXIT
set -a; . /etc/orbitedge/orbitedge.env; set +a
cd /opt/orbitedge
/opt/orbitedge/venv/bin/python -m orbitedge.tools.bench "${ARGS[@]}" --out "$OUT"
chown -R --reference="$REPO" "$OUT" 2>/dev/null || true
