"""Isolate every test from the real user's home and XDG dirs (tests used to write into
~/.config/artix-migrate/selection.json, ~/old-laptop, ...)."""
from __future__ import annotations

import pytest

from artix_migrate import theme


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path_factory, monkeypatch):
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    for var, sub in (("XDG_CONFIG_HOME", ".config"), ("XDG_STATE_HOME", ".local/state"),
                     ("XDG_DATA_HOME", ".local/share"), ("XDG_CACHE_HOME", ".cache")):
        monkeypatch.setenv(var, str(home / sub))
    # module-level constant computed at import time from the real HOME
    monkeypatch.setattr(theme, "PATH", str(home / ".local/state/omarchy/current/theme/colors.toml"))
    yield
