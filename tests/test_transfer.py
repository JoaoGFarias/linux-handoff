"""Security regression tests for screens/transfer.py (F1, F3, F4/F5, F7, F8, dry run, resume)."""
from __future__ import annotations

import contextlib
import os
import re
import stat
import subprocess
from types import SimpleNamespace

import pytest
from textual.widgets import Static

from linux_handoff.app import MigrateApp
from linux_handoff.conn import Conn
from linux_handoff.distros import get_profile
from linux_handoff.inventory import Item, Pkg
from linux_handoff.screens import transfer as T
from linux_handoff.screens.transfer import DoneScreen, TransferScreen

MODES = ("smart", "staging", "inplace")
GROUPS = ("folders", "secrets", "config", "dotfiles", "appdata")
BAD = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def fake_app(tmp_path, mode, home="/home/old"):
    return SimpleNamespace(staging=str(tmp_path / "stg"), dest_home=str(tmp_path / "newhome"),
                           mode=mode, inv=SimpleNamespace(home=home))


def under(base, p):
    base, p = os.path.realpath(base), os.path.realpath(p)
    return p == base or p.startswith(base + os.sep)


# ------------------------------------------------------------------ F1
HOSTILE_NAMES = ["../../.bashrc", "../../.ssh/authorized_keys", "/home/victim/.profile",
                 "a/../../.ssh/x", "a\nb", "a\x00b", "..", ".", "", "x/y"]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("group", GROUPS)
@pytest.mark.parametrize("name", HOSTILE_NAMES)
def test_destination_rejects_hostile_names(tmp_path, mode, group, name):
    app = fake_app(tmp_path, mode)
    item = Item(group, name, "/home/old/" + name.replace("\x00", ""), True)
    with pytest.raises(ValueError):
        T.destination(app, item)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("group", GROUPS)
@pytest.mark.parametrize("path", ["/etc/passwd", "/home/old/../../etc/x", "/home/old/a/../../../x",
                                  "/home/oldish/.ssh", "/home/old//../../x"])
def test_destination_never_escapes_for_hostile_paths(tmp_path, mode, group, path):
    app = fake_app(tmp_path, mode)
    item = Item(group, "ok", path, True)
    try:
        dest, _ = T.destination(app, item)
    except ValueError:
        return
    base = app.dest_home if (mode == "inplace" or (mode == "smart" and group in T.IN_PLACE_GROUPS)) \
        else app.staging
    assert under(base, dest), (dest, base)


@pytest.mark.parametrize("mode", MODES)
def test_destination_refuses_symlinked_parent(tmp_path, mode):
    app = fake_app(tmp_path, mode)
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "stg").mkdir()
    (tmp_path / "stg" / "folders").symlink_to(outside)
    (tmp_path / "newhome").mkdir()
    (tmp_path / "newhome" / "Documents").symlink_to(outside)
    item = Item("folders", "Documents", "/home/old/Documents", True)
    with pytest.raises(ValueError):
        T.destination(app, item)


def test_destination_legit_paths(tmp_path):
    app = fake_app(tmp_path, "smart")
    d, ign = T.destination(app, Item("folders", "Documents", "/home/old/Documents", True))
    assert d == str(tmp_path / "newhome" / "Documents") and ign
    d, ign = T.destination(app, Item("dotfiles", ".bashrc", "/home/old/.bashrc", False))
    assert d == str(tmp_path / "stg" / "dotfiles" / ".bashrc") and not ign


class FakeConn:
    local = True

    def __init__(self, argv=None):
        self.calls = []
        self.argv = argv or ["true"]

    async def close(self):
        pass

    def rsync_argv(self, remote_path, dest, **kw):
        self.calls.append((remote_path, dest, kw))
        return list(self.argv)


def make_app(tmp_path, mode, items, conn=None, src=None):
    app = MigrateApp(demo=True, staging=str(tmp_path / "stg"))
    app.dest_home = str(tmp_path / "newhome")
    os.makedirs(app.dest_home, exist_ok=True)
    app.inv.home = str(src or tmp_path / "old")
    app.chosen_items = items
    app.mode = mode
    app.conn = conn if conn is not None else Conn(local=True)
    return app


