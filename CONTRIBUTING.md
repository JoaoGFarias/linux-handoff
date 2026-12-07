# Contributing

Thanks for helping. This tool moves a person's home directory over SSH, so changes are held to a high bar:
every behaviour change starts with a failing test.

## Workflow (TDD)

1. Write a failing test in `tests/` (new files for new areas; keep existing tests green).
2. Make it pass with the smallest change in `src/linux_handoff/`.
3. Run the whole suite, then open a pull request.

Data coming from the old laptop (file names, package names, `os-release`, command output) is untrusted. Parse
and validate it; never interpolate it into a shell command. See `SECURITY.md`.

## Running tests

```sh
uv sync                    # Python >= 3.13
uv run pytest -q           # unit suite (uses a throw-away sshd on 127.0.0.1)
```

Cross-distro and container runs are described in [`docs/TESTING.md`](docs/TESTING.md):

```sh
scripts/migration_matrix.sh debian arch      # source -> target, needs docker or podman
uv run python scripts/check_licenses.py      # runtime dependency licenses must be permissive
```

## Adding a distro profile

Profiles (OS id, `ID_LIKE` matching, package-manager backend, which `~/.config` entries the distro provisions
itself) live in `src/linux_handoff/distros.py`; read its module docstring first.

* **Without touching code:** describe the profile in `~/.config/linux-handoff/config.toml`
  (`$XDG_CONFIG_HOME` is honoured). The accepted keys are defined by `load_config` / `resolve_profiles` in
  `distros.py`; the file is capped at 64 KiB and validated.
* **In code:** add an `OSProfile` next to the existing ones, reuse an existing `PkgBackend` (pacman, apt, dnf,
  zypper, apk, xbps) or add a backend with a strict `name_re`, and cover it in `tests/test_distros.py`.

Then add a container to the test matrix (`docker/distros.conf`, `scripts/bootstrap/<family>.sh`) as explained in
`docs/TESTING.md`, and update the status table in `docs/MATRIX.md` honestly: a combination is only "CI-verified"
if CI actually ran it.

## Style

Small, readable, no new runtime dependencies without discussion. New workflows may only use `actions/checkout`,
`astral-sh/setup-uv` and `actions/setup-python`, and must not send data to third-party services.

## Releasing

Pushing a `vX.Y.Z` tag runs `.github/workflows/publish.yml`, which tests it and uploads it to
[PyPI](https://pypi.org/project/linux-handoff/) (the one exception to the rule above). A version cannot be uploaded
twice, so tag only a state whose CI is already green, with the same version in `pyproject.toml`.
