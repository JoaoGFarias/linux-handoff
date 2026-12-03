#!/bin/sh
# Bootstrap the test dependencies on Arch-family containers (archlinux:latest).
. "$(dirname "$0")/common.sh"
pacman -Syu --noconfirm --needed openssh rsync python curl ca-certificates git sudo
link_sshd; install_uv; report
