# Security

## Threat model (summary)

* **The old laptop is untrusted.** Everything it reports (file and directory names, symlinks, package names,
  `/etc/os-release`, command output, host keys) may be hostile. The tool sanitises text before showing it, validates
  names before using them, never builds shell commands from remote data, drops symlinks that point outside the copied
  tree (`rsync --safe-links`), strips setuid/setgid bits, and refuses paths with control characters.
* **The local network is untrusted.** SSH host keys are verified (`StrictHostKeyChecking=yes`, own known_hosts
  handling, explicit trust prompt); agent/X11/port forwarding and ProxyCommand/ProxyJump are disabled.
* **Nothing leaves your machines.** There is no telemetry, no update check and no cloud service: the only network
  traffic is SSH/rsync between the two computers you point it at. CI proves the test suite passes with no network
  (`no-egress` job: tests run inside `unshare -rn`).
* **Secrets:** passwords are used once for the SSH master connection via a private 0600 askpass file inside a 0700
  temp dir, then wiped. Secret-bearing folders (GnuPG, SSH keys, ...) are copied with restrictive modes.
* **Out of scope:** a compromised *target* machine, or a malicious user with root on either machine.

## Reporting a vulnerability

Please do not open a public issue. Open a **private security advisory on the repository** (the "Security" tab,
"Report a vulnerability"), with steps to reproduce and the affected version. You will get a response as soon as the
maintainer can, and a fix is released before details are made public.

## Supply chain

Runtime dependencies are checked against a permissive-license allowlist in CI (`scripts/check_licenses.py`), and the
dependency set is pinned by `uv.lock` (`uv sync --locked`).
