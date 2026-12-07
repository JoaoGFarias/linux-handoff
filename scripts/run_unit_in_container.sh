#!/bin/sh
# Run the unit suite inside a distro container (what the distro-matrix workflow does).
#   scripts/run_unit_in_container.sh <image> <family> [pytest args...]   e.g.  archlinux:latest arch -k conn
# families: arch debian fedora opensuse alpine void.   Set ENGINE=podman to use podman.
set -eu
IMAGE=${1:?image} FAMILY=${2:?family}
ENGINE=${ENGINE:-docker}
shift 2
ROOT=$(cd "$(dirname "$0")/.." && pwd)
# Copy the tree (minus .venv/.git) so the container's uv env never touches the host checkout.
$ENGINE run --rm -v "$ROOT":/src:ro,Z "$IMAGE" sh -c '
  set -eu
  mkdir -p /work && cp -a /src/. /work/ && rm -rf /work/.venv /work/.git && cd /work
  sh scripts/bootstrap/'"$FAMILY"'.sh
  export PATH="$HOME/.local/bin:$PATH"
  uv sync && uv run pytest -q -p no:cacheprovider "$@"
  LINUX_HANDOFF_PREPARE=1 uv run pytest -q -p no:cacheprovider tests/integration/test_prepare_source_real.py
' sh "$@"
