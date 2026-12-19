#!/usr/bin/env bash
# Idempotent dev bootstrap (BRIEF §10.3). Safe to re-run.
# Installs apt build deps when possible, then creates .venv and installs the package.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

APT_PACKAGES=(
  build-essential cmake ninja-build pkg-config
  libsqlite3-dev libsodium-dev nlohmann-json3-dev libgtest-dev
  python3 python3-venv python3-pip
)

install_apt() {
  if ! command -v apt-get >/dev/null 2>&1; then
    echo "[bootstrap] apt-get not found; skipping system packages (install them manually)."
    return
  fi
  local SUDO=""
  if [ "$(id -u)" -ne 0 ]; then
    if command -v sudo >/dev/null 2>&1; then SUDO="sudo"; else
      echo "[bootstrap] not root and no sudo; skipping apt. Needed: ${APT_PACKAGES[*]}"
      return
    fi
  fi
  echo "[bootstrap] installing apt packages..."
  $SUDO apt-get update -y
  DEBIAN_FRONTEND=noninteractive $SUDO apt-get install -y --no-install-recommends "${APT_PACKAGES[@]}"
}

setup_venv() {
  if [ ! -d .venv ]; then
    echo "[bootstrap] creating .venv"
    python3 -m venv .venv
  fi
  # shellcheck disable=SC1091
  ./.venv/bin/python -m pip install --upgrade pip wheel
  echo "[bootstrap] installing orbitedge (editable) with all extras"
  ./.venv/bin/python -m pip install -e ".[all]"
}

install_apt
setup_venv
echo "[bootstrap] done. Activate with: source .venv/bin/activate"