async def drive(app, inspect=None):
    updates = []
    orig = Static.update

    def rec(self, content="", *a, **k):
        updates.append(getattr(content, "plain", str(content)))
        return orig(self, content, *a, **k)

    Static.update = rec
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await app.push_screen(TransferScreen())
            for _ in range(300):
                await pilot.pause(0.1)
                if isinstance(app.screen, DoneScreen):
                    break
            assert isinstance(app.screen, DoneScreen), app.screen
            await pilot.pause(0.2)
            out = inspect(app) if inspect else None
    finally:
        Static.update = orig
    return updates, out


@pytest.mark.parametrize("mode", MODES)
async def test_transfer_refuses_unsafe_items_and_never_runs_rsync(tmp_path, mode):
    conn = FakeConn()
    items = [Item("folders", "../../.bashrc", "/x", True), Item("secrets", "a\nb", "/x", True),
             Item("config", "good", "/y", True)]
    app = make_app(tmp_path, mode, items, conn)
    await drive(app)
    res = {i.name: r for i, r in app.transferred}
    assert res["../../.bashrc"] == "failed" and res["a\nb"] == "failed" and res["good"] == "ok"
    assert len(conn.calls) == 1 and conn.calls[0][0] == "/y"
    assert not os.path.exists(tmp_path / ".bashrc")


async def test_failure_reason_is_refused_unsafe_path(tmp_path):
    app = make_app(tmp_path, "staging", [Item("folders", "../../.bashrc", "/x", True)], FakeConn())
    holder = {}
    await drive(app, lambda a: holder.update(msgs=[e for e in a.screen.app.transferred]))
    # failure text is stored on the TransferScreen, shown on Done; check via notes
    notes = (tmp_path / "stg" / "MIGRATION_NOTES.md").read_text()
    assert "refused: unsafe path" in notes


# ------------------------------------------------------------------ F3
@pytest.mark.parametrize("evil", ["--overwrite=/usr/*", "--noconfirm", "-Syu", "a b", "", "a;b", "$(x)", "A\nb"])
def test_build_install_cmds_rejects_bad_names(evil):
    cmds = T.build_install_cmds([Pkg(evil, "repo"), Pkg(evil, "aur"), Pkg("vim", "repo")], True)
    names = [a for c in cmds for a in c[c.index("--") + 1:]]   # (our own --noconfirm sits before "--")
    assert evil not in names
    assert cmds == [["sudo", "pacman", "-S", "--needed", "--noconfirm", "--", "vim"]]


def test_build_install_cmds_separator_and_aur():
    cmds = T.build_install_cmds([Pkg("vim", "repo"), Pkg("paru-bin", "aur")], True)
    assert cmds == [["sudo", "pacman", "-S", "--needed", "--noconfirm", "--", "vim"],
                    ["yay", "-S", "--needed", "--answerclean", "None", "--answerdiff", "None",
                     "--answeredit", "None", "--", "paru-bin"]]
    assert T.build_install_cmds([Pkg("paru-bin", "aur")], False) == []


async def test_install_uses_chosen_pkgs_only_with_separator(tmp_path, monkeypatch):
    app = make_app(tmp_path, "staging", [])
    app.chosen_pkgs = [Pkg("--overwrite=/usr/*", "repo"), Pkg("vim", "repo"), Pkg("evilaur", "aur")]
    app.inv.target = get_profile("arch")
    ran = []
    monkeypatch.setattr(T, "_run_tee", lambda c, fd: ran.append(c) or (0, b""))
    monkeypatch.setattr("shutil.which", lambda n: "/usr/bin/" + n)
    monkeypatch.setattr(app, "suspend", lambda: contextlib.nullcontext(), raising=False)
    monkeypatch.setattr("builtins.input", lambda *a: "")
    async with app.run_test(size=(120, 40)) as pilot:
        app.transferred = []
        await app.push_screen(DoneScreen())
        await pilot.pause(0.1)
        app.screen.install()
    assert ran == [["sudo", "pacman", "-S", "--needed", "--noconfirm", "--", "vim"],
                   ["yay", "-S", "--needed", "--answerclean", "None", "--answerdiff", "None",
                    "--answeredit", "None", "--", "evilaur"]]


