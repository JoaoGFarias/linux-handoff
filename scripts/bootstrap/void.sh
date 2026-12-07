#!/bin/sh
# Bootstrap for Void Linux (glibc image: ghcr.io/void-linux/void-glibc). xbps wants a sync + usually a
# self-update first; -y answers prompts, -S syncs the repo index.
. "$(dirname "$0")/common.sh"
xbps-install -Syu xbps || true
retry xbps-install -Syu
# gzip/tar: the image has no gzip, and tar (used by uv's installer and actions) needs it.
retry xbps-install -y openssh rsync sudo python3 curl ca-certificates git procps-ng bash tar gzip shadow
[ -f /etc/shadow ] || pwconv   # the image ships without shadow, so passwords could not be set
link_sshd; install_uv; report
