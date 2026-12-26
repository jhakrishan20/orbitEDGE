#!/usr/bin/env bash
# OrbitEdge native install on the Jetson (BRIEF §3.2, §11 M8). Run from the repo, as root:
#
#   sudo deploy/jetson/install.sh [--skip-build] [--no-systemd] [--no-store] [--start]
#
# Idempotent: re-running upgrades binaries, Python package, config and units, and keeps
# keys, the store image and state. Layout:
#   /opt/orbitedge/{bin,config,plugins,scenes,venv}   code and config (root, read-only)
#   /etc/orbitedge/keys, /etc/orbitedge/policy         provisioned keys, signed policy
#   /var/lib/orbitedge/{downlink,ground,powercut}      state (per-service owners)
#   /var/lib/orbitedge/store.img -> /srv/orbitedge/store   8 GiB loopback ext4 (setup-store.sh)
#   /run/orbitedge                                     sockets (systemd RuntimeDirectory)
# Services run under oe-supervisor.service (root, drops each child to its account; see
# accounts.conf) as part of orbitedge.target.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
HERE="$REPO/deploy/jetson"
PREFIX=/opt/orbitedge
ETC=/etc/orbitedge
VAR=/var/lib/orbitedge
BUILD="${OE_BUILD_DIR:-$REPO/build-jetson}"   # OE_BUILD_DIR: reuse an existing build

SKIP_BUILD=0; NO_SYSTEMD=0; NO_STORE=0; START=0
for a in "$@"; do
  case "$a" in
    --skip-build) SKIP_BUILD=1 ;;
    --no-systemd) NO_SYSTEMD=1 ;;   # containers / CI: everything but the units
    --no-store)   NO_STORE=1 ;;     # skip the loopback image (store dir on the root FS)
    --start)      START=1 ;;
    -h|--help)    sed -n '2,16p' "$0"; exit 0 ;;
    *) echo "install.sh: unknown option $a" >&2; exit 2 ;;
  esac
done

log() { echo "[install] $*"; }
die() { echo "[install] ERROR: $*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "run as root (sudo)"
[ "$(uname -s)" = Linux ] || die "Linux only"
command -v python3 >/dev/null || die "python3 missing (make bootstrap)"
python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' || die "Python >= 3.10 required"

# --- 1. build ---------------------------------------------------------------------------
if [ "$SKIP_BUILD" -eq 0 ]; then
  for t in cmake ninja g++; do command -v "$t" >/dev/null || die "$t missing (make bootstrap)"; done
  log "building C++ (Release) in $BUILD"
  cmake -S "$REPO" -B "$BUILD" -G Ninja -DCMAKE_BUILD_TYPE=Release >/dev/null
  cmake --build "$BUILD" -j "$(nproc)"
fi
[ -x "$BUILD/bin/oe-stored" ] || die "no $BUILD/bin/oe-stored (drop --skip-build)"

# --- 2. accounts -------------------------------------------------------------------------
log "accounts (accounts.conf)"
while read -r kind rest; do
  case "$kind" in
    groups:) for g in $rest; do getent group "$g" >/dev/null || groupadd --system "$g"; done ;;
    user:)
      set -- $rest; u="$1"; prim="$2"; shift 2
      extra="$(IFS=,; echo "$*")"
      if ! getent passwd "$u" >/dev/null; then
        useradd --system --no-create-home --home-dir "$VAR" --shell /usr/sbin/nologin \
                --gid "$prim" ${extra:+--groups "$extra"} "$u"
      else
        usermod --gid "$prim" ${extra:+--groups "$extra"} "$u"
      fi ;;
  esac
done < <(grep -E '^(groups|user):' "$HERE/accounts.conf")

