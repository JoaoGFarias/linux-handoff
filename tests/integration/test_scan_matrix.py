"""TODO (placeholders): distro-aware scanning assertions, to be filled in once the library API for it exists.

The source containers (docker/source) already provide the ground truth these tests will need:
  /etc/os-release                   real for every distro; for 'artix' it is an Arch image rewritten to ID=artix
                                    (ARTIX_MIGRATE_SIMULATED=artix) -- NOT a real Artix system
  /opt/fixture/expected-packages.txt  the explicitly-installed package names from the distro's own package DB
                                    (pacman -Qqe, apt-mark showmanual, rpm -qa, /etc/apk/world, xbps-query -m)
Env: ARTIX_MIGRATE_SOURCE_DISTRO / ARTIX_MIGRATE_TARGET_DISTRO name the pair under test.
"""
from __future__ import annotations

import pytest

from .conftest import skip_unless_integration

pytestmark = skip_unless_integration

TODO = "TODO: distro-aware scan API not implemented yet (see docs/TESTING.md)"


@pytest.mark.skip(reason=TODO)
async def test_os_release_detected(conn, labels):
    """Read /etc/os-release over the Conn; the detected id must equal labels['SOURCE_DISTRO'] (artix is simulated)."""


@pytest.mark.skip(reason=TODO)
async def test_source_profile_resolved(conn, labels):
    """The profile resolved from os-release (ID / ID_LIKE) must be the one for the source distro; unknown -> generic."""


@pytest.mark.skip(reason=TODO)
async def test_package_list_read_by_right_backend(conn, labels):
    """The package-manager backend chosen for the source (pacman/apt/dnf/zypper/apk/xbps) must return exactly the
    names in /opt/fixture/expected-packages.txt."""


@pytest.mark.skip(reason=TODO)
async def test_cross_family_package_mapping_reported(conn, labels):
    """For source family != target family, packages without a known equivalent are reported, never guessed."""


@pytest.mark.skip(reason=TODO)
async def test_target_profile_install_commands(labels):
    """The target profile yields the right install command (pacman -S / apt install / dnf install ...) as a dry-run."""
