# Sourced by the per-family bootstrap scripts. Not meant to be run directly.
set -eu

# retry <cmd...>: package mirrors are flaky (404 on a stale index, resets); try up to 4 times.
retry() {
  n=1
  until "$@"; do
    [ "$n" -ge 4 ] && { echo "giving up after $n attempts: $*" >&2; return 1; }
    echo "retry $n: $*" >&2; n=$((n + 1)); sleep $((n * 3))
  done
}

# The unit tests start a throw-away sshd from /usr/bin/sshd (and skip if it is missing).
# Most non-Debian distros put it in /usr/sbin, so link it.
link_sshd() {
  real=$(command -v sshd 2>/dev/null || true)
  [ -n "$real" ] || for p in /usr/sbin/sshd /usr/bin/sshd /usr/local/sbin/sshd; do [ -x "$p" ] && real=$p && break; done
  [ -n "$real" ] || { echo "sshd not found after install" >&2; exit 1; }
  [ -e /usr/bin/sshd ] || ln -s "$real" /usr/bin/sshd
  mkdir -p /run/sshd /var/empty
  ssh-keygen -A >/dev/null 2>&1 || true
  # sshd refuses key logins for "locked" accounts; Fedora images ship root as '!unprovisioned'.
  [ -w /etc/shadow ] && sed -i -E 's/^root:![^:]*:/root:*:/' /etc/shadow || true
}

# uv via the official installer (needs curl or wget), unless already present.
install_uv() {
  [ "${SKIP_UV:-0}" = 1 ] && return 0
  command -v uv >/dev/null 2>&1 && return 0
  if command -v curl >/dev/null 2>&1; then curl -LsSf https://astral.sh/uv/install.sh | sh
  else wget -qO- https://astral.sh/uv/install.sh | sh; fi
  export PATH="$HOME/.local/bin:$PATH"
}

report() {
  echo "== versions"; rsync --version | head -1; ssh -V 2>&1; /usr/bin/sshd -V 2>&1 | head -1 || true
  python3 --version 2>&1 || true
}
