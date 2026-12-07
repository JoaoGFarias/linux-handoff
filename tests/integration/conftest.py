"""Fixtures for the cross-distro migration tests (run by scripts/migration_matrix.sh).

Everything here is skipped unless LINUX_HANDOFF_INTEGRATION=1, so a plain `pytest` run is unaffected.
The harness provides: LINUX_HANDOFF_SOURCE_HOST / _USER / _KEY (and optionally _PORT), LINUX_HANDOFF_KNOWN_HOSTS
(a known_hosts file OUTSIDE $HOME, because tests/conftest.py redirects HOME per test), and the *_DISTRO / SIMULATED
labels. The `conn` fixture installs that file at conn.known_hosts_path() after the redirect.
"""
from __future__ import annotations

import asyncio
import os
import shutil

import pytest

from linux_handoff.conn import Conn, ConnError, known_hosts_path

ENABLED = os.environ.get("LINUX_HANDOFF_INTEGRATION") == "1"
skip_unless_integration = pytest.mark.skipif(
    not ENABLED, reason="set LINUX_HANDOFF_INTEGRATION=1 (see docs/TESTING.md, scripts/migration_matrix.sh)")

SOURCE_HOME = "/home/alice"


def _env(name: str, default: str | None = None) -> str:
    v = os.environ.get(f"LINUX_HANDOFF_{name}", default)
    if v is None:
        pytest.skip(f"LINUX_HANDOFF_{name} not set")
    return v


@pytest.fixture
def labels():
    return {k: os.environ.get(f"LINUX_HANDOFF_{k}", "") for k in ("SOURCE_DISTRO", "TARGET_DISTRO", "SIMULATED")}


@pytest.fixture
async def conn():
    kh = _env("KNOWN_HOSTS")
    dest = known_hosts_path()               # evaluated now: HOME is already the per-test fake home
    os.makedirs(os.path.dirname(dest), mode=0o700, exist_ok=True)
    shutil.copyfile(kh, dest)
    os.chmod(dest, 0o600)
    c = Conn(host=_env("SOURCE_HOST"), user=_env("SOURCE_USER", "alice"), port=int(_env("SOURCE_PORT", "22")),
             extra_ssh_opts=["-i", _env("SOURCE_KEY"), "-o", "IdentitiesOnly=yes"])
    err = None
    for _ in range(15):                    # sshd in the source container may still be starting
        try:
            await c.connect()
            break
        except ConnError as e:
            err = e
            await asyncio.sleep(1)
    else:
        pytest.fail(f"cannot connect to the source container: {err}")
    try:
        yield c
    finally:
        await c.close()
