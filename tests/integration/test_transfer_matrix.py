"""Real ssh + rsync from a seeded SOURCE container to this (target) machine. Uses only APIs that exist today:
Conn.connect/run/records and Conn.rsync_argv.

Seed layout (docker/source/seed.sh): every regular file under /home/alice contains its own relative path as
content, except Videos/big.log (seq 1 600000). Hostile names: -rf, --delete, '$(touch pwned)', '*', names with
newline/tab, ..hidden..; symlinks: Documents/latest (safe, relative), link-abs and Documents/link-up (escaping).
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import signal
import subprocess
import time

import pytest

from tests.helpers import run_guarded

from .conftest import SOURCE_HOME, skip_unless_integration

pytestmark = skip_unless_integration

HOSTILE = ["-rf", "--delete", "$(touch pwned)", "*", "'; touch pwned2; '", "..hidden..", "line\nbreak.txt",
           "tab\there.txt"]
BIG = "Videos/big.log"
BIG_SHA = hashlib.sha256("".join(f"{i}\n" for i in range(1, 600001)).encode()).hexdigest()


def sync_argv(conn, dest, *, ignore_existing=False, extra=()):
    argv = conn.rsync_argv(SOURCE_HOME, str(dest), excludes=[], ignore_existing=ignore_existing, is_dir=True)
    i = argv.index("--")
    return argv[:i] + list(extra) + argv[i:]


def tree(root):
    out = {}
    for d, dirs, files in os.walk(root):
        for n in dirs + files:
            p = os.path.join(d, n)
            out[os.path.relpath(p, root)] = p
    return out


async def source_files(conn, kind="f"):
    return sorted([r async for r in conn.records(f"cd {SOURCE_HOME} && find . -type {kind} -print0")])


def run_rsync(argv, timeout=120):
    r = run_guarded(argv, timeout=timeout)
    assert r.returncode == 0, r.stderr
    return r


async def test_connect_and_run(conn, labels):
    rc, out = await conn.run("echo hi; id -un")
    assert rc == 0 and out.split() == ["hi", "alice"]
    rc, out = await conn.run("cat /etc/os-release")
    assert rc == 0 and "ID=" in out
    if labels["SIMULATED"] == "artix":
        assert "ID=artix" in out


async def test_records_preserve_hostile_names(conn):
    names = await source_files(conn)
    for h in HOSTILE:
        assert "./" + h in names, h


async def test_full_sync_files_arrive_intact(conn, tmp_path):
    dest = tmp_path / "dest"
    dest.mkdir()
    run_rsync(sync_argv(conn, dest))
    for rel in await source_files(conn):
        rel = rel[2:]
        p = dest / rel
        if rel in ("link-abs", "Documents/link-up", "Documents/latest"):
            continue
        assert p.is_file() and not p.is_symlink(), rel
        if rel != BIG:
            assert p.read_text() == rel, rel
    assert hashlib.sha256((dest / BIG).read_bytes()).hexdigest() == BIG_SHA


async def test_hostile_names_do_not_escape_or_execute(conn, tmp_path, monkeypatch):
    dest = tmp_path / "jail" / "dest"
    dest.mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    run_rsync(sync_argv(conn, dest))
    for h in HOSTILE:
        assert (dest / h).read_text() == h
        assert (dest / h).is_file()
    # nothing was written next to the destination, in the cwd, or executed via the shell
    assert os.listdir(tmp_path) == ["jail"]
    assert os.listdir(tmp_path / "jail") == ["dest"]
    assert not (dest / "pwned").exists() and not (dest / "pwned2").exists()
    # escaping symlinks are dropped (--safe-links); the safe relative one survives as a symlink
    assert not os.path.lexists(dest / "link-abs") and not os.path.lexists(dest / "Documents/link-up")
    assert os.readlink(dest / "Documents/latest") == "notes.txt"
    # no symlink in the result points outside the destination
    for p in tree(dest).values():
        if os.path.islink(p):
            assert os.path.realpath(p).startswith(str(dest.resolve()) + os.sep), p


async def test_ignore_existing_keeps_local_copy(conn, tmp_path):
    dest = tmp_path / "dest"
    (dest / "Documents").mkdir(parents=True)
    (dest / "Documents/notes.txt").write_text("LOCAL EDIT")
    run_rsync(sync_argv(conn, dest, ignore_existing=True))
    assert (dest / "Documents/notes.txt").read_text() == "LOCAL EDIT"
    assert (dest / "Documents/report.md").read_text() == "Documents/report.md"      # new files still arrive
    # control: without --ignore-existing the local edit is overwritten (proves the assertion above is meaningful)
    run_rsync(sync_argv(conn, dest, ignore_existing=False))
    assert (dest / "Documents/notes.txt").read_text() == "Documents/notes.txt"


async def test_resume_after_interrupt(conn, tmp_path):
    dest = tmp_path / "dest"
    dest.mkdir()
    argv = sync_argv(conn, dest, extra=["--bwlimit=400K"])      # ~10 s for the 3.9 MiB file: time to interrupt
    p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    try:
        end = time.monotonic() + 30
        while time.monotonic() < end:
            part = [q for q in tree(dest).values() if "big.log" in os.path.basename(q) and os.path.getsize(q) > 0]
            if part:
                break
            await asyncio.sleep(0.2)
        else:
            pytest.fail("transfer never started")
        os.killpg(p.pid, signal.SIGINT)
        p.wait(timeout=30)
    finally:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        p.wait()
    assert p.returncode != 0
    got = dest / BIG
    full = len(("".join(f"{i}\n" for i in range(1, 600001))).encode())
    assert not got.exists() or got.stat().st_size < full
    # resume: a normal run completes the file and its content is bit-identical
    run_rsync(sync_argv(conn, dest))
    assert hashlib.sha256(got.read_bytes()).hexdigest() == BIG_SHA
    leftovers = [n for n in tree(dest) if os.path.basename(n).startswith(".big.log")]
    assert leftovers == []
