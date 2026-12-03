#!/bin/sh
# Build-time seeding of the source container. usage: seed.sh <family> <simulate: artix|->
set -eu
FAMILY=$1 SIM=${2:--}
H=/home/alice

# ---- user (random password, key auth only; busybox/shadow/xbps compatible) ----------------------------------
if command -v useradd >/dev/null 2>&1; then useradd -m -s /bin/sh alice; else adduser -D -s /bin/sh alice; fi
echo "alice:$(head -c 12 /dev/urandom | od -An -tx1 | tr -d ' \n')" | chpasswd
mkdir -p "$H"
find "$H" -mindepth 1 -delete   # drop /etc/skel files: only the seeded files below must exist

# ---- extra packages so the native DB has an "explicitly installed" set beyond the base image -------------------
case "$FAMILY" in
  arch)     pacman -S --noconfirm --needed jq tree >/dev/null ;;
  debian)   DEBIAN_FRONTEND=noninteractive apt-get install -y -qq jq tree >/dev/null ;;
  fedora)   dnf install -y -q jq tree >/dev/null ;;
  opensuse) zypper --non-interactive install -y jq tree >/dev/null ;;
  alpine)   apk add --no-cache jq tree >/dev/null ;;
  void)     xbps-install -y jq tree >/dev/null ;;
esac

# ---- expected package list (ground truth for future scan tests), outside the migrated home -------------------
mkdir -p /opt/fixture
case "$FAMILY" in
  arch)     pacman -Qqe ;;
  debian)   apt-mark showmanual ;;
  fedora|opensuse) rpm -qa --qf '%{NAME}\n' ;;
  alpine)   cat /etc/apk/world ;;
  void)     xbps-query -m ;;
esac | sort > /opt/fixture/expected-packages.txt

# ---- simulated Artix: an Arch image dressed up with OpenRC-style markers (NOT a real Artix system) ------------
if [ "$SIM" = artix ]; then
  sed -i -e 's/^ID=.*/ID=artix/' -e 's/^NAME=.*/NAME="Artix Linux"/' -e 's/^PRETTY_NAME=.*/PRETTY_NAME="Artix Linux (simulated)"/' /etc/os-release
  grep -q '^ID_LIKE=' /etc/os-release || echo 'ID_LIKE=arch' >> /etc/os-release
  mkdir -p /etc/runlevels/default /etc/init.d
  echo 'rc_parallel="NO"' > /etc/rc.conf
  echo simulated > /opt/fixture/SIMULATED
fi

# ---- seeded home: realistic files ------------------------------------------------------------------------
cd "$H"
mkdir -p Documents Pictures Projects/demo .config/app .local/share/app .cache/junk .mozilla/firefox/x.default
# every regular file's content is its own path relative to $H (no trailing newline): tests verify that
w() { mkdir -p "$(dirname -- "$1")"; printf '%s' "$1" > "$1"; }
w .bashrc; w .profile; w .gitconfig
w .config/app/settings.toml; w .local/share/app/state.db; w .cache/junk/blob
w Documents/notes.txt; w Documents/report.md; w Pictures/photo1.jpg
w Projects/demo/main.py; w Projects/demo/README.md; w .mozilla/firefox/x.default/prefs.js
w "Documents/with space.txt"; w "Documents/ünïcödé-文件.txt"
# a larger file for the interrupted-transfer test (~4 MiB, deterministic)
mkdir -p Videos && seq 1 600000 > Videos/big.log
# ---- hostile names (the contents of these must never escape the destination or be interpreted) -------------
printf '%s' "-rf" > ./-rf
printf '%s' "--delete" > ./--delete
printf '%s' '$(touch pwned)' > './$(touch pwned)'
printf '%s' '*' > './*'
printf '%s' "'; touch pwned2; '" > "./'; touch pwned2; '"
printf '%s' '..hidden..' > './..hidden..'
n=$(printf 'line\nbreak.txt'); printf '%s' "$n" > "./$n"
n=$(printf 'tab\there.txt'); printf '%s' "$n" > "./$n"
# symlinks: one safe relative (must survive), two escaping ones (rsync --safe-links must drop them)
ln -s notes.txt Documents/latest
ln -s /etc/passwd ./link-abs
ln -s ../../../../etc/shadow ./Documents/link-up
chown -R alice "$H"
chown -h alice "$H"/link-abs "$H"/Documents/link-up "$H"/Documents/latest