# ------------------------------------------------------------------ F4/F5
async def test_hostile_rsync_output_and_names_do_not_crash_or_leak(tmp_path):
    conn = FakeConn(["sh", "-c", r"printf 'bad[/zzz]\nfoo[\n\033]52;c;QUJD\007x\n\302\233x\n'; printf 'e[/q]\033[31m\n' >&2; exit 1"])
    items = [Item("folders", "bad[/zzz]", "/x", True), Item("folders", "foo[", "/x", True),
             Item("folders", "\x1b]52;c;QUJD\x07x", "/x", True)]
    app = make_app(tmp_path, "staging", items, conn)
    shown = []

    def insp(a):
        shown.append(a.screen.query_one("#result", Static).content)

    updates, _ = await drive(app, insp)
    assert not any(BAD.search(u) for u in updates), [u for u in updates if BAD.search(u)]
    assert any("bad[/zzz]" in u for u in updates)
    notes = (tmp_path / "stg" / "MIGRATION_NOTES.md").read_text()
    assert not BAD.search(notes.replace("\n", ""))


async def test_real_tree_hostile_filenames(tmp_path):
    src = tmp_path / "old"
    (src / "d").mkdir(parents=True)
    for n in ["foo[", "bad[/zzz]".replace("/", "_"), "\x1b]52;c;QUJD\x07x"]:
        (src / "d" / n).write_text("x")
    items = [Item("folders", "d", str(src / "d"), True, 4)]
    app = make_app(tmp_path, "staging", items, src=src)
    updates, _ = await drive(app)
    assert dict((i.name, r) for i, r in app.transferred)["d"] == "ok"
    assert not any(BAD.search(u) for u in updates)
    assert not BAD.search((tmp_path / "stg" / "MIGRATION_NOTES.md").read_text().replace("\n", ""))


# ------------------------------------------------------------------ F7
async def test_notes_mode_0600_and_dirs_0700(tmp_path):
    old = os.umask(0)
    try:
        src = tmp_path / "old"
        (src / "d" / "sub").mkdir(parents=True)
        f = src / "d" / "sub" / "s.sh"
        f.write_text("x")
        f.chmod(0o755)
        app = make_app(tmp_path, "staging", [Item("folders", "d", str(src / "d"), True, 4)], src=src)
        await drive(app)
    finally:
        os.umask(old)
    mode = lambda p: stat.S_IMODE(os.stat(p).st_mode)
    stg = tmp_path / "stg"
    assert mode(stg / "MIGRATION_NOTES.md") == 0o600
    assert mode(stg) == 0o700 and mode(stg / "folders") == 0o700
    assert mode(stg / "folders" / "d") == 0o700 and mode(stg / "folders" / "d" / "sub") == 0o700
    assert mode(stg / "folders" / "d" / "sub" / "s.sh") & 0o077 == 0


async def test_notes_symlink_not_followed(tmp_path):
    victim = tmp_path / "victim"
    victim.write_text("precious")
    stg = tmp_path / "stg"
    stg.mkdir()
    (stg / "MIGRATION_NOTES.md").symlink_to(victim)
    app = make_app(tmp_path, "staging", [Item("config", "c", "/y", True)], FakeConn())
    await drive(app)
    assert victim.read_text() == "precious"


# ------------------------------------------------------------------ F8
async def test_ssh_chmod_only_in_place(tmp_path):
    src = tmp_path / "old"
    (src / ".ssh").mkdir(parents=True)
    (src / ".ssh" / "id").write_text("k")
    item = Item("secrets", ".ssh", str(src / ".ssh"), True, 4)
    app = make_app(tmp_path, "staging", [item], src=src)
    (tmp_path / "newhome" / ".ssh").mkdir()
    os.chmod(tmp_path / "newhome" / ".ssh", 0o755)
    await drive(app)
    assert stat.S_IMODE(os.stat(tmp_path / "newhome" / ".ssh").st_mode) == 0o755
    app = make_app(tmp_path, "inplace", [item], src=src)
    await drive(app)
    assert stat.S_IMODE(os.stat(tmp_path / "newhome" / ".ssh").st_mode) == 0o700


