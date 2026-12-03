# Verification matrix (snippet for the README)

Status vocabulary is defined in [TESTING.md](TESTING.md). Nothing here is "CI-verified" yet: the first GitHub runs
of the migration matrix failed on every combo (the per-test HOME redirect in `tests/conftest.py` hid the harness's
`~/.ssh/known_hosts`: "Host key verification failed"); that is fixed (known_hosts is now installed by the `conn`
fixture) and re-verified locally below, but not yet re-run on GitHub. All runs below were made on 2026-12-03 with rootless
**podman** (docker was installed but the daemon socket was not accessible to this user) on an Omarchy host.
"Run" means `scripts/migration_matrix.sh <source> <target>`: re-run after the fix with the full `tests/` conftest in place: 10 integration tests (6 transfer + 4 scan); all
passed (9 passed + 1 skipped for same-family pairs such as artix->arch and arch->debian). The transfer tests cover
real ssh+rsync, hostile names, symlink escape, `--ignore-existing` and resume; the scan tests run the real
`inventory.scan` against the source: os-release ID, source profile, explicit package list equal to the seeded
`expected-packages.txt` (read by the right backend), cross-family note. Target-side package mapping is not tested.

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
| opensuse/leap:15.6 (via `docker run`, not a `container:` job) | manually verified (subset) | local podman, all but the two bounds tests: one failure, `test_selection_ui::test_full_flow_through_scan` (selection state differs on that run; not distro specific, outside the scope of this change) |
| opensuse/tumbleweed | dropped from CI, untested/flaky | no `sh` for GitHub `container:` jobs ("exec: sh: executable file not found", exit 127) and package mirrors 404 on stale indexes. Leap 16.1 was also tried locally: repo dependency skew (crypto-policies) broke `openssh-clients` installation |
| archlinux, ubuntu:24.04, void | untested | bootstrap scripts written; arch/ubuntu bases only exercised as migration containers |