# --- 3. code, config, venv ----------------------------------------------------------------
log "installing to $PREFIX"
install -d -m 755 "$PREFIX" "$PREFIX/bin" "$PREFIX/scenes"
install -m 755 "$BUILD"/bin/oe-* "$PREFIX/bin/"
rm -rf "$PREFIX/config" "$PREFIX/plugins"
cp -r "$REPO/config" "$PREFIX/config"
cp -r "$REPO/plugins" "$PREFIX/plugins"
cp "$REPO/pyproject.toml" "$PREFIX/"          # repo_root() marker for OE_REPO_ROOT
if ls "$REPO"/scenes/*.oescene >/dev/null 2>&1; then
  cp "$REPO"/scenes/*.oescene "$PREFIX/scenes/"   # never *.truth.json: onboard has no truth
else
  log "WARNING: no scenes in $REPO/scenes (run make scenes first); demo needs them"
fi
# --system-site-packages: JetPack's CuPy / numpy builds (if installed) stay visible, so the
# GPU path (OE_GPU=auto) can be tried without building CuPy into the venv.
[ -x "$PREFIX/venv/bin/python" ] || python3 -m venv --system-site-packages "$PREFIX/venv"
"$PREFIX/venv/bin/pip" install -q --upgrade pip
"$PREFIX/venv/bin/pip" install -q "$REPO[compute,ground]" 2>&1 | grep -v -i "warning\|deprecat\|^ *!\|\*\*\*\|^ *$\|corresp\|SPDX\|packaging.python\|2027" || true
"$PREFIX/venv/bin/python" -c "import cbor2, yaml, numpy, nacl, fastapi, uvicorn, PIL" \
  || die "Python dependencies missing in $PREFIX/venv"
# Image hash recorded in every manifest (BRIEF §6.5): binaries + Python package + config.
IMAGE_HASH="$( (cd "$PREFIX" && find bin config plugins -type f -print0 | sort -z \
               | xargs -0 sha256sum) | sha256sum | cut -c1-16)"
echo "$IMAGE_HASH" > "$PREFIX/IMAGE_HASH"
chmod -R a+rX "$PREFIX"

# --- 4. keys and policy -------------------------------------------------------------------
log "keys and policy in $ETC"
install -d -m 750 -o root -g orbitedge "$ETC" "$ETC/keys" "$ETC/policy"
if [ ! -f "$ETC/keys/onboard_ed25519" ]; then
  log "generating the onboard signing key (provisioned once; never leaves the Jetson)"
  "$PREFIX/venv/bin/python" - "$ETC/keys/onboard_ed25519" <<'EOF'
import sys
from nacl.signing import SigningKey
k = SigningKey.generate()
open(sys.argv[1], "wb").write(bytes(k))
open(sys.argv[1] + ".pub", "wb").write(bytes(k.verify_key))
EOF
fi
chown oe-store:root "$ETC/keys/onboard_ed25519"; chmod 400 "$ETC/keys/onboard_ed25519"
chmod 644 "$ETC/keys/onboard_ed25519.pub"
if [ ! -f "$ETC/keys/cmd_hmac.key" ]; then
  log "generating the telecommand HMAC key (copy it to the ground: export-ground-keys.sh)"
  head -c 32 /dev/urandom > "$ETC/keys/cmd_hmac.key"
fi
chown root:oe-cmdkey "$ETC/keys/cmd_hmac.key"; chmod 440 "$ETC/keys/cmd_hmac.key"
# The policy signer stays on the ground (keys/dev/policy_ed25519, created on first signing);
# the Jetson gets its public key and a signed policy.
(cd "$REPO" && OE_REPO_ROOT="$REPO" "$PREFIX/venv/bin/python" -m orbitedge.tools.sign_policy \
   --out "$ETC/policy/mission-policy.signed.cbor")
install -m 644 "$REPO/keys/dev/policy_ed25519.pub" "$ETC/keys/policy_ed25519.pub"
chmod 644 "$ETC/policy/mission-policy.signed.cbor"
cat > "$ETC/orbitedge.env" <<EOF
# Environment of oe-supervisor.service (written by install.sh)
OE_PROFILE=jetson
OE_REPO_ROOT=$PREFIX
OE_CONFIG_DIR=$PREFIX/config
OE_BIN_DIR=$PREFIX/bin
OE_IMAGE_HASH=$IMAGE_HASH
PYTHONDONTWRITEBYTECODE=1
PYTHONUNBUFFERED=1
EOF
# An overlay for site values (two-box IPs, ...) is picked up when present.
[ -f "$ETC/overlay.yaml" ] && echo "OE_OVERLAY=$ETC/overlay.yaml" >> "$ETC/orbitedge.env"

# --- 5. state directories -----------------------------------------------------------------
log "state in $VAR"
install -d -m 2770 -o root -g orbitedge "$VAR"
install -d -m 700 -o oe-downlink -g orbitedge "$VAR/downlink"
install -d -m 750 -o oe-ground -g orbitedge "$VAR/ground"
install -d -m 2775 -o root -g orbitedge "$VAR/powercut"

# --- 6. store -----------------------------------------------------------------------------
if [ "$NO_STORE" -eq 0 ] && [ "$NO_SYSTEMD" -eq 0 ]; then
  "$HERE/setup-store.sh"
else
  install -d -m 750 -o oe-store -g orbitedge /srv/orbitedge/store
  log "store: plain directory /srv/orbitedge/store (no loopback image)"
fi

# --- 7. systemd ---------------------------------------------------------------------------
if [ "$NO_SYSTEMD" -eq 0 ]; then
  log "systemd units"
  install -m 644 "$HERE"/systemd/*.service "$HERE"/systemd/*.target /etc/systemd/system/
  systemctl daemon-reload
  systemctl enable orbitedge.target >/dev/null
  [ "$START" -eq 1 ] && systemctl start orbitedge.target
  log "done: systemctl start orbitedge.target; journalctl -u oe-supervisor -f"
else
  log "done (no systemd): run as root with  set -a; . $ETC/orbitedge.env; set +a;"
  log "  $PREFIX/venv/bin/python -m orbitedge.supervisor"
fi
