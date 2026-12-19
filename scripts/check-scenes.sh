#!/usr/bin/env bash
# M1 gate: `make scenes` must be byte-identical across two runs (BRIEF §11 M1).
# Generates every scene twice into separate temp dirs and compares SHA-256 hashes.
set -euo pipefail

PY="${PY:-python3}"
A="$(mktemp -d)"
B="$(mktemp -d)"
trap 'rm -rf "$A" "$B"' EXIT

echo "[check-scenes] run 1 -> $A"
"$PY" -m orbitedge.tools.scenegen --out "$A" > "$A/hashes.jsonl"
echo "[check-scenes] run 2 -> $B"
"$PY" -m orbitedge.tools.scenegen --out "$B" > "$B/hashes.jsonl"

if diff <(sort "$A/hashes.jsonl") <(sort "$B/hashes.jsonl") >/dev/null; then
  echo "[check-scenes] PASS: all scenes byte-identical across two runs"
  sort "$A/hashes.jsonl"
else
  echo "[check-scenes] FAIL: scene hashes differ between runs" >&2
  diff <(sort "$A/hashes.jsonl") <(sort "$B/hashes.jsonl") >&2 || true
  exit 1
fi
