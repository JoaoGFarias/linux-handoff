# linux-handoff

An interactive terminal UI that moves your stuff from an **old Linux laptop** to the **machine you are sitting at** over
SSH + rsync, with guard rails: your home directory (folders, dotfiles, configs, keys) and the list of packages you installed.
Built for the "I just installed a fresh system and want my old one back" moment. The old and new systems can be different
distributions (for example Debian → Fedora, Ubuntu → Arch, Artix → [Omarchy](https://omarchy.org)); both are detected
automatically and can be overridden.

> **Status: early / pre-1.0.** Tested heavily against hostile inputs and a real local `sshd`, but not yet widely used.
> Run it with `--dry-run` first, and keep the old laptop untouched until you've lived on the new one for a while.

## What it does

1. **Connect**: type a host or scan your LAN for machines with SSH open. It shows the host-key fingerprint and asks you to
   confirm it *before* a password is ever sent. One multiplexed SSH connection is reused for everything (password is typed once).
2. **Scan** the old machine: system info, explicitly installed packages, enabled services, git repos, folder sizes.
3. **Choose** what to move, in tabs: folders, dotfiles, `~/.config`, app data, keys/secrets, packages, and a git-safety report
   (uncommitted work, unpushed commits, repos with no remote). Things that already exist here, or that the new system provisions
   itself (e.g. Omarchy-managed configs), start unticked.

   | Key | Action |
   |---|---|
   | `/` | focus the filter box of the current tab (case-insensitive match on name and note; packages also match `aur`/`repo`) |
   | `Esc` (in the filter box) | clear the filter and go back to the list |
   | `a` / `n` / `i` | tick all / none / invert, for the items currently shown by the filter (all matches, even beyond the first 2,000 drawn) |
   | `r` | reset to the defaults and clear every filter |
   | `Ctrl+N` / `Ctrl+Q` | review and continue / quit |

   Filtering never loses a tick: items you ticked and then hid are still copied, and the filter text is never saved.
   Packages left out because they conflict with what is installed here are flagged by a warning above the Packages list
   and a badge on the tab (for example `Packages 83/87 ⚠4`); tick one to install it anyway (the installer still
   refuses real conflicts and skips them).
4. **Review** and pick where files go: *smart* (folders & keys in place, configs to a staging dir), *staging only*, or *in place*.
   Existing files are never overwritten.
5. **Transfer** with live progress, then get `MIGRATION_NOTES.md` (package lists, services to port to systemd, risky repos, failures)
   and an optional one-key package install using the *new* machine's package manager.

The TUI follows your live Omarchy theme colours if present, otherwise a dark default.

**GnuPG:** `common.conf` stays on the old laptop. If it enables `use-keyboxd`, only that line is written here, unless this machine already has its own keyring. The keys listed on both machines are then compared, and a missing key marks the item as failed. This check applies when `.gnupg` is placed in your home, not when it is staged.

## Install & run

Requirements:

- **Old laptop (source):** an SSH server, `rsync`, and a POSIX shell. No Python needed there (see
  [Prepare the old laptop](#prepare-the-old-laptop)).
- **This machine (target):** Python ≥ 3.13 (with [uv](https://docs.astral.sh/uv/)), `ssh`, `rsync` ≥ 3.2.5, and `sudo` for the
  optional package install.
- Both machines on the same network.

Install from [PyPI](https://pypi.org/project/linux-handoff/) on the new machine (pick one):

```sh
uv tool install linux-handoff      # or: pipx install linux-handoff
```

Then run it:

```sh
linux-handoff --dry-run          # nothing is copied; see what would happen
linux-handoff                    # the real thing
linux-handoff --demo             # try the UI using THIS machine as the "old laptop" (no SSH)
linux-handoff --staging ~/old-laptop
linux-handoff --list-os          # supported OS profiles
linux-handoff --source-os debian --target-os fedora
```

Upgrade later with `uv tool upgrade linux-handoff` (or `pipx upgrade linux-handoff`). To run from a checkout instead:
`git clone https://github.com/JoaoGFarias/linux-handoff && cd linux-handoff && uv run linux-handoff --dry-run`.

## Prepare the old laptop

This starts a **temporary SSH server** to copy from. Press Ctrl-C and it is gone: your SSH configuration is not edited
and no service is enabled. It shows the user, address, port and host-key fingerprint to use on the new machine.

**With linux-handoff on the old laptop** (needs uv or pipx there):

```sh
uv tool install linux-handoff
linux-handoff prepare-source
```

**Without Python:** the same thing as a plain `sh` script. Download it, read it, then run it (don't pipe it into `sh`;
it refuses):

```sh
curl -fLO https://raw.githubusercontent.com/JoaoGFarias/linux-handoff/v0.5.0/src/linux_handoff/prepare-source.sh
less prepare-source.sh
sh prepare-source.sh
```

No network on the old laptop? On the new one, `linux-handoff prepare-source --write prepare-source.sh` saves a copy for a
USB stick.

| Option | Meaning |
|---|---|
| `--from ADDRESS` | only accept logins from the new laptop's address (recommended) |
| `--port N` | use another port (default 22; the network scan on the new machine only looks at 22) |
| `--user NAME` | account to log in to (default: you) |
| `--check` | report what is installed and listening; change nothing |

What it asks before doing: installing an SSH server or `rsync` (they stay installed), creating a host key if there is
none (it stays), opening the port in `ufw` or `firewalld` (closed again on exit), and starting the server.

**While it runs, anyone on the same network who knows your password can log in.** Use a network you trust and a password
that is hard to guess. If an SSH server is already listening, the script changes nothing and just shows the details.
After a crash or power cut the temporary server does not come back, but a `ufw` rule may remain (`sudo ufw status`).

Tested with a real `sshd` in containers (Arch, Debian, Ubuntu, Fedora, Alpine, Void, openSUSE Leap). Containers have no
init system, firewall or SELinux enforcement, so those parts are only tested against stand-ins.

## Supported systems

Package migration is done per package manager: **pacman** (Arch, Artix, Manjaro, EndeavourOS, CachyOS, Omarchy), **apt**
(Debian, Ubuntu, Linux Mint, Pop!_OS), **dnf** (Fedora, RHEL family), **zypper** (openSUSE), **apk** (Alpine) and **xbps**
(Void). Any other system works in *files only* mode (the `generic` profile): your home directory is copied, packages are not.
Run `linux-handoff --list-os` for the exact list. Package names are not translated between distributions; only packages
that exist under the same name in the new system's repositories are offered.

<!-- MATRIX:START -->
Status words: **CI-verified** = ran green on GitHub Actions for the commit tagged as this release; **manually verified**
= run by hand on real hardware; **simulated** = a stand-in for the real system; **untested** = profile data only.
How each is run, and how to test another combination, is in [docs/TESTING.md](docs/TESTING.md).

**Source to target migration (SSH + rsync + OS/package-list detection, in containers)**

| Source | Target | Status | How |
|---|---|---|---|
| Artix | Arch | CI-verified, source **simulated** | Arch image rewritten to `ID=artix` with OpenRC markers; not a real Artix |
| Debian | Arch | CI-verified | `migration-matrix` workflow |
| Arch | Debian | CI-verified | `migration-matrix` workflow |
| Fedora | Debian | CI-verified | `migration-matrix` workflow |
| Alpine | Fedora | CI-verified | `migration-matrix` workflow |
| Ubuntu | Ubuntu | CI-verified | `migration-matrix` workflow |
| Real Artix laptop | Omarchy (Arch) | manually verified: file transfer only | first real run on the author's machines; package install was not fully verified at that point |
| any other pair (openSUSE, Void, Mint, Pop, Manjaro, ...) | any | untested | profile data only |

**Unit-test suite run inside each distribution (confirms ssh, rsync and Python behave there)**

| Distro | Status |
|---|---|
| Debian stable, Ubuntu 24.04, Fedora, Arch, Alpine, Void (glibc), openSUSE Leap 15.6 | CI-verified |

Not covered by any of the above: real package installs with apt, dnf, zypper, apk and xbps (only the commands that
would be run are tested), key or agent SSH auth, IPv6, and real machines other than the author's.
<!-- MATRIX:END -->

### OS selection and config file

Both systems are detected automatically (`/etc/os-release` on the old laptop, this machine's own for the target). Override with:

| Flag | Meaning |
|---|---|
| `--source-os ID` | OS of the old laptop: a profile id, or `auto` |
| `--target-os ID` | OS of this machine: a profile id, or `auto` |
| `--config PATH` | config file (default `~/.config/linux-handoff/config.toml`, honours `$XDG_CONFIG_HOME`) |
| `--list-os` | print the supported profile ids (including custom ones) and exit |

The Connect screen has the same two choices ("Source OS" / "Target OS"). Precedence: command line, then the config file,
then auto-detection. An unknown id exits with status 2 and lists the valid ones; a broken config file prints a one-line error
and exits with status 2.

`config.toml` (every part is optional; unknown keys are rejected):

```toml
[source]
os = "debian"          # or "auto"

[target]
os = "fedora"

# Custom profile, selectable by id everywhere above
[[profile]]
id = "mydistro"                    # [a-z0-9_-], up to 32 characters
name = "My Distro"
backend = "apt"                    # pacman | apt | dnf | zypper | apk | xbps; omit for files only
family = "debian"                  # optional; defaults from the backend
init = "systemd"                   # informational
managed_config = ["mydesktop"]     # ~/.config entries the distro provisions itself (start unticked)
managed_label = "managed by MyDistro"
reinstall = [".mytoolchain"]       # extra $HOME dirs better reinstalled than copied
extra_system_re = "^(mydistro-)"   # extra packages never carried across (simple regex)
```

The config file is size-capped and strictly validated; regexes are restricted (no backreferences or lookarounds, no nested
repetition).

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
- Package names are validated per package manager and always passed after `--`; non-repository (e.g. AUR) packages are never preselected.
  OS identification text from the old laptop is parsed defensively, and the config file is validated like any other input.
- Everything shown on screen is sanitised (no terminal escape / markup injection).
- Executable config that could run code later (`~/.ssh/config`, `authorized_keys`, `rc`, `gpg-agent.conf`, password-store hooks…)
  is **not** copied in place, and is listed in the notes for manual review.
- Output sizes from the remote are bounded, so a hostile or huge remote can't exhaust memory.

What it can't protect against: a malicious *rsync sender protocol* implementation, and anything you choose to run from the copied files.

## Scope and limits

- **Packages are matched by name.** The package step only offers packages that exist, under the same name, in the new system's
  repositories; system/base packages (kernel, bootloader, init, firmware, distro metapackages) are skipped. Across distribution
  families many names differ, so expect to install some things by hand.
- Packages from outside the official repositories (for example the AUR on Arch-family systems) are never preselected.
- Services are **listed, not ported**: translate them to the new system's init by hand (the notes tell you which).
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
