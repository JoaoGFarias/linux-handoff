# Changelog

## 0.1.1

### Fixed
- The Install step no longer leaks the tool's own virtualenv (`VIRTUAL_ENV`, `UV_*`, `PYTHON*`,
  `.venv/bin` in `PATH`) into installers, which made makepkg use the wrong python.
- pacman never removes installed packages on your behalf: `--noconfirm` is passed so a conflict
  prompt defaults to No and fails. yay gets `--answerclean/--answerdiff/--answeredit None`
  (no `--noconfirm`, PKGBUILDs are still reviewable).
- One bad package no longer aborts the rest: failures are attributed from the output (not found,
  conflicts, AUR build failures) and the remaining packages are retried; unattributable failures
  are isolated by bounded bisection (at most 40 extra runs).
- Install output is teed through a pty to `~/.local/state/artix-migrate/install-<UTC>.log`
  (0600, `XDG_STATE_HOME` honored). The Done screen and `MIGRATION_NOTES.md` list what was
  installed and which packages failed, with reasons.
- The test suite no longer writes into the real `~/.config/artix-migrate` or home directory.

## 0.1.0
- Initial release (Artix to Arch migration over SSH + rsync).
