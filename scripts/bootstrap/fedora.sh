#!/bin/sh
# Bootstrap for Fedora / RHEL-family containers.
. "$(dirname "$0")/common.sh"
dnf install -y openssh-server openssh-clients rsync sudo python3 curl ca-certificates git procps-ng
link_sshd; install_uv; report
