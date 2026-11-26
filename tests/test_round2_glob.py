"""Item 1: remote rsync expands * ? [ even with -s; remote paths must be escaped."""
import os
import subprocess

import pytest

from tests.helpers import run_guarded

from artix_migrate.conn import Conn, escape_rsync_remote_path

NAMES = ["Photos [2020]", "Q?", "*", "back\\slash", "plain"]


@pytest.mark.parametrize("n", NAMES)
def test_argv_has_escaped_remote_path(n):
    c = Conn(host="h", user="u")
    a = c.rsync_argv(f"/home/u/{n}", "/d", excludes=[], ignore_existing=False, is_dir=True)
    src = a[-2]
    assert src == "u@h:" + escape_rsync_remote_path(f"/home/u/{n}") + "/"
    body = src[len("u@h:"):-1]
    for ch in "*?[":
        assert body.count(ch) == body.count("\\" + ch)


def test_local_not_escaped():
    a = Conn(local=True).rsync_argv("/x/Q?", "/d", excludes=[], ignore_existing=False, is_dir=False)
    assert a[-2] == "/x/Q?"


def test_real_rsync_copies_only_intended(tmp_path):
    """Fake -e shim runs the 'remote' rsync --server locally, so real wildcard semantics apply."""
    shim = tmp_path / "shim.sh"
    shim.write_text('#!/bin/sh\nwhile [ $# -gt 0 ] && [ "$1" != "rsync" ]; do shift; done\n[ $# -gt 0 ] || exit 99\nexec "$@"\n')
    shim.chmod(0o755)
    r = tmp_path / "r"
    for d, f in [("Photos [2020]", "a"), ("Photos 2", "OTHER"), ("Q?", "q"), ("Qx", "SECRET")]:
        (r / d).mkdir(parents=True)
        (r / d / f).write_text(f)
    c = Conn(host="h", user="u")
    for name, good in [("Photos [2020]", "a"), ("Q?", "q")]:
        dest = tmp_path / ("o" + str(abs(hash(name))))
        dest.mkdir()
        a = c.rsync_argv(str(r / name), str(dest), excludes=[], ignore_existing=False, is_dir=True)
        i = a.index("-e")
        a[i + 1] = str(shim)
        p = run_guarded(a, timeout=20)
        assert p.returncode == 0, p.stderr
        got = sorted(x.name for x in dest.rglob("*") if x.is_file())
        assert got == [good], (name, got)
