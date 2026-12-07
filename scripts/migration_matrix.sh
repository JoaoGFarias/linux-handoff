#!/bin/sh
# Cross-distro migration check: run the integration tests (tests/integration) from a TARGET distro container
# against a SOURCE distro container (sshd + rsync + seeded home + native package DB) over a private network.
#
#   scripts/migration_matrix.sh <source> <target>      e.g.  scripts/migration_matrix.sh debian arch
#   scripts/migration_matrix.sh --all                  every pair in docker/matrix.txt
#
# Names come from docker/distros.conf. ENGINE=docker|podman (auto-detected). CLEAN_IMAGES=1 removes the built
# images afterwards. Nothing leaves your machine except image/package/uv downloads inside the build.
set -eu
ROOT=$(cd "$(dirname "$0")/.." && pwd)
cd "$ROOT"

if [ "${1:-}" = --all ]; then
  rc=0
  PAIRS=$(grep -v '^[[:space:]]*#' docker/matrix.txt | grep -v '^[[:space:]]*$' | awk '{print $1 ":" $2}')
  for p in $PAIRS; do
    sh "$0" "${p%%:*}" "${p##*:}" || { echo "FAILED: $p"; rc=1; }
  done
  exit $rc
fi

SRC=${1:?usage: migration_matrix.sh <source> <target>}
TGT=${2:?usage: migration_matrix.sh <source> <target>}

ENGINE=${ENGINE:-}
if [ -z "$ENGINE" ]; then
  if docker info >/dev/null 2>&1; then ENGINE=docker; elif podman info >/dev/null 2>&1; then ENGINE=podman
  else echo "neither docker nor podman is usable" >&2; exit 2; fi
fi

lookup() { # name -> "image family simulate"
  awk -v n="$1" '$1 == n { print $2, $3, $4 }' docker/distros.conf | head -n1
}
set -- $(lookup "$SRC"); S_IMG=${1:-}; S_FAM=${2:-}; S_SIM=${3:--}
set -- $(lookup "$TGT"); T_IMG=${1:-}; T_FAM=${2:-}
[ -n "$S_IMG" ] || { echo "unknown source distro '$SRC' (see docker/distros.conf)" >&2; exit 2; }
[ -n "$T_IMG" ] || { echo "unknown target distro '$TGT' (see docker/distros.conf)" >&2; exit 2; }

SRC_TAG=linux-handoff-mm-source-$SRC
TGT_TAG=linux-handoff-mm-target-$TGT
NET=am-mm-$$
CSRC=am-mm-src-$$
WORK=$(mktemp -d "${TMPDIR:-/tmp}/am-mm.XXXXXX")
chmod 755 "$WORK"

cleanup() {
  $ENGINE rm -f "$CSRC" >/dev/null 2>&1 || true
  $ENGINE network rm "$NET" >/dev/null 2>&1 || true
  rm -rf "$WORK"
  if [ "${CLEAN_IMAGES:-0}" = 1 ]; then $ENGINE rmi -f "$SRC_TAG" "$TGT_TAG" >/dev/null 2>&1 || true; fi
}
trap cleanup EXIT INT TERM

echo "== $SRC ($S_IMG${S_SIM:+, simulate=$S_SIM}) -> $TGT ($T_IMG)  [engine: $ENGINE]"
$ENGINE build -q -f docker/source/Dockerfile --build-arg "BASE=$S_IMG" --build-arg "FAMILY=$S_FAM" \
  --build-arg "SIMULATE=$S_SIM" -t "$SRC_TAG" . >/dev/null
$ENGINE build -q -f docker/target/Dockerfile --build-arg "BASE=$T_IMG" --build-arg "FAMILY=$T_FAM" \
  -t "$TGT_TAG" . >/dev/null

mkdir -p "$WORK/keys" "$WORK/out" "$WORK/ssh"
ssh-keygen -q -t ed25519 -N '' -f "$WORK/ssh/id_ed25519" -C am-mm
cp "$WORK/ssh/id_ed25519.pub" "$WORK/keys/authorized_keys"
chmod 700 "$WORK/ssh"; chmod 600 "$WORK/ssh/id_ed25519"; chmod 644 "$WORK/keys/authorized_keys"
chmod 777 "$WORK/out"

$ENGINE network create "$NET" >/dev/null
$ENGINE run -d --name "$CSRC" --network "$NET" --network-alias source \
  -v "$WORK/keys:/keys:ro,Z" -v "$WORK/out:/out:Z" "$SRC_TAG" >/dev/null

i=0
until [ -s "$WORK/out/host.pub" ]; do
  i=$((i+1)); [ $i -gt 60 ] && { echo "source sshd did not come up" >&2; $ENGINE logs "$CSRC" >&2; exit 1; }
  sleep 1
done
echo "source $(awk '{print $1, $2}' "$WORK/out/host.pub")" > "$WORK/ssh/known_hosts"
chmod 644 "$WORK/ssh/known_hosts"

rc=0
$ENGINE run --rm --network "$NET" \
  -v "$ROOT":/src:ro,Z -v "$WORK/ssh":/ssh-in:ro,Z \
  -e LINUX_HANDOFF_INTEGRATION=1 -e LINUX_HANDOFF_SOURCE_HOST=source -e LINUX_HANDOFF_SOURCE_USER=alice \
  -e LINUX_HANDOFF_SOURCE_KEY=/root/.ssh/id_ed25519 -e LINUX_HANDOFF_KNOWN_HOSTS=/root/.ssh/known_hosts -e "LINUX_HANDOFF_SOURCE_DISTRO=$SRC" \
  -e "LINUX_HANDOFF_TARGET_DISTRO=$TGT" -e "LINUX_HANDOFF_SIMULATED=$S_SIM" \
  "$TGT_TAG" sh -c '
    set -eu
    export PATH="$HOME/.local/bin:$PATH"
    mkdir -p /root/.ssh && cp /ssh-in/id_ed25519 /ssh-in/known_hosts /root/.ssh/ && chmod 700 /root/.ssh && chmod 600 /root/.ssh/id_ed25519
    mkdir -p /work && cp -a /src/. /work/ && rm -rf /work/.venv /work/.git && cd /work
    uv sync -q
    uv run pytest tests/integration -q -p no:cacheprovider
  ' || rc=$?
echo "== $SRC -> $TGT: ${rc}"
exit $rc