# ------------------------------------------------------------------ executable configs
@pytest.mark.parametrize("mode", ("smart", "inplace"))
async def test_in_place_excludes(tmp_path, mode):
    conn = FakeConn()
    items = [Item("secrets", ".ssh", "/o/.ssh", True), Item("secrets", ".gnupg", "/o/.gnupg", True)]
    app = make_app(tmp_path, mode, items, conn, src="/o")
    await drive(app)
    ex = {c[0]: [e.lstrip("/") for e in c[2]["excludes"]] for c in conn.calls}
    for n in ("authorized_keys", "authorized_keys2", "rc", "environment", "config"):
        assert n in ex["/o/.ssh"]
    assert "gpg-agent.conf" in ex["/o/.gnupg"]
    assert "gpg-agent.conf" not in ex["/o/.ssh"]
    notes = (tmp_path / "stg" / "MIGRATION_NOTES.md").read_text()
    assert "left on old laptop (executable/config files: review manually)" in notes


async def test_staging_has_no_extra_excludes(tmp_path):
    conn = FakeConn()
    app = make_app(tmp_path, "staging", [Item("secrets", ".ssh", "/o/.ssh", True)], conn, src="/o")
    await drive(app)
    assert "authorized_keys" not in [e.lstrip("/") for e in conn.calls[0][2]["excludes"]]


# ------------------------------------------------------------------ dry run
async def test_dry_run(tmp_path, monkeypatch):
    conn = FakeConn()
    items = [Item("config", "c", "/o/.config/c", True), Item("secrets", ".ssh", "/o/.ssh", True)]
    app = make_app(tmp_path, "smart", items, conn, src="/o")
    app.dry_run = True
    app.chosen_pkgs = [Pkg("vim", "repo")]
    ran = []
    monkeypatch.setattr(subprocess, "run", lambda c, *a, **k: ran.append(c))
    seen = {}

    def insp(a):
        seen["text"] = " ".join(str(getattr(w, "content", "")) for w in a.screen.query(Static))
        seen["install"] = bool(a.screen.query("#install"))
        a.screen.install()

    await drive(app, insp)
    assert all(c[2].get("dry_run") is True for c in conn.calls) and conn.calls
    assert not (tmp_path / "stg").exists()
    assert "DRY RUN - no files were copied or modified" in seen["text"]
    assert not seen["install"] and ran == []


async def test_non_dry_run_does_not_pass_dry_run(tmp_path):
    conn = FakeConn()
    app = make_app(tmp_path, "staging", [Item("config", "c", "/o/c", True)], conn, src="/o")
    await drive(app)
    assert not conn.calls[0][2].get("dry_run")


# ------------------------------------------------------------------ resume
async def test_resume_hint(tmp_path):
    seen = {}
    app = make_app(tmp_path, "staging", [Item("config", "c", "/o/c", True)], FakeConn(), src="/o")
    await drive(app, lambda a: seen.update(t=" ".join(str(getattr(w, "content", "")) for w in a.screen.query(Static))))
    assert "resumes" in seen["t"]
    assert "resumes" in (tmp_path / "stg" / "MIGRATION_NOTES.md").read_text()


# ------------------------------------------------------------------ keep-alive incident / reconnect modal
from linux_handoff.conn import ConnError, ConnLost  # noqa: E402


class ScriptedConn(FakeConn):
    """Not a real network: is_alive()/reconnect() follow scripts. `alive` is consumed one per check
    (last value sticks); `reconnects` one per reconnect() call (an Exception is raised, None succeeds)."""
    local = False

    def __init__(self, alive, reconnects=(), argv=None):
        super().__init__(argv)
        self.alive, self.reconnects = list(alive), list(reconnects)
        self.checks = 0
        self.pws = []

    async def is_alive(self):
        self.checks += 1
        return self.alive.pop(0) if len(self.alive) > 1 else self.alive[0]

    async def ensure_alive(self):
        if not await self.is_alive():
            raise ConnLost("lost")

    async def reconnect(self, password=""):
        self.pws.append(password)
        r = self.reconnects.pop(0) if self.reconnects else None
        if isinstance(r, Exception):
            raise r
        self.alive = [True]


