#!/bin/sh
# Starts sshd with key auth only. Expects /keys/authorized_keys (ro) and writes the host public key to /out/host.pub.
set -eu
ssh-keygen -A >/dev/null 2>&1
mkdir -p /run/sshd /var/empty
cat > /opt/sshd_config <<EOF
Port 22
HostKey /etc/ssh/ssh_host_ed25519_key
AuthorizedKeysFile /keys/authorized_keys
StrictModes no
UsePAM no
PasswordAuthentication no
PubkeyAuthentication yes
AllowUsers alice
EOF
cp /etc/ssh/ssh_host_ed25519_key.pub /out/host.pub
exec /usr/bin/sshd -D -e -f /opt/sshd_config
