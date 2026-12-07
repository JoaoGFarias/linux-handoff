#!/bin/sh
# linux-handoff: get the OLD laptop ready to be copied from.
#
# Runs a temporary SSH server in the foreground; Ctrl-C ends it. The system's SSH configuration is not
# edited and no service is enabled. It asks before every change.
#
#   sh prepare-source.sh [--from NEW_LAPTOP_IP] [--port N] [--user NAME] [--check]
set -u

PORT=22
FROM=""
WHO=""
CHECK=0
INSTALL=0      # set once the user has agreed to install what is missing
VIA_COMMAND=0  # run by "linux-handoff prepare-source"
SSH_DIR=${LINUX_HANDOFF_SSH_DIR:-/etc/ssh}
SBIN=${LINUX_HANDOFF_SBIN-"/usr/sbin /usr/bin /usr/local/sbin"}
PID=""
FW=""
FW_RULE=""

say() { printf '%s\n' "$*"; }
die() { printf 'prepare-source: %s\n' "$*" >&2; exit 1; }
bad() { printf 'prepare-source: %s\n' "$*" >&2; exit 2; }
confirm() {
  printf '%s [y/N] ' "$1"
  ans=""
  read -r ans || true
  printf '\n'
  case $ans in y|Y|yes|YES) return 0 ;; esac
  return 1
}
usage() {
  say "usage: prepare-source.sh [--from ADDRESS] [--port N] [--user NAME] [--check]"
  say "  --from ADDRESS  only accept logins from the new laptop's address"
  say "  --port N        port for the temporary SSH server (default 22)"
  say "  --user NAME     account the new laptop logs in to (default: you)"
  say "  --check         only report what is there; change nothing"
}
have() { command -v "$1" >/dev/null 2>&1; }
find_bin() {
  if have "$1"; then command -v "$1"; return 0; fi
  for d in $SBIN; do
    if [ -x "$d/$1" ]; then say "$d/$1"; return 0; fi
  done
  return 1
}

while [ $# -gt 0 ]; do
  case $1 in
    --from) [ $# -ge 2 ] || bad "--from needs an address"; FROM=$2; shift 2 ;;
    --port) [ $# -ge 2 ] || bad "--port needs a number"; PORT=$2; shift 2 ;;
    --user) [ $# -ge 2 ] || bad "--user needs a name"; WHO=$2; shift 2 ;;
    --check) CHECK=1; shift ;;
    --install) INSTALL=1; shift ;;
    --via-command) VIA_COMMAND=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) bad "unknown option (see --help)" ;;
  esac
done
case $PORT in ''|*[!0-9]*|??????*) bad "invalid port" ;; esac
{ [ "$PORT" -ge 1 ] && [ "$PORT" -le 65535 ]; } || bad "invalid port"
case $FROM in *[!0-9a-fA-F.:/]*) bad "--from must be an IP address" ;; esac
case $WHO in -*|*[!A-Za-z0-9._-]*) bad "invalid user name" ;; esac

# ---------------------------------------------------------------- what is there
listening() {
  hex=$(printf '%04X' "$PORT")
  cat /proc/net/tcp /proc/net/tcp6 2>/dev/null |
    awk -v p="$hex" '$4 == "0A" { n = split($2, a, ":"); if (a[n] == p) f = 1 } END { exit !f }'
}
fingerprint() { ssh-keygen -lf "$1" 2>/dev/null | awk 'NR == 1 { print $2 " " $NF }'; }
served_fingerprint() {
  have ssh-keyscan || return 0
  keys=$(ssh-keyscan -p "$PORT" -T 5 127.0.0.1 2>/dev/null | grep -v '^#')
  line=$(printf '%s\n' "$keys" | grep ' ssh-ed25519 ' | head -n 1)
  [ -n "$line" ] || line=$(printf '%s\n' "$keys" | head -n 1)
  [ -n "$line" ] || return 0
  printf '%s\n' "$line" | ssh-keygen -lf - 2>/dev/null | awk 'NR == 1 { print $2 " " $NF }'
}
show_details() {
  say ""
  say "  On the new laptop, run linux-handoff and enter:"
  say "    user:     $1"
  say "    port:     $PORT"
  if have ip; then
    ip -4 -o addr show scope global 2>/dev/null |
      awk '{ split($4, a, "/"); print "    address:  " a[1] "  (" $2 ")" }'
  else
    say "    address:  $(hostname -i 2>/dev/null)"
  fi
  say "    password: your login password on this laptop"
  say ""
  say "  When it shows a fingerprint, trust it only if it is exactly:"
  say "    $2"
  say ""
}

SSHD=$(find_bin sshd) || SSHD=""
RSYNC=0
have rsync && RSYNC=1

if [ "$CHECK" = 1 ]; then
  if [ -n "$SSHD" ]; then say "sshd: found"; else say "sshd: missing"; fi
  if [ "$RSYNC" = 1 ]; then say "rsync: found"; else say "rsync: missing"; fi
  if listening; then say "port $PORT: something is listening"; else say "port $PORT: free"; fi
  fp=$(fingerprint "$SSH_DIR/ssh_host_ed25519_key.pub")
  say "host key: ${fp:-none yet}"
  exit 0
