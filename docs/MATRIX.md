# Verification matrix (snippet for the README)

Status vocabulary is defined in [TESTING.md](TESTING.md). Nothing here is "CI-verified" yet: the workflows were
validated with `actionlint` but have not run on GitHub. All runs below were made on 2026-12-03 with rootless
**podman** (docker was installed but the daemon socket was not accessible to this user) on an Omarchy host.
"Run" means `scripts/migration_matrix.sh <source> <target>`: 6 integration tests passed, 5 distro-aware scan
placeholders skipped (`tests/integration/test_scan_matrix.py`, not implemented yet). The transfer tests cover
real ssh+rsync, hostile names, symlink escape, `--ignore-existing` and resume; they do **not** yet cover distro
detection or package-list reading.

## README table rows

| Source | Target | Status | How | Date |
|---|---|---|---|---|
| Artix | Arch | simulated | `migration_matrix.sh artix arch`: source is an Arch image rewritten to `ID=artix` with OpenRC-style markers, not real Artix | 2026-12-03 |
| Debian | Arch | manually verified (container) | `migration_matrix.sh debian arch`, local podman | 2026-12-03 |
| Arch | Debian | manually verified (container) | `migration_matrix.sh arch debian`, local podman | 2026-12-03 |
| Fedora | Debian | manually verified (container) | `migration_matrix.sh fedora debian`, local podman | 2026-12-03 |
| Alpine | Fedora | manually verified (container) | `migration_matrix.sh alpine fedora`, local podman | 2026-12-03 |
| Ubuntu | Ubuntu | manually verified (container) | `migration_matrix.sh ubuntu ubuntu`, local podman | 2026-12-03 |
| Debian | Debian | manually verified (container) | `migration_matrix.sh debian debian`, local podman | 2026-12-03 |
| any other pair (openSUSE, Void, Mint, Pop, Manjaro, ...) | any | untested | profile data only | n/a |

Real Artix, real machines/VMs and desktop-level config were not exercised by any of these runs.

## Distro-container suite (unit tests inside the distro)

| Distro image | Status | Result (2026-12-03, local podman) |
|---|---|---|
| debian:stable | manually verified | full suite: 756 passed, 8 skipped, **2 failed** (`test_round2_bounds::test_run_output_capped`, `::test_records_aborts_on_oversized_record`: time out in any container run, pass on the host); a later partial run also showed `test_inventory::test_scan_no_option_pkgs` failing (it assumes a pacman host) |
| alpine:latest | manually verified (subset) | all but the two bounds tests: 891 passed, **2 failed** (`test_scan_no_option_pkgs`, `test_selection_ui::test_full_flow_through_scan`: assume an Arch-family local machine) |
| fedora:latest | manually verified (subset) | same two failures; keepalive tests initially failed (root locked in the image) and pass after the bootstrap fix (`test_keepalive.py` + `test_conn.py`: 51 passed) |
| archlinux, ubuntu:24.04, opensuse/tumbleweed, void | untested | bootstrap scripts written; arch/ubuntu bases only exercised as migration containers |
