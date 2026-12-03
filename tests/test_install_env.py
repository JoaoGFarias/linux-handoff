"""Installer subprocesses must not inherit our own virtualenv."""
from __future__ import annotations

import os

from artix_migrate.screens import transfer as T

VENV = "/home/u/Work/tool/.venv"


def env(**kw):
    base = {"PATH": f"{VENV}/bin:/usr/local/bin:/usr/bin:/bin", "VIRTUAL_ENV": VENV,
            "VIRTUAL_ENV_PROMPT": "tool", "UV_PROJECT_ENVIRONMENT": VENV, "UV_CACHE_DIR": "/c",
            "PYTHONHOME": "/x", "PYTHONPATH": "/y", "PYTHONSAFEPATH": "1",
            "TERM": "xterm", "LANG": "C.UTF-8", "HOME": "/home/u", "DISPLAY": ":0",
            "WAYLAND_DISPLAY": "wayland-1", "SUDO_USER": "u", "XDG_RUNTIME_DIR": "/run/user/1000"}
    base.update(kw)
    return base


def test_venv_dropped_rest_kept():
    r = T.installer_env(env(), VENV, "/usr", f"{VENV}/bin/python")
    assert r["PATH"] == "/usr/local/bin:/usr/bin:/bin"
    for k in ("VIRTUAL_ENV", "VIRTUAL_ENV_PROMPT", "UV_PROJECT_ENVIRONMENT", "UV_CACHE_DIR",
              "PYTHONHOME", "PYTHONPATH", "PYTHONSAFEPATH"):
        assert k not in r
    for k in ("TERM", "LANG", "HOME", "DISPLAY", "WAYLAND_DISPLAY", "SUDO_USER", "XDG_RUNTIME_DIR"):
        assert r[k] == env()[k]


def test_other_dotvenv_and_order():
    e = env(PATH="/usr/bin:/other/.venv/bin:" + VENV + "/bin/:/opt/bin::/bin")
    r = T.installer_env(e, "/usr", "/usr", "/usr/bin/python")
    assert r["PATH"] == "/usr/bin:/opt/bin::/bin"


def test_not_in_venv_keeps_path_and_input_untouched():
    e = {"PATH": "/usr/bin:/bin", "HOME": "/h"}
    before = dict(e)
    assert T.installer_env(e, "/usr", "/usr", "/usr/bin/python") == before
    assert e == before


def test_executable_dir_in_venv_removed(tmp_path):
    v = tmp_path / "v"
    (v / "bin").mkdir(parents=True)
    (v / "pyvenv.cfg").write_text("")
    r = T.installer_env({"PATH": f"{v}/bin:/usr/bin"}, "/usr", "/usr", f"{v}/bin/python")
    assert r["PATH"] == "/usr/bin"


def test_conda_ours_dropped_foreign_kept():
    r = T.installer_env({"PATH": "/c/bin:/usr/bin", "CONDA_PREFIX": "/c", "CONDA_SHLVL": "1"}, "/c", "/c", "/c/bin/python")
    assert r["PATH"] == "/usr/bin" and not any(k.startswith("CONDA_") for k in r)
    r = T.installer_env({"PATH": "/c/bin:/usr/bin", "CONDA_PREFIX": "/c"}, "/usr", "/usr", "/usr/bin/python")
    assert r["CONDA_PREFIX"] == "/c" and r["PATH"] == "/c/bin:/usr/bin"


def test_run_tee_passes_sanitized_env(monkeypatch):
    import sys
    vbin = os.path.join(sys.prefix, "bin")
    monkeypatch.setenv("PATH", vbin + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"))
    monkeypatch.setenv("VIRTUAL_ENV", sys.prefix)
    monkeypatch.setenv("UV_X", "1")
    monkeypatch.setenv("PYTHONPATH", "/zzz")
    monkeypatch.setenv("KEEPME", "yes")
    before = dict(os.environ)
    rc, out = T._run_tee(["sh", "-c", "echo P=$PATH; echo V=[$VIRTUAL_ENV] U=[$UV_X] PP=[$PYTHONPATH] K=$KEEPME"], None)
    assert rc == 0
    txt = out.decode()
    assert "V=[] U=[] PP=[] K=yes" in txt
    path = [l for l in txt.splitlines() if l.startswith("P=")][0][2:].strip().split(":")
    if sys.prefix != sys.base_prefix:
        assert vbin not in path
    assert dict(os.environ) == before      # parent environment restored
