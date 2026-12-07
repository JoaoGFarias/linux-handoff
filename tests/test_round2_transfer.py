"""Round 2 regression tests for screens/transfer.py."""
from __future__ import annotations

import os
import stat
import sys

import pytest
from textual.widgets import Static

from linux_handoff.conn import Conn
from linux_handoff.inventory import Item
from linux_handoff.screens import transfer as T

from .test_transfer import FakeConn, drive, make_app

mode_of = lambda p: stat.S_IMODE(os.lstat(p).st_mode)


def screen_text(a):
    return " ".join(str(getattr(w, "content", "")) for w in a.screen.query(Static))


# ---------------------------------------------------------------- 1 fence
def fence_blocks_ok(md: str) -> bool:
    """Every line that is inside a fence must not close it early: simulate CommonMark fences."""
    import re
    inside, fence = False, ""
    for ln in md.split("\n"):
        m = re.match(r"^ {0,3}(`{3,})\s*$", ln)
        if not inside:
            m2 = re.match(r"^ {0,3}(`{3,})", ln)
            if m2:
                inside, fence = True, m2.group(1)
                continue
        elif m and len(m.group(1)) >= len(fence):
            inside = False
            continue
        elif inside:
            continue
        if ln.startswith("# injected") or "[link=" in ln:
            return False
    return not inside


async def test_notes_fence_cannot_be_broken_out(tmp_path):
    app = make_app(tmp_path, "staging", [Item("config", "c", "/o/c", True)], FakeConn(), src="/o")
    app.inv.explicit_raw = ["```", "ok"]
    app.inv.foreign_raw = ["````"]
    app.inv.pkgs_skipped = ["```"]
    app.inv.services = "x\n```\n# injected\n[link=https://evil]x"
    await drive(app)
    md = (tmp_path / "stg" / "MIGRATION_NOTES.md").read_text()
    assert fence_blocks_ok(md), md


# ---------------------------------------------------------------- 2 partial lock down
class ScriptConn(FakeConn):
    """rsync stand-in: creates a 0755 tree under dest, then exits with rc (or sleeps)."""
    def __init__(self, rc, sleep=0):
        super().__init__()
        self.rc, self.sleep = rc, sleep

    def rsync_argv(self, remote_path, dest, **kw):
        self.calls.append((remote_path, dest, kw))
        code = ("import os,sys,time\nd=sys.argv[1]\nos.makedirs(d+'/sub',exist_ok=True)\n"
                "open(d+'/sub/f','w').write('x')\nos.chmod(d+'/sub/f',0o755)\nos.chmod(d+'/sub',0o755)\n"
                "os.chmod(d,0o755)\nsys.stderr.write('boom\\n')\ntime.sleep(%s)\nsys.exit(%d)\n" % (self.sleep, self.rc))
        return [sys.executable, "-c", code, dest]


@pytest.mark.parametrize("rc", (1, 12, 30))
async def test_failed_partial_staging_is_locked_down(tmp_path, rc):
    old = os.umask(0)
    try:
        app = make_app(tmp_path, "staging", [Item("folders", "d", "/o/d", True, 4)], ScriptConn(rc), src="/o")
        await drive(app)
    finally:
        os.umask(old)
    d = tmp_path / "stg" / "folders" / "d"
    assert mode_of(d) == 0o700 and mode_of(d / "sub") == 0o700
    assert mode_of(d / "sub" / "f") & 0o077 == 0


async def test_cancelled_partial_staging_is_locked_down(tmp_path):
    old = os.umask(0)
    try:
        app = make_app(tmp_path, "staging", [Item("folders", "d", "/o/d", True, 4)], ScriptConn(0, sleep=30), src="/o")
        from linux_handoff.screens.transfer import TransferScreen, DoneScreen
        async with app.run_test(size=(120, 40)) as pilot:
            await app.push_screen(TransferScreen())
            f = tmp_path / "stg" / "folders" / "d" / "sub" / "f"
            for _ in range(100):
                await pilot.pause(0.1)
                if f.exists():
                    break
            await pilot.pause(0.3)
            app.screen.action_cancel()
            for _ in range(100):
                await pilot.pause(0.1)
                if isinstance(app.screen, DoneScreen):
                    break
    finally:
        os.umask(old)
    d = tmp_path / "stg" / "folders" / "d"
    assert mode_of(d) == 0o700 and mode_of(d / "sub" / "f") & 0o077 == 0