fi

# The account the new laptop will log in to.
if [ "$(id -u)" = 0 ]; then WHO=${WHO:-${SUDO_USER:-${DOAS_USER:-}}}; else WHO=${WHO:-$(id -un)}; fi
{ [ -n "$WHO" ] && [ "$WHO" != root ]; } || bad "run this as your normal user, or pass --user NAME (not root)"
case $WHO in -*|*[!A-Za-z0-9._-]*) bad "invalid user name" ;; esac
id "$WHO" >/dev/null 2>&1 || bad "there is no user called $WHO"

# An SSH server that is already running needs no root and no changes.
use_running_server() {
  fp=$(served_fingerprint)
  [ -n "$fp" ] || fp=$(fingerprint "$SSH_DIR/ssh_host_ed25519_key.pub")
  [ -n "$fp" ] || die "port $PORT is in use, but not by an SSH server I can read. Try --port 2222."
  say "An SSH server is already listening on port $PORT. It was left as it is."
  [ -z "$FROM" ] || say "(--from does not apply to a server that was already running.)"
  show_details "$WHO" "$fp"
  say "  If the password is refused, that server may only accept keys."
  exit 0
}
RUNNING=0
if listening; then RUNNING=1; fi
[ "$RUNNING" = 0 ] || [ "$RSYNC" = 0 ] || use_running_server

# ---------------------------------------------------------------- what is missing, and may we install it
install=""
missing=""
[ -n "$SSHD" ] || [ "$RUNNING" = 1 ] || missing="an SSH server (sshd)"
[ "$RSYNC" = 1 ] || missing="${missing:+$missing, }rsync"
have ssh-keygen || missing="${missing:+$missing, }ssh-keygen"
if [ -n "$missing" ]; then
  if have pacman; then install="pacman -S --needed openssh rsync"
  elif have apt-get; then install="apt-get install openssh-server rsync"
  elif have dnf; then install="dnf install openssh-server rsync"
  elif have zypper; then install="zypper install openssh rsync"
  elif have apk; then install="apk add openssh rsync"
  elif have xbps-install; then install="xbps-install -S openssh rsync"
  else die "missing: $missing. Install them, then run this again."
  fi
  # With a server already running, do not add or touch another one.
  if [ "$RUNNING" = 1 ]; then install="${install%openssh*}rsync"; fi
  if [ "$INSTALL" = 0 ]; then
    say "Missing: $missing"
    say "This would run (as root):  $install"
    if ! confirm "Install now? (the packages stay installed)"; then
      if [ "$VIA_COMMAND" = 1 ]; then
        say "If you would rather not install from here, save the plain script and run it yourself:"
        say "    linux-handoff prepare-source --write prepare-source.sh"
        say "    sh prepare-source.sh"
        say "It needs no Python, so you can then remove linux-handoff from this laptop. Copying still needs"
        say "an SSH server and rsync, so the script still needs them installed."
      else
        say "Copying needs them. Install them by hand, then run this again."
      fi
      die "nothing was changed"
    fi
    INSTALL=1
  fi
fi

# ---------------------------------------------------------------- become root
if [ "$(id -u)" != 0 ]; then
  [ -f "$0" ] || die "save this script to a file first, then run: sh prepare-source.sh"
  elevate=""
  if have sudo; then elevate=sudo; elif have doas; then elevate=doas; fi
  [ -n "$elevate" ] || die "root is needed: run this as root with --user $WHO"
  say "Starting an SSH server needs root; $elevate may ask for your password."
  set -- --port "$PORT" --user "$WHO"
  [ -z "$FROM" ] || set -- "$@" --from "$FROM"
  [ "$INSTALL" = 0 ] || set -- "$@" --install
  [ "$VIA_COMMAND" = 0 ] || set -- "$@" --via-command
  exec "$elevate" sh "$0" "$@"
fi

# ---------------------------------------------------------------- install what is missing
if [ -n "$missing" ]; then
  had_sshd=$SSHD
  # shellcheck disable=SC2086
  $install || die "the install failed (the package list may need refreshing first)"
  have rsync || die "still no rsync after installing"
  [ "$RUNNING" = 0 ] || use_running_server
  SSHD=$(find_bin sshd) || die "still no sshd after installing"
  # Debian-family packages start the service and enable it at boot; we only want our temporary one.
  if [ -z "$had_sshd" ] && have apt-get; then
    if have systemctl; then
      systemctl disable --now ssh.service >/dev/null 2>&1
      systemctl disable --now ssh.socket >/dev/null 2>&1
    elif have service; then
      service ssh stop >/dev/null 2>&1
      have update-rc.d && update-rc.d ssh disable >/dev/null 2>&1
    fi
    say "Turned off the SSH service that the package had switched on."
  fi