def three_items():
    return [Item("config", n, f"/o/{n}", True) for n in ("a", "b", "c")]


async def drive_modal(app, actions, timeout=40):
    """Run the transfer; whenever the reconnect modal shows, perform the next scripted action
    ('cancel' or a password to type then Reconnect)."""
    seen = []
    async with app.run_test(size=(120, 40)) as pilot:
        await app.push_screen(TransferScreen())
        for _ in range(int(timeout * 10)):
            await pilot.pause(0.1)
            if isinstance(app.screen, T.ReconnectModal) and getattr(app.screen, "_handled", False) \
                    and str(app.screen.query_one("#err").content).startswith("Failed"):
                app.screen._handled = False        # failed attempt: modal stays open for a retry
            if isinstance(app.screen, T.ReconnectModal) and not getattr(app.screen, "_handled", False):
                m = app.screen
                m._handled = True
                seen.append(" ".join(str(getattr(w, "content", "")) for w in m.query(Static)))
                act = actions.pop(0)
                if act == "cancel":
                    await pilot.click("#cancel")
                else:
                    m.query_one("#pw").value = act
                    await pilot.click("#reconnect")
                await pilot.pause(0.3)
            if isinstance(app.screen, DoneScreen):
                break
        assert isinstance(app.screen, DoneScreen), app.screen
    return seen


async def test_all_alive_path_unchanged_no_modal(tmp_path):
    conn = ScriptedConn([True])
    app = make_app(tmp_path, "staging", three_items(), conn)
    seen = await drive_modal(app, [])
    assert seen == [] and [r for _, r in app.transferred] == ["ok"] * 3
    assert conn.checks == 3            # checked before EACH item


async def test_dead_then_reconnect_success_continues_same_item(tmp_path):
    conn = ScriptedConn([True, False], [None])      # fine for a, lost before b
    app = make_app(tmp_path, "staging", three_items(), conn)
    seen = await drive_modal(app, ["hunter2"])
    assert len(seen) == 1 and "Connection to the old laptop was lost" in seen[0]
    assert conn.pws == ["hunter2"]
    assert [(i.name, r) for i, r in app.transferred] == [("a", "ok"), ("b", "ok"), ("c", "ok")]
    assert [c[0] for c in conn.calls] == ["/o/a", "/o/b", "/o/c"]   # b not skipped, nothing repeated


async def test_cancel_skips_remaining_and_goes_to_done(tmp_path):
    conn = ScriptedConn([True, False])
    app = make_app(tmp_path, "staging", three_items(), conn)
    await drive_modal(app, ["cancel"])
    assert [(i.name, r) for i, r in app.transferred] == [("a", "ok"), ("b", "skipped"), ("c", "skipped")]
    assert [c[0] for c in conn.calls] == ["/o/a"]
    assert "skipped: connection lost" in (tmp_path / "stg" / "MIGRATION_NOTES.md").read_text()


async def test_wrong_password_shows_error_then_retry_succeeds(tmp_path):
    conn = ScriptedConn([False], [ConnError("Permission denied (password)"), None])
    app = make_app(tmp_path, "staging", three_items(), conn)
    seen = []

    async with app.run_test(size=(120, 40)) as pilot:
        await app.push_screen(TransferScreen())
        for _ in range(100):
            await pilot.pause(0.1)
            if isinstance(app.screen, T.ReconnectModal):
                break
        m = app.screen
        m.query_one("#pw").value = "wrong"
        await pilot.click("#reconnect")
        for _ in range(50):
            await pilot.pause(0.1)
            if "Permission denied" in str(m.query_one("#err").content):
                break
        assert isinstance(app.screen, T.ReconnectModal)           # still open
        assert "Permission denied (password)" in str(m.query_one("#err").content)
        assert m.query_one("#pw").value == ""                     # password not kept around
        m.query_one("#pw").value = "right"
        await pilot.click("#reconnect")
        for _ in range(300):
            await pilot.pause(0.1)
            if isinstance(app.screen, DoneScreen):
                break
        assert isinstance(app.screen, DoneScreen)
    assert conn.pws == ["wrong", "right"]
    assert [r for _, r in app.transferred] == ["ok"] * 3