async def test_lock_down_on_exception_path(tmp_path, monkeypatch):
    app = make_app(tmp_path, "staging", [Item("folders", "d", "/o/d", True, 4)], ScriptConn(0), src="/o")
    called = []
    orig = T.lock_down
    monkeypatch.setattr(T.TransferScreen, "_rsync", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    monkeypatch.setattr(T, "lock_down", lambda p: (called.append(p), orig(p)))
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await app.push_screen(T.TransferScreen())
            await pilot.pause(1.0)
    except Exception:
        pass
    assert any(p.endswith("folders/d") for p in called)


# ---------------------------------------------------------------- 3 dry run
async def test_dry_run_single_staged_files_ok_and_nothing_created(tmp_path):
    src = tmp_path / "old"
    (src / "d").mkdir(parents=True)
    (src / "d" / "f").write_text("x")
    (src / ".bashrc").write_text("x")
    (src / ".profile").write_text("x")
    items = [Item("dotfiles", ".bashrc", str(src / ".bashrc"), False, 1),
             Item("dotfiles", ".profile", str(src / ".profile"), False, 1),
             Item("folders", "d", str(src / "d"), True, 1)]
    app = make_app(tmp_path, "smart", items, Conn(local=True), src=src)
    app.dry_run = True
    await drive(app)
    assert {i.name: r for i, r in app.transferred} == {".bashrc": "ok", ".profile": "ok", "d": "ok"}
    assert not (tmp_path / "stg").exists()
    assert os.listdir(tmp_path / "newhome") == []


# ---------------------------------------------------------------- 4 risky files + chmod
SSH = ["authorized_keys", "authorized_keys2", "rc", "environment", "config", "config.d"]
GNUPG = ["gpg-agent.conf", "gpg.conf", "scdaemon.conf", "dirmngr.conf", "common.conf"]


@pytest.mark.parametrize("mode", ("smart", "inplace"))
async def test_risky_excludes_extended_and_noted(tmp_path, mode):
    conn = FakeConn()
    items = [Item("secrets", ".ssh", "/o/.ssh", True), Item("secrets", ".gnupg", "/o/.gnupg", True),
             Item("secrets", ".password-store", "/o/.password-store", True)]
    app = make_app(tmp_path, mode, items, conn, src="/o")
    await drive(app)
    ex = {c[0]: [e.lstrip("/") for e in c[2]["excludes"]] for c in conn.calls}
    for n in SSH:
        assert n in ex["/o/.ssh"]
    for n in GNUPG:
        assert n in ex["/o/.gnupg"]
    assert ".git/hooks" in ex["/o/.password-store"]
    notes = (tmp_path / "stg" / "MIGRATION_NOTES.md").read_text()
    assert "left on old laptop" in notes and "review manually" in notes
    assert "config.d" in notes and "dirmngr.conf" in notes and ".git/hooks" in notes


@pytest.mark.parametrize("name", (".ssh", ".gnupg", ".password-store"))
async def test_secret_dirs_chmod_0700_in_place_only(tmp_path, name):
    src = tmp_path / "old"
    (src / name).mkdir(parents=True)
    (src / name / "k").write_text("k")
    item = Item("secrets", name, str(src / name), True, 4)
    app = make_app(tmp_path, "inplace", [item], src=src)
    (tmp_path / "newhome" / name).mkdir()
    os.chmod(tmp_path / "newhome" / name, 0o755)
    await drive(app)
    assert mode_of(tmp_path / "newhome" / name) == 0o700


async def test_chmod_does_not_follow_symlinked_secret_dir(tmp_path):
    src = tmp_path / "old"
    (src / ".gnupg").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    os.chmod(outside, 0o755)
    (tmp_path / "newhome").mkdir(exist_ok=True)
    (tmp_path / "newhome" / ".gnupg").symlink_to(outside)
    item = Item("secrets", ".gnupg", str(src / ".gnupg"), True, 4)
    app = make_app(tmp_path, "inplace", [item], FakeConn(), src=src)
    await drive(app)
    assert mode_of(outside) == 0o755


async def test_chmod_only_for_secret_dir_items(tmp_path):
    src = tmp_path / "old"
    (src / "Documents").mkdir(parents=True)
    item = Item("folders", "Documents", str(src / "Documents"), True, 4)
    app = make_app(tmp_path, "inplace", [item], src=src)
    (tmp_path / "newhome" / "Documents").mkdir()
    os.chmod(tmp_path / "newhome" / "Documents", 0o755)
    await drive(app)
    assert mode_of(tmp_path / "newhome" / "Documents") == 0o755


# ---------------------------------------------------------------- 5 secure_modes
async def test_secure_modes_kwarg(tmp_path):
    conn = FakeConn()
    items = [Item("config", "c", "/o/c", True), Item("folders", "Docs", "/o/Docs", True),
             Item("secrets", ".ssh", "/o/.ssh", True)]
    for mode, expect in (("staging", {"c": True, "Docs": True, ".ssh": True}),
                         ("smart", {"c": True, "Docs": False, ".ssh": True}),
                         ("inplace", {"c": False, "Docs": False, ".ssh": True})):
        conn.calls.clear()
        app = make_app(tmp_path, mode, [Item(i.group, i.name, i.path, i.is_dir) for i in items], conn, src="/o")
        await drive(app)
        got = {c[0].split("/")[-1]: bool(c[2].get("secure_modes")) for c in conn.calls}
        assert got == expect, (mode, got)


# ---------------------------------------------------------------- 6 clean header fields
async def test_notes_header_fields_cleaned(tmp_path):
    app = make_app(tmp_path, "staging", [Item("config", "c", "/o/c", True)], FakeConn(), src="/o")
    app.inv.hostname = "ho\x1b]0;pwn\x07st\x9b31m"
    app.inv.distro = "di\x1b[2Jstro\nX\tY"
    app.inv.init = "in\x07it"
    await drive(app)
    md = (tmp_path / "stg" / "MIGRATION_NOTES.md").read_text()
    assert not any(c in md for c in ("\x1b", "\x07", "\x9b"))
    assert "stro" in md and "\tY" not in md
    first = [l for l in md.split("\n") if l.startswith("From ")]
    assert len(first) == 1 and "X" in first[0]


# ---------------------------------------------------------------- 7 dry-run label
async def test_dry_run_label_honest(tmp_path):
    seen = {}
    app = make_app(tmp_path, "smart", [Item("config", "c", "/o/c", True)], FakeConn(), src="/o")
    app.dry_run = True
    await drive(app, lambda a: seen.update(t=screen_text(a)))
    assert "DRY RUN - no files were copied or modified" in seen["t"]
    assert "known_hosts" in seen["t"]
    assert not (tmp_path / "stg").exists()


# ---------------------------------------------------------------- 8 bidi
async def test_bidi_name_not_displayed_raw(tmp_path):
    seen = {}
    app = make_app(tmp_path, "staging", [Item("config", "‮evil.txt", "/o/c", True)], FakeConn(), src="/o")

    def insp(a):
        seen["notes"] = (tmp_path / "stg" / "MIGRATION_NOTES.md").read_text()
    updates, _ = await drive(app, insp)
    assert "‮" not in seen["notes"]
    assert not any("‮" in u for u in updates)
    assert "‮" not in T.clean("‮evil.txt")
