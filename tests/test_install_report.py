"""Install step: failure attribution, log file, retry, Done screen and notes."""
from __future__ import annotations

import contextlib
import os
import stat
from types import SimpleNamespace

import pytest
from textual.widgets import Static

from artix_migrate.inventory import Pkg
from artix_migrate.screens import transfer as T
from artix_migrate.screens.transfer import DoneScreen

from tests.test_transfer import make_app

# real-looking failure output per backend: (backend, requested, output, expected failed)
CASES = [
    ("pacman", ["vim", "nopkg"], "error: target not found: nopkg\n", ["nopkg"]),
    ("pacman", ["a", "b"], ":: a and b are in conflict\nerror: failed to commit transaction (conflicting files)\n", ["a", "b"]),
    ("pacman", ["aurpkg"], "==> ERROR: failed to build aurpkg\n-> error making: aurpkg\n", ["aurpkg"]),
]


@pytest.mark.parametrize("be,req,out,want", CASES)
def test_parse_per_backend(be, req, out, want):
    assert T.parse_failed_names(out, req)[0] == want


def test_parse_hostile():
    out = ("\x1b[31merror: target not found: evil\x1b[0m\x00\n"
           "error: target not found: \x1b[1mvim\x1b[0m\r\n" + "x" * 100000 + "\n")
    assert T.parse_failed_names(out, ["vim", "other"]) == (["vim"], ["vim"])   # evil not requested
    assert T.parse_failed_names("E: Unable to locate package ../../etc\n", ["a"]) == ([], [])


def test_clean_output():
    assert T.clean_output(b"a\x1b[2Kb\x1b]0;t\x07c\x00\rd") == "abc\nd"


# ---------------------------------------------------------------- log file
def test_log_perms_and_symlink(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "s"))
    fd, path = T.open_log()
    os.close(fd)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(os.path.dirname(path)).st_mode) == 0o700
    assert path.startswith(str(tmp_path / "s" / "artix-migrate" / "install-"))


def test_log_refuses_symlinked_dir(tmp_path, monkeypatch):
    (tmp_path / "s").mkdir()
    (tmp_path / "elsewhere").mkdir()
    os.symlink(tmp_path / "elsewhere", tmp_path / "s" / "artix-migrate")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "s"))
    with pytest.raises(OSError):
        T.open_log()


def test_log_never_follows_file_symlink(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "s"))
    fd, path = T.open_log()
    os.close(fd)
    victim = tmp_path / "victim"
    victim.write_text("keep")
    os.unlink(path)
    os.symlink(victim, path)
    with pytest.raises(OSError):
        os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    assert victim.read_text() == "keep"


def test_real_pty_tee_logs_and_caps(tmp_path):
    fd = os.open(tmp_path / "l", os.O_WRONLY | os.O_CREAT, 0o600)
    rc, tail = T._run_tee(["sh", "-c", "echo hello; echo oops >&2; exit 3"], fd)
    os.close(fd)
    assert rc == 3 and b"hello" in tail and b"oops" in tail
    assert b"hello" in (tmp_path / "l").read_bytes()
    rc, _ = T._run_tee(["/nonexistent-binary-x"], None)
    assert rc != 0


def test_tail_bounded(tmp_path):
    rc, tail = T._run_tee(["sh", "-c", "head -c 2000000 /dev/zero | tr '\\0' x"], None)
    assert rc == 0 and len(tail) <= T.PARSE_TAIL


# ---------------------------------------------------------------- run_install logic
def fake(monkeypatch, script, installed=None):
    calls = []

    def run(c, fd):
        calls.append(list(c))
        rc, out = script(c)
        return rc, out.encode()
    monkeypatch.setattr(T, "_run_tee", run)
    monkeypatch.setattr(T, "installed_names", lambda: installed)
    return calls


def pm(names):
    return T.build_install_cmds([Pkg(n, "repo") for n in names], False)[0]


def test_pacman_retry_without_missing(monkeypatch):
    cmd = pm(["a", "bad", "c"])
    calls = fake(monkeypatch, lambda c: (1, "error: target not found: bad\n") if "bad" in c else (0, ""))
    rep = T.run_install([cmd], None, out=lambda *a: None)
    assert calls[1] == cmd[:cmd.index("--") + 1] + ["a", "c"] and len(calls) == 2
    assert rep.failed == ["bad"] and rep.installed == 2 and rep.retried == ["bad"]
    assert rep.reasons["bad"] == "target not found"


def test_fallback_installed_diff(monkeypatch):
    fake(monkeypatch, lambda c: (1, "garbage\n"), installed={"a", "zzz"})
    rep = T.run_install([pm(["a", "b"])], None, out=lambda *a: None)
    assert rep.failed == ["b"] and not rep.unknown_cmds and rep.reasons["b"] == "see log"


def test_unattributable_without_query_bisects(monkeypatch):
    fake(monkeypatch, lambda c: (1, "boom\n"), installed=None)
    rep = T.run_install([pm(["a", "b"])], None, out=lambda *a: None)
    assert rep.failed == ["a", "b"] and rep.unknown_cmds == []


def test_installed_names_filters(monkeypatch):
    seen = []
    monkeypatch.setattr(T.subprocess, "run",
                        lambda *a, **k: seen.append((a, k)) or SimpleNamespace(returncode=0, stdout="vim\n--evil\ngit\n"))
    assert T.installed_names() == {"vim", "git"}
    assert seen[0][0][0] == ["pacman", "-Qq"] and "VIRTUAL_ENV" not in seen[0][1]["env"]


# ---------------------------------------------------------------- Done screen
def text_of(screen):
    return "\n".join(str(w.render()) for w in screen.query(Static))


async def test_done_shows_failed_names_and_notes(tmp_path, monkeypatch):
    app = make_app(tmp_path, "staging", [])
    app.chosen_pkgs = [Pkg("vim", "repo"), Pkg("bad\x1b[31m", "repo"), Pkg("nopkg", "repo")]
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr("shutil.which", lambda n: None)
    monkeypatch.setattr(app, "suspend", lambda: contextlib.nullcontext(), raising=False)
    monkeypatch.setattr("builtins.input", lambda *a: "")
    fake(monkeypatch, lambda c: (1, "error: target not found: nopkg\n") if "nopkg" in c else (0, ""),
         installed={"vim"})
    async with app.run_test(size=(200, 50)) as pilot:
        app.transferred = []
        await app.push_screen(DoneScreen())
        await pilot.pause(0.1)
        app.screen.install()
        await pilot.pause(0.05)
        txt = text_of(app.screen)
    assert "Installed 1 of 2 packages" in txt and "Failed (1): nopkg" in txt and "install-" in txt
    notes = open(tmp_path / "stg" / "MIGRATION_NOTES.md").read()
    assert "## Package install result" in notes and "nopkg" in notes and "Log: `" in notes
    assert stat.S_IMODE(os.stat(tmp_path / "stg" / "MIGRATION_NOTES.md").st_mode) == 0o600
