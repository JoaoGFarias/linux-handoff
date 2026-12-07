# Testing

Three layers, from fast and local to slow and realistic.

| Layer | What it proves | Command | CI workflow |
|---|---|---|---|
| Unit suite | logic, sanitising, security regressions, real ssh/rsync against a local sshd on 127.0.0.1 | `uv run pytest -q` | `ci.yml` (`test`, Python 3.13 and 3.14) |
| No-egress | the suite passes with no network at all | `unshare -rn sh -c 'ip link set lo up && uv run pytest -q'` | `ci.yml` (`no-egress`) |
| Licenses | runtime dependencies are permissive | `uv run python scripts/check_licenses.py` | `ci.yml` (`licenses`) |
| Distro containers | the tool's real dependencies (OpenSSH, rsync >= 3.2.5, Python) behave on each distro: the unit suite is run inside the container | `scripts/run_unit_in_container.sh <image> <family>` | `distro-matrix.yml` |
| Migration matrix | seeded SOURCE distro -> TARGET distro over real ssh + rsync, hostile names, dedup, resume | `scripts/migration_matrix.sh <source> <target>` | `migration-matrix.yml` |

## Unit suite

```sh
uv sync --locked && uv run pytest -q
```

Needs `sshd`, `ssh`, `rsync >= 3.2.5`. Some tests start a private sshd from `/usr/bin/sshd` and skip when it is
absent; on distros that install it in `/usr/sbin` (Fedora, Alpine, openSUSE, Void, Arch) the bootstrap scripts link it.
The lint job is intentionally absent: the code does not pass `ruff check` with default rules yet.

## Distro-container suite

```sh
ENGINE=podman scripts/run_unit_in_container.sh debian:stable debian     # ENGINE defaults to docker
```

`<family>` selects `scripts/bootstrap/<family>.sh` (arch, debian, fedora, opensuse, alpine, void), which installs
OpenSSH server+client, rsync, python3, git, curl and uv. CI runs the same scripts inside the container images listed
in `.github/workflows/distro-matrix.yml` (most as a GitHub `container:` job; openSUSE Leap 15.6 via a plain
`docker run` of this same script, because `opensuse/tumbleweed` has no `sh` for `container:` jobs and its mirrors
404 on stale indexes, and Leap 16.x repos were internally inconsistent when tried). You can also run a bootstrap script by hand on a real machine or VM
(as root): `sh scripts/bootstrap/fedora.sh`.

## Migration matrix (any source/target pair)

```sh
scripts/migration_matrix.sh debian arch     # one pair
scripts/migration_matrix.sh --all           # every pair in docker/matrix.txt
CLEAN_IMAGES=1 scripts/migration_matrix.sh fedora alpine
```

Needs docker or podman (`ENGINE=podman` to force). Names come from `docker/distros.conf`: arch, artix, debian,
ubuntu, fedora, opensuse, alpine, void. What happens:

1. Build `docker/source/Dockerfile` for the source (sshd + rsync + user `alice` + a seeded home with realistic
   files, a large file, hostile names and escaping symlinks + the distro's own package database; the explicitly
   installed package names are saved to `/opt/fixture/expected-packages.txt`).
2. Build `docker/target/Dockerfile` for the target (client side: ssh, rsync, python, uv).
3. Start the source on a private network, then run `pytest tests/integration` inside the target container with
   `LINUX_HANDOFF_INTEGRATION=1` and the connection details in `LINUX_HANDOFF_SOURCE_*` environment variables.
   Without that variable the integration tests are skipped, so a normal `pytest` run is unaffected.
4. Remove the container, network and temp files (images are kept for reuse unless `CLEAN_IMAGES=1`).

`tests/integration/test_transfer_matrix.py` (`Conn.connect/run/records`, `Conn.rsync_argv`): files arrive intact,
hostile names neither escape the destination nor get executed, escaping symlinks are dropped, `--ignore-existing`
keeps local edits, and an interrupted transfer resumes. `tests/integration/test_scan_matrix.py` runs the real
`inventory.scan` against the source container: os-release ID, resolved source profile (artix is simulated), the
explicit package list read by the source's own backend equals `/opt/fixture/expected-packages.txt`, and the
cross-family note is present when the families differ (skipped for same-family pairs). The local (target) side is
pinned to a fake Arch host by `tests/conftest.py`, so scan assertions are about the source only.

`tests/conftest.py` redirects HOME/XDG_* per test, so the harness cannot rely on `~/.ssh/known_hosts`: it passes
`LINUX_HANDOFF_KNOWN_HOSTS` (a file outside HOME) and the `conn` fixture installs it at `conn.known_hosts_path()`.

Artix: there is no official Artix container image, so `artix` is **simulated**: an Arch image whose `os-release`
says `ID=artix` plus OpenRC-style markers. It exercises the code paths, not a real Artix/OpenRC system, and must
always be labelled "simulated".

### Adding a combination to CI

* New pair of existing distros: add one line `source target` to `docker/matrix.txt`. Nothing else.
* New distro: add a line to `docker/distros.conf` (name, image, bootstrap family, `-` or the name to simulate), add
  `scripts/bootstrap/<family>.sh` if its package manager is new, extend `seed.sh` (extra packages and the
  expected-package command), add the image to `.github/workflows/distro-matrix.yml`, then add pairs.
* Add the result to `docs/MATRIX.md` only after CI (or you) actually ran it.

## A combination that is not in the matrix

Containers cannot cover everything (init systems, real package DBs of an old install, desktop config). To test a
pair by hand on real machines or VMs, run the tool in dry-run mode on the target:

```sh
uv run linux-handoff --source-os <id> --target-os <id> --dry-run
```

`--source-os` / `--target-os` (an id from `distros.py`, e.g. `debian`, `fedora`, `void`; default is auto-detect) and
`--dry-run` are the intended interface and are being added by another change; check `linux-handoff --help` for what
your checkout supports. Record the outcome as "manually verified" in `docs/MATRIX.md` with the date and what you did.

## What "tested" means in the README table

| Status | Meaning |
|---|---|
| CI-verified | the pair ran green in `migration-matrix.yml` on real container images (and the target distro in `distro-matrix.yml`) |
| manually verified | a person (or agent) ran it themselves, locally, and recorded date and how: a real migration or dry run on real machines/VMs, or the migration harness in local containers (say which) |
| simulated | exercised with a stand-in (e.g. Arch image dressed as Artix) |
| untested | supported by the profile data, never run |

Columns: source, target, status, how, date. Never promote a status without having run it.
