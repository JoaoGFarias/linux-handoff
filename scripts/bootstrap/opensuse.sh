#!/bin/sh
# Bootstrap for openSUSE (Tumbleweed / Leap) containers.
# Tumbleweed's mirrors 404 on packages the cached index still lists, so always force-refresh the
# metadata first and retry (a refresh between attempts picks up the new snapshot).
. "$(dirname "$0")/common.sh"
zypper_install() {
  zypper --non-interactive --gpg-auto-import-keys refresh --force || true
  zypper --non-interactive install --no-recommends "$@"
}
retry zypper_install openssh-server openssh-clients rsync sudo python3 curl ca-certificates git tar gzip procps bash
link_sshd; install_uv; report
