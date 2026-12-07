"""Session-wide isolation: no test may read or write the real user's home, XDG dirs or ssh state.

HOME and every XDG_* variable point at a fresh per-test temp dir *before* any code runs, and
import-time constants computed from the real home (theme.PATH) are re-pointed. The local OS is
pinned to a fake Arch host by `fake_local_arch` (opt out with the `real_local_os` marker) so
results never depend on the machine/CI container the suite runs on.
"""
from __future__ import annotations

import os
import shutil
import tempfile

import pytest

_REAL_HOME = os.path.expanduser("~")
# Redirect at import time too (collection / module-level code runs before any fixture).
_BOOT = tempfile.mkdtemp(prefix="am-test-boot-")
os.environ["HOME"] = _BOOT
for _v in ("XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
    os.environ[_v] = os.path.join(_BOOT, _v.lower())
os.environ.pop("XDG_RUNTIME_DIR", None)   # conn falls back to the default temp dir


def pytest_unconfigure(config):
    shutil.rmtree(_BOOT, ignore_errors=True)


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path_factory, monkeypatch):
    # outside the test's own tmp_path so tests that build tmp_path/'home' etc. never collide
    home = tmp_path_factory.mktemp("fakehome")
    monkeypatch.setenv("HOME", str(home))
    for v, d in (("XDG_CONFIG_HOME", ".config"), ("XDG_STATE_HOME", ".local/state"),
                 ("XDG_DATA_HOME", ".local/share"), ("XDG_CACHE_HOME", ".cache")):
        monkeypatch.setenv(v, str(home / d))
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    from linux_handoff import theme
    monkeypatch.setattr(theme, "PATH", str(home / ".local/state/omarchy/current/theme/colors.toml"))
    assert os.path.expanduser("~") == str(home)
    yield home


@pytest.fixture(autouse=True)
def fake_local_arch(request, monkeypatch):
    """Pin the *local* machine to a plain Arch-family host with pacman (independent of the real host)."""
    if request.node.get_closest_marker("real_local_os"):
        return
    from linux_handoff import inventory
    monkeypatch.setattr(inventory, "_local_os_release", lambda: 'ID=arch\nID_LIKE=""\n')
    monkeypatch.setattr(inventory, "_local_cmds", lambda: {"pacman", "paru", "yay"})
    monkeypatch.setattr(inventory, "_local_omarchy", lambda: False)


@pytest.fixture(autouse=True)
def _no_real_local_pkg_queries(request, monkeypatch):
    """Never run the real pacman -Si/-Qi on the host; test_inventory_conflicts tests _local_argv itself."""
    if request.node.module.__name__.endswith("test_inventory_conflicts"):
        return
    from linux_handoff import inventory

    async def none(*a, **k):
        return None
    monkeypatch.setattr(inventory, "_local_argv", none, raising=False)


@pytest.fixture(autouse=True)
def _no_real_installs(monkeypatch):
    """Safety net: no test may ever spawn a real package-manager/sudo on a pty."""
    import pty
    real = pty.spawn

    def guard(argv, *a, **k):
        if os.path.basename(argv[0]) in {"sudo", "pacman", "yay", "paru", "apt", "apt-get", "dnf",
                                         "zypper", "apk", "xbps-install"}:
            raise AssertionError(f"test tried to run a real installer: {argv!r}")
        return real(argv, *a, **k)
    monkeypatch.setattr(pty, "spawn", guard)


def pytest_configure(config):
    config.addinivalue_line("markers", "real_local_os: do not pin the local OS (test probes the real host)")
