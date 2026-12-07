# Changelog

Versions follow [SemVer](https://semver.org/). Each tag is a tested state you can roll back to.

## 0.5.0

### Added
- `linux-handoff prepare-source`, run on the old laptop: starts a temporary SSH server that Ctrl-C removes, after
  checking for `sshd`/`rsync` and offering to install them. It shows the address and host-key fingerprint to use.
- The same as a plain POSIX `sh` script for old laptops without Python (`prepare-source --write PATH` saves a copy).

## 0.4.0

### Changed
- Renamed from `artix-migrate` to `linux-handoff`: it works across Linux distributions, not just Artix. The command,
  Python package (`linux_handoff`), config directory (`~/.config/linux-handoff/`) and test environment variables
  (`LINUX_HANDOFF_*`) all follow the new name. Move `~/.config/artix-migrate/` to `~/.config/linux-handoff/` to keep a
  saved selection or config.
- Published on PyPI: `uv tool install linux-handoff` or `pipx install linux-handoff`.

## 0.3.0

### Added
- Filter on every Choose tab (Folders, Dotfiles, Config, App data, Secrets, Packages, Git): press `/`, type to
  filter live, `Esc` clears. The `a`/`n`/`i` keys act on the visible matches only, `r` resets everything and clears
  the filters. Ticks live in a model, so items hidden by a filter keep their state and are still reviewed and
  saved. Very long lists draw the first 2,000 matches; bulk keys still apply to all matches.
- Conflict warning above the Packages list, plus a `⚠N` badge on the tab, counting packages left out because they
  conflict with what is installed here. Both update live as you tick.

## 0.2.0

### Added
- Works with any Linux, not just Artix to Arch/Omarchy. OS profiles and package-manager backends for
  pacman, apt, dnf, zypper, apk and xbps, plus a files-only `generic` profile for any other system.
- Source and target OS are detected automatically and can be set with `--source-os`, `--target-os`, the
  `config.toml` file (`--config`), or the two selectors on the Connect screen. `--list-os` lists the profiles.
  Custom profiles can be added in `config.toml` without code changes.
- Repo packages that would conflict with what is already installed (for example `pulseaudio-*` against
  `pipewire-pulse`) are detected during the scan, left unticked and shown with a note.
- The Install step logs its output, reports which packages failed and why, never removes installed
  packages (`pacman --noconfirm`), and isolates failures so one bad package no longer blocks the rest.
- GitHub Actions: unit tests on Python 3.13 and 3.14, a no-network run, a licence check, the unit suite
  inside distro containers, and a source-to-target migration matrix.

### Fixed
- A hostile or flooding old laptop could hang the tool: commands that spawned child processes were only
  killed at the top level, leaving the pipe open. Whole process groups are now killed and reaped.
- The saved selection silently failed to restore when the source had no `hostname` binary.
- The Select screen could read its tabs before they were built, on slow machines.
- The installer ran with the tool's own virtualenv on `PATH`, breaking Python-based AUR builds.
- The test suite could overwrite the real `~/.config/artix-migrate/selection.json`; tests now run in an isolated home.

## 0.1.1
- Install robustness and test isolation (see the `v0.1.1` tag).

## 0.1.0
- First release: Artix to Arch/Omarchy migration over SSH.
