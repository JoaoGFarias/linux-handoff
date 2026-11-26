# artix-migrate

An interactive terminal UI that moves your stuff from an **old Arch-family laptop** (Artix, Arch, Manjaro, EndeavourOS…)
to a **new one** over SSH + rsync, with guard rails. Built for the "I just installed a fresh system and want my old one back"
moment, and tested mostly against Artix → [Omarchy](https://omarchy.org), but nothing in it is tied to either.

> **Status: early / pre-1.0.** Tested heavily against hostile inputs and a real local `sshd`, but not yet widely used.
> Run it with `--dry-run` first, and keep the old laptop untouched until you've lived on the new one for a while.

## What it does

1. **Connect**: type a host or scan your LAN for machines with SSH open. It shows the host-key fingerprint and asks you to
   confirm it *before* a password is ever sent. One multiplexed SSH connection is reused for everything (password is typed once).
2. **Scan** the old machine: system info, explicitly installed packages, enabled services, git repos, folder sizes.
3. **Choose** what to move, in tabs: folders, dotfiles, `~/.config`, app data, keys/secrets, packages, and a git-safety report
   (uncommitted work, unpushed commits, repos with no remote). Things that already exist here, or are managed by Omarchy, start unticked.
4. **Review** and pick where files go: *smart* (folders & keys in place, configs to a staging dir), *staging only*, or *in place*.
   Existing files are never overwritten.
5. **Transfer** with live progress, then get `MIGRATION_NOTES.md` (package lists, services to port to systemd, risky repos, failures)
   and an optional one-key package install (`pacman` + `yay`).

It follows your live Omarchy theme colours if present, otherwise a dark default.

**GnuPG:** `common.conf` stays on the old laptop. If it enables `use-keyboxd`, only that line is written here, unless this machine already has its own keyring. The keys listed on both machines are then compared, and a missing key marks the item as failed. This check applies when `.gnupg` is placed in your home, not when it is staged.

## Install & run

Requires Python ≥ 3.13, `rsync` ≥ 3.2.5 and `ssh` on **both** machines, and an SSH server running on the old laptop.

```sh
git clone <this repo> && cd artix-migrate
uv run artix-migrate --dry-run          # nothing is copied; see what would happen
uv run artix-migrate                    # the real thing
uv run artix-migrate --demo             # try the UI using THIS machine as the "old laptop" (no SSH)
uv run artix-migrate --staging ~/old-laptop
```

On the old laptop: `sudo rc-service sshd start` (OpenRC) or `sudo sv up sshd` (runit) or `sudo systemctl start sshd`.
Both machines must be on the same network.

## Security model

The old laptop is treated as **untrusted**: it may be compromised, and file names on it are attacker-controlled.

- **No network calls other than SSH to the host you type and the optional port-22 scan of your own /24.**
  No telemetry, no update checks, no AI/API calls, no DNS lookups of scanned hosts. Checked with static analysis and a runtime
  audit hook that logs every socket and subprocess call.
- Host key is verified before authentication (`StrictHostKeyChecking=yes`, fingerprint modal); a changed key is a hard error.
- Password goes to `ssh` through an `SSH_ASKPASS` helper reading a 0600 file in a 0700 directory, removed right after connect;
  never in argv or the environment; cleaned on exit, failure, SIGTERM and SIGHUP.
- Remote names are validated (no `/`, `..`, control chars, newlines) and every destination is re-checked to stay inside the
  staging dir or `$HOME`. Remote rsync wildcards are escaped. Symlinks, devices and setuid bits are not copied.
- Package names are validated and always passed after `--`; AUR packages are never preselected.
- Everything shown on screen is sanitised (no terminal escape / markup injection).
- Executable config that could run code later (`~/.ssh/config`, `authorized_keys`, `rc`, `gpg-agent.conf`, password-store hooks…)
  is **not** copied in place, and is listed in the notes for manual review.
- Output sizes from the remote are bounded, so a hostile or huge remote can't exhaust memory.

What it can't protect against: a malicious *rsync sender protocol* implementation, and anything you choose to run from the copied files.

## Scope and limits

- **Arch-family first.** The package step uses `pacman`/`yay`; Artix-specific packages (`*-openrc`, `*-runit`, `elogind`…) are skipped.
  Adding `apt`/`dnf` would mean a small package-manager adapter. PRs welcome.
- Services are **listed, not ported**: you'll translate OpenRC/runit services to systemd by hand (the notes tell you which).
- Re-running the same selection resumes an interrupted transfer (rsync `--partial`; unchanged files are skipped).
- Toolchains (`~/.cargo`, `~/.nvm`, venvs…) default to *unticked*: reinstall them rather than copy.

## Development

```sh
uv run pytest -q          # ~470 tests, including regression tests for every audited security bug
```

The `tests/` directory contains one regression test per fixed security issue (path traversal, option injection, host-key
verification, markup/escape injection, password handling, symlinks, wildcard expansion, resource limits, …).

## License

MIT, see [LICENSE](LICENSE).
