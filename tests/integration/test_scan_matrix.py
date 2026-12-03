"""Distro-aware scanning against the SOURCE container, using the real inventory.scan over a real ssh Conn.

Ground truth comes from the source image (docker/source/seed.sh):
  /etc/os-release                   real for every distro; for 'artix' it is an Arch image rewritten to ID=artix
                                    (ARTIX_MIGRATE_SIMULATED=artix) -- NOT a real Artix system
  /opt/fixture/expected-packages.txt  explicitly-installed names from the distro's own package DB
The local (target) side is pinned to a fake Arch host by tests/conftest.py, so these assertions are about how the
SOURCE is detected and read, deterministically, whatever distro the test runs in.
"""
from __future__ import annotations

import shlex

import pytest

from artix_migrate import inventory
from artix_migrate.distros import MAX_LIST

from .conftest import SOURCE_HOME, skip_unless_integration

pytestmark = skip_unless_integration

# source label -> expected profile id (labels not listed map to themselves)
_PROFILE = {"artix": "artix"}


@pytest.fixture
async def inv(conn):
    # Package managers run as alice (dnf5 logs, caches) create files in the seeded home; the transfer tests
    # assert the home contains only seeded files, so remove whatever the scan added.
    find = f"cd {SOURCE_HOME} && find . -mindepth 1 -print0"
    before = {r async for r in conn.records(find)}
    try:
        yield await inventory.scan(conn, lambda *a, **k: None)
    finally:
        after = [r async for r in conn.records(find)]
        for r in sorted(set(after) - before, key=len, reverse=True):
            await conn.run(f"rm -rf -- {shlex.quote(SOURCE_HOME + '/' + r[2:])}")


async def _expected(conn):
    rc, out = await conn.run("cat /opt/fixture/expected-packages.txt")
    assert rc == 0
    names = out.split()
    assert names, "seeded expected-packages.txt is empty"
    return names


async def test_os_release_detected(conn, labels):
    _, out = await conn.run("cat /etc/os-release")
    from artix_migrate.distros import parse_os_release
    info = parse_os_release(out)
    want = labels["SOURCE_DISTRO"]
    if labels["SIMULATED"] == "artix":
        assert info.get("ID") == "artix"
    else:
        assert info.get("ID") == want, info


async def test_source_profile_resolved(inv, labels):
    assert inv.source.id == _PROFILE.get(labels["SOURCE_DISTRO"], labels["SOURCE_DISTRO"])


async def test_package_list_read_by_right_backend(conn, inv):
    expected = await _expected(conn)
    sb, tb = inv.source.backend, inv.target.backend
    assert sb is not None
    want = [n for n in expected if sb.valid_name(n) or tb.valid_name(n)]
    got = inv.explicit_raw
    assert {"jq", "tree"} <= set(got) or len(want) > MAX_LIST
    if len(want) <= MAX_LIST:
        assert sorted(got) == sorted(want)
    else:
        assert set(got) <= set(want)


async def test_cross_family_package_mapping_reported(inv):
    if inv.source.family == inv.target.family:
        pytest.skip("same family: no cross-distro note expected")
    assert "cross-distro" in inv.pkg_note
