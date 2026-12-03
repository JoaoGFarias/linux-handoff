#!/bin/sh
# Bootstrap for openSUSE (Tumbleweed / Leap) containers.
. "$(dirname "$0")/common.sh"
zypper --non-interactive refresh
zypper --non-interactive install --no-recommends openssh-server openssh-clients rsync python3 curl ca-certificates git tar gzip procps
link_sshd; install_uv; report
