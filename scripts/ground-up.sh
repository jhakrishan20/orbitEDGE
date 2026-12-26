#!/usr/bin/env bash
# Ground side of the two-box demo (M8): oe-ground-gw + oe-console on the laptop.
#   OE_OVERLAY=twobox/ground.yaml scripts/ground-up.sh
# The overlay comes from `python -m orbitedge.tools.twobox`; the keys it names from
# deploy/jetson/export-ground-keys.sh on the Jetson. Ctrl-C stops both. On Windows use the
# container instead:  docker compose -f docker/compose.dev.yml --profile twobox up ground
# (overlay made with --keys /twobox/keys; OE_TWOBOX_DIR defaults to ./twobox)
set -euo pipefail
: "${OE_OVERLAY:?set OE_OVERLAY to the ground overlay (oe-twobox ground.yaml)}"
export OE_PROFILE="${OE_PROFILE:-dev}" PYTHONUNBUFFERED=1
PY="${PYTHON:-python3}"
# Each service's config exactly as the supervisor would build it (profile + OE_OVERLAY).
cfg() { "$PY" -c 'import json, sys
from orbitedge.supervisor.__main__ import load_overlay, service_config
print(json.dumps(service_config(sys.argv[1], sys.argv[2], load_overlay())))' "$1" "$OE_PROFILE"; }
GW_CFG="$(cfg oe-ground-gw)"; CON_CFG="$(cfg oe-console)"
pids=()
trap 'kill "${pids[@]}" 2>/dev/null; wait' INT TERM EXIT
OE_COMPONENT=oe-ground-gw OE_CONFIG_JSON="$GW_CFG"  "$PY" -m orbitedge.ground.gateway & pids+=($!)
OE_COMPONENT=oe-console   OE_CONFIG_JSON="$CON_CFG" "$PY" -m orbitedge.ground.console & pids+=($!)
echo "[ground] gateway pid ${pids[0]}, console pid ${pids[1]}: http://localhost:8080/" >&2
wait -n
echo "[ground] a ground service exited; stopping" >&2