async def test_wrong_password_then_cancel_skips_all(tmp_path):
    conn = ScriptedConn([False], [ConnError("nope")])
    app = make_app(tmp_path, "staging", three_items(), conn)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.push_screen(TransferScreen())
        for _ in range(100):
            await pilot.pause(0.1)
            if isinstance(app.screen, T.ReconnectModal):
                break
        app.screen.query_one("#pw").value = "bad"
        await pilot.click("#reconnect")
        await pilot.pause(0.5)
        await pilot.click("#cancel")
        for _ in range(100):
            await pilot.pause(0.1)
            if isinstance(app.screen, DoneScreen):
                break
        assert isinstance(app.screen, DoneScreen)
    assert [r for _, r in app.transferred] == ["skipped"] * 3 and conn.calls == []


async def test_password_never_logged_or_in_notes(tmp_path):
    conn = ScriptedConn([False], [ConnError("x"), None])
    app = make_app(tmp_path, "staging", three_items(), conn)
    logs = []
    orig = T.TransferScreen._log
    T.TransferScreen._log = lambda self, msg, color="": (logs.append(msg), orig(self, msg, color))[1]
    try:
        await drive_modal(app, ["SECRET-pw-123", "SECRET-pw-456"])
    finally:
        T.TransferScreen._log = orig
    blob = " ".join(logs) + (tmp_path / "stg" / "MIGRATION_NOTES.md").read_text()
    assert "SECRET-pw" not in blob


async def test_incident_dead_connection_is_not_102_instant_failures(tmp_path):
    """The user's incident: master gone at transfer start. Previously every item failed instantly with
    'connection unexpectedly closed'. Now: nothing runs, the user is prompted."""
    items = [Item("config", f"n{i}", f"/o/n{i}", True) for i in range(102)]
    conn = ScriptedConn([False], argv=["sh", "-c", "echo 'rsync: connection unexpectedly closed' >&2; exit 12"])
    app = make_app(tmp_path, "staging", items, conn)
    seen = await drive_modal(app, ["cancel"])
    assert len(seen) == 1
    assert conn.calls == []                                       # no rsync was even built
    assert not any(r == "failed" for _, r in app.transferred)
    assert [r for _, r in app.transferred] == ["skipped"] * 102


# ------------------------------------------------------------------ better failure reasons
async def test_failure_reason_includes_ssh_stderr_lines(tmp_path):
    conn = FakeConn(["sh", "-c", "echo 'Permission denied (publickey)' >&2; "
                     "echo 'rsync: connection unexpectedly closed (0 bytes received so far) [Receiver]' >&2; "
                     "echo 'rsync error: error in rsync protocol data stream (code 12) at io.c(228)' >&2; exit 12"])
    app = make_app(tmp_path, "staging", [Item("config", "a", "/o/a", True)], conn)
    await drive(app)
    notes = (tmp_path / "stg" / "MIGRATION_NOTES.md").read_text()
    fail = [l for l in notes.splitlines() if l.startswith("- config/a:")][0]
    assert "Permission denied (publickey)" in fail and "connection unexpectedly closed" in fail
    assert "\x1b" not in fail


async def test_failure_reason_is_cleaned_and_markup_safe(tmp_path):
    conn = FakeConn(["sh", "-c", r"printf 'x[/b]\033[31m red\n' >&2; echo 'last[' >&2; exit 12"])
    app = make_app(tmp_path, "staging", [Item("config", "a", "/o/a", True)], conn)
    await drive(app)
    notes = (tmp_path / "stg" / "MIGRATION_NOTES.md").read_text()
    assert "\x1b" not in notes and "x[/b]" in notes and "last[" in notes