fi
case $SSHD in /*) ;; *) die "could not find the full path of sshd" ;; esac
! listening || die "port $PORT is already in use. Try --port 2222."

if [ ! -f "$SSH_DIR/ssh_host_ed25519_key" ]; then
  confirm "This laptop has no SSH host key. Create one? (it stays on this machine)" || die "nothing was started"
  ssh-keygen -q -t ed25519 -N "" -f "$SSH_DIR/ssh_host_ed25519_key" || die "could not create the host key"
fi
FP=$(fingerprint "$SSH_DIR/ssh_host_ed25519_key.pub")
[ -n "$FP" ] || die "could not read the host key"

# ---------------------------------------------------------------- the temporary server
allow=$WHO
[ -z "$FROM" ] || allow="$WHO@$FROM"
set -- -o "Port=$PORT" -o "AllowUsers=$allow" -o PermitRootLogin=no -o PasswordAuthentication=yes \
  -o PermitEmptyPasswords=no -o MaxAuthTries=3 -o LoginGraceTime=30 -o AllowTcpForwarding=no \
  -o AllowAgentForwarding=no -o X11Forwarding=no -o PermitTunnel=no -o PermitUserEnvironment=no \
  -o PidFile=none -o UsePAM=yes
for kind in ed25519 ecdsa rsa; do
  [ ! -f "$SSH_DIR/ssh_host_${kind}_key" ] || set -- "$@" -o "HostKey=$SSH_DIR/ssh_host_${kind}_key"
done
mkdir -p /run/sshd 2>/dev/null || true   # Debian's privilege separation directory
"$SSHD" -t -f /dev/null "$@" || die "sshd rejected the settings; nothing was started"

say ""
say "While this runs, anyone on this network who knows ${WHO}'s password can log in to this laptop."
[ -n "$FROM" ] && say "Logins are limited to $FROM."
say "Only continue on a network you trust, with a password that is hard to guess."
confirm "Start the temporary SSH server?" || die "nothing was started"

descendants() {
  cat /proc/[0-9]*/status 2>/dev/null |
    awk -v root="$1" '/^Pid:/ { p = $2 } /^PPid:/ { parent[p] = $2 }
      END { seen[root] = 1
            do { more = 0
                 for (c in parent) if (!(c in seen) && (parent[c] in seen)) { seen[c] = 1; more = 1; print c }
            } while (more) }'
}
cleanup() {
  trap '' INT TERM HUP
  trap - EXIT
  if [ -n "$PID" ]; then
    # Open sessions outlive the listener, so collect them before stopping it.
    all="$PID $(descendants "$PID" | tr '\n' ' ')"
    # shellcheck disable=SC2086
    kill $all 2>/dev/null
    sleep 1
    # shellcheck disable=SC2086
    kill -9 $all 2>/dev/null
    say ""
    say "Temporary SSH server stopped."
    PID=""
  fi
  # shellcheck disable=SC2086
  case $FW in
    ufw) ufw delete allow $FW_RULE >/dev/null 2>&1 || say "Remove the firewall rule yourself: ufw delete allow $FW_RULE" ;;
    firewalld) firewall-cmd --remove-port="$PORT/tcp" >/dev/null 2>&1 || say "Remove the firewall port yourself: $PORT/tcp" ;;
  esac
  FW=""
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

if have ufw && ufw status 2>/dev/null | grep -q '^Status: active'; then
  if [ -n "$FROM" ]; then FW_RULE="from $FROM to any port $PORT proto tcp"; else FW_RULE="$PORT/tcp"; fi
  if confirm "The firewall (ufw) is on. Open port $PORT until this stops?"; then
    # shellcheck disable=SC2086
    added=$(ufw allow $FW_RULE 2>&1) || die "ufw refused the rule: $added"
    case $added in *Skipping*) ;; *) FW=ufw ;; esac   # never delete a rule that was already there
  else
    say "The new laptop may not be able to connect."
  fi
elif have firewall-cmd && firewall-cmd --state >/dev/null 2>&1; then
  if ! firewall-cmd --query-port="$PORT/tcp" >/dev/null 2>&1 &&
    ! { [ "$PORT" = 22 ] && firewall-cmd --query-service=ssh >/dev/null 2>&1; }; then
    if confirm "The firewall (firewalld) is on. Open port $PORT until this stops?"; then
      firewall-cmd --add-port="$PORT/tcp" >/dev/null || die "firewalld refused the port"
      FW=firewalld
    else
      say "The new laptop may not be able to connect."
    fi
  fi
fi

# Keep the laptop awake while the server runs, where logind allows it.
awake=""
for tool in systemd-inhibit elogind-inhibit; do
  if have "$tool" && "$tool" --what=sleep true >/dev/null 2>&1; then awake=$tool; break; fi
done
if [ -n "$awake" ]; then
  "$awake" --what=sleep:idle:handle-lid-switch --why="linux-handoff is copying" "$SSHD" -D -e -f /dev/null "$@" &
else
  "$SSHD" -D -e -f /dev/null "$@" &
fi
PID=$!
sleep 1
kill -0 "$PID" 2>/dev/null || { PID=""; die "the SSH server did not start (see the message above)"; }

show_details "$WHO" "$FP"
[ -n "$awake" ] || say "  Keep this laptop awake and plugged in."
say "  Leave this window open. Press Ctrl-C when the copy is finished."
say ""
wait "$PID"
