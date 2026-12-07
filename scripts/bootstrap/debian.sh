#!/bin/sh
# Bootstrap for Debian and Ubuntu containers.
. "$(dirname "$0")/common.sh"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq --no-install-recommends openssh-server openssh-client rsync sudo python3 curl ca-certificates git procps
link_sshd; install_uv; report
