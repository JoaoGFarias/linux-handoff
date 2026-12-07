import os
import stat

import pytest

from linux_handoff import inventory as I
from linux_handoff.conn import Conn


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    (h / ".config").mkdir(parents=True)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    pac = bindir / "pacman"
    pac.write_text('#!/bin/sh\ncase "$*" in\n*-Qqm*) printf -- "--overwrite=/usr/*\\n--noconfirm\\nyay-bin\\n";;\n'
                   '*-Qqe*) printf -- "--noconfirm\\n--overwrite=/usr/*\\nyay-bin\\nvim\\n";;\nesac\n')
    pac.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    monkeypatch.setenv("HOME", str(h))

    async def fake_local(cmd):
        return "vim\nyay-bin\n" if "Slq" in cmd else ""
    monkeypatch.setattr(I, "_local", fake_local)
    # The source is the *local* machine here (Conn(local=True)); pin its OS so the host distro never matters.
    real_scan = I.scan

    async def scan_arch(conn, report, **kw):
        kw.setdefault("source_os", "arch")
        kw.setdefault("target_os", "arch")
        return await real_scan(conn, report, **kw)
    monkeypatch.setattr(I, "scan", scan_arch)
    return h


async def run_scan(conn=None):
    return await I.scan(conn or Conn(local=True), lambda *a: None)


# ---- F1 ------------------------------------------------------------------
async def test_hostile_newline_name_does_not_forge_record(home):
    # '/' cannot occur in a real filename, so forge the record with '..' and a fake dotfile
    (home / "x\nT\t0\td\t..").write_text("x")
    (home / "y\nT\t0\tf\t.bashrc").write_text("x")
    (home / "Documents").mkdir()
    inv = await run_scan()
    names = [i.name for i in inv.items]
    assert ".." not in names and ".bashrc" not in names
    assert "Documents" in names
    for n in names:
        assert "/" not in n and ".." != n and not any(ord(c) < 32 or ord(c) == 127 for c in n)


async def test_control_char_names_dropped(home):
    (home / "a\x1b[31mred").write_text("x")
    (home / ".config" / "b\x07").write_text("x")
    (home / "ok").write_text("x")
    inv = await run_scan()
    assert [i.name for i in inv.items] == ["ok"]


async def test_symlinks_never_items(home):
    os.symlink("/etc", home / "etclink")
    os.symlink("/etc/passwd", home / "filelink")
    os.symlink("/etc", home / ".config" / "cfglink")
    (home / "real").mkdir()
    inv = await run_scan()
    names = {i.name for i in inv.items}
    assert names == {"real"}


class HostileConn(Conn):
    async def run(self, cmd, timeout=120):
        if cmd.startswith("printf"):
            return 0, "/home/u\nho\x1b]0;pwn\x07st\nDi\x1b[2Jstro\n6.\x1b1\nsystemd\n"
        return await super().run(cmd, timeout)


async def test_display_strings_cleaned(home):
    inv = await I.scan(HostileConn(local=True), lambda *a: None)
    for s in (inv.hostname, inv.distro, inv.kernel, inv.init):
        assert "\x1b" not in s and "\x07" not in s


class SvcConn(Conn):
    async def run(self, cmd, timeout=120):
        if cmd == I.SERVICES_SCRIPT:
            return 0, "## openrc\nsshd\x1b[31m\n"
        if cmd == I.GIT_SCRIPT:
            return 0, "/h/r\x1b]0;x\x07\t1\t0\t1\t0\n"
        return await super().run(cmd, timeout)


async def test_services_and_repo_paths_cleaned(home):
    inv = await I.scan(SvcConn(local=True), lambda *a: None)
    assert "\x1b" not in inv.services
    assert len(inv.repos) == 1 and "\x1b" not in inv.repos[0].path and "\x07" not in inv.repos[0].path


# ---- F3 ------------------------------------------------------------------
def test_classify_skips_option_like_names():
    pk, inst, skipped = I.classify_packages(
        ["--noconfirm", "--overwrite=/usr/*", "-Rns", "vim", "yay-bin"],
        ["--overwrite=/usr/*", "--noconfirm", "yay-bin"], {"vim"}, set())
    assert [(p.name, p.kind) for p in pk] == [("vim", "repo"), ("yay-bin", "aur")]
    assert all(not n.startswith("-") for p in pk for n in [p.name])
    assert inst == 0 and len(skipped) == 3


def test_classify_aur_default_unselected_and_installed():
    pk, inst, _ = I.classify_packages(["yay-bin", "vim", "git"], ["yay-bin"], {"vim", "git"}, {"git"})
    d = {p.name: p for p in pk}
    assert d["yay-bin"].selected is False and d["vim"].selected is True
    assert inst == 1


def test_classify_skipped_cleaned():
    _, _, skipped = I.classify_packages(["a\x1b[2Jb"], [], set(), set())
    assert all("\x1b" not in s for s in skipped) and skipped


async def test_scan_no_option_pkgs(home):
    inv = await run_scan()
    assert [p.name for p in inv.pkgs] == ["yay-bin", "vim"] or {p.name for p in inv.pkgs} == {"vim", "yay-bin"}
    assert not any(p.name.startswith("-") for p in inv.pkgs)
    assert not any(n.startswith("-") for n in inv.explicit_raw + inv.foreign_raw)


# ---- F12 -----------------------------------------------------------------
@pytest.mark.parametrize("line", ["p\tx\t0\t0\t0", "p\t1\t2\t3", "p\t1\t0\t1\t\t0", "p\t1\t0\t1\t-2",
                                  "p\t" + "9" * 6000 + "\t0\t0\t0", "", "p\t1.5\t0\t0\t0", "p\t²\t0\t0\t0"])
def test_parse_repo_line_malformed(line):
    assert I.parse_repo_line(line) is None


def test_parse_repo_line_ok():
    r = I.parse_repo_line("/h/r\t1\t0\t2\t3")
    assert (r.path, r.dirty, r.unpushed, r.remotes, r.stashes) == ("/h/r", 1, 0, 2, 3)


async def test_scan_survives_malformed_git(home):
    class G(Conn):
        async def run(self, cmd, timeout=120):
            if cmd == I.GIT_SCRIPT:
                return 0, "p\tx\t0\t0\t0\n/ok\t0\t0\t1\t0\n"
            return await super().run(cmd, timeout)
    inv = await I.scan(G(local=True), lambda *a: None)
    assert [r.path for r in inv.repos] == ["/ok"]
