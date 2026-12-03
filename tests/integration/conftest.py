"""Fixtures for the cross-distro migration tests (run by scripts/migration_matrix.sh).

Everything here is skipped unless ARTIX_MIGRATE_INTEGRATION=1, so a plain `pytest` run is unaffected.
The harness provides: ARTIX_MIGRATE_SOURCE_HOST / _USER / _KEY (and optionally _PORT), a known_hosts entry in
~/.ssh/known_hosts, and the *_DISTRO / SIMULATED labels.
"""
from __future__ import annotations

import asyncio
import os

import pytest

from artix_migrate.conn import Conn, ConnError

ENABLED = os.environ.get("ARTIX_MIGRATE_INTEGRATION") == "1"
skip_unless_integration = pytest.mark.skipif(
    not ENABLED, reason="set ARTIX_MIGRATE_INTEGRATION=1 (see docs/TESTING.md, scripts/migration_matrix.sh)")

SOURCE_HOME = "/home/alice"


def _env(name: str, default: str | None = None) -> str:
    v = os.environ.get(f"ARTIX_MIGRATE_{name}", default)
    if v is None:
        pytest.skip(f"ARTIX_MIGRATE_{name} not set")
    return v


@pytest.fixture
def labels():
    return {k: os.environ.get(f"ARTIX_MIGRATE_{k}", "") for k in ("SOURCE_DISTRO", "TARGET_DISTRO", "SIMULATED")}


@pytest.fixture
async def conn():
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
