"""Multi-distro behaviour of screens/transfer.py: install argv, Done screen, notes."""
from __future__ import annotations

import contextlib
import re
import subprocess
from types import SimpleNamespace

import pytest
from textual.widgets import Button, Static

from artix_migrate.app import MigrateApp
from artix_migrate.distros import get_profile
from artix_migrate.inventory import Inventory, Pkg
from artix_migrate.screens import transfer as T
from artix_migrate.screens.transfer import DoneScreen, TransferScreen

YAY = ["yay", "-S", "--needed", "--answerclean", "None", "--answerdiff", "None", "--answeredit", "None", "--"]
PREFIX = {"pacman": ["sudo", "pacman", "-S", "--needed", "--noconfirm", "--"],
          "apt": ["sudo", "apt-get", "install", "-y", "--"],
          "dnf": ["sudo", "dnf", "install", "-y", "--"],
          "zypper": ["sudo", "zypper", "--non-interactive", "install", "--"],
          "apk": ["sudo", "apk", "add", "--"],
          "xbps": ["sudo", "xbps-install", "-y", "--"]}
TARGETS = {"pacman": "arch", "apt": "debian", "dnf": "fedora", "zypper": "opensuse",
           "apk": "alpine", "xbps": "void"}
EVIL = ["--overwrite=/usr/*", "-y", "a b", "", "a;b", "$(x)", "A\nb", "x" * 300]


@pytest.mark.parametrize("be", PREFIX)
def test_repo_argv_per_backend(be):
    t = get_profile(TARGETS[be])
    assert T.build_install_cmds([Pkg("vim", "repo"), Pkg("git", "repo")], False, t) == \
        [PREFIX[be] + ["vim", "git"]]


@pytest.mark.parametrize("be", PREFIX)
@pytest.mark.parametrize("evil", EVIL)
def test_hostile_names_dropped(be, evil):
    t = get_profile(TARGETS[be])
    cmds = T.build_install_cmds([Pkg(evil, "repo"), Pkg(evil, "aur"), Pkg("vim", "repo")], True, t)
    assert all(evil not in c[len(PREFIX[be]):] for c in cmds)
    assert cmds[0] == PREFIX[be] + ["vim"]
    assert all("--" in c for c in cmds)


def test_generic_target_no_commands():
    g = get_profile("generic")
    assert T.build_install_cmds([Pkg("vim", "repo"), Pkg("x", "aur")], True, g) == []


@pytest.mark.parametrize("be", [b for b in PREFIX if b != "pacman"])
def test_foreign_never_installed_without_helpers(be):
    t = get_profile(TARGETS[be])
    assert T.build_install_cmds([Pkg("foo", "aur")], True, t) == []
    assert T.build_install_cmds([Pkg("foo", "aur"), Pkg("vim", "repo")], "yay", t) == [PREFIX[be] + ["vim"]]


def test_pacman_helper_choice():
    t = get_profile("arch")
    assert T.build_install_cmds([Pkg("foo", "aur")], "paru", t) == [["paru", "-S", "--needed", "--", "foo"]]
    assert T.build_install_cmds([Pkg("foo", "aur")], "evil", t) == []   # not an allowed helper
    assert T.build_install_cmds([Pkg("foo", "aur")], False, t) == []
    assert T.build_install_cmds([Pkg("foo", "aur")], True, t) == [YAY + ["foo"]]


def test_pick_helper(monkeypatch):
    t = get_profile("arch")
    monkeypatch.setattr("shutil.which", lambda n: "/x/" + n if n == "paru" else None)
    assert T.pick_helper(t) == "paru"
    monkeypatch.setattr("shutil.which", lambda n: None)
    assert T.pick_helper(t) == ""
    assert T.pick_helper(get_profile("debian")) == ""
    assert T.pick_helper(get_profile("generic")) == ""


def test_plan_reports_skipped_and_dropped():
    t = get_profile("arch")
    cmds, repo, foreign, skipped, dropped = T.plan_install(
        [Pkg("vim", "repo"), Pkg("f", "aur"), Pkg("--x", "repo")], "", t)
    assert repo == ["vim"] and skipped == ["f"] and dropped == ["--x"] and len(cmds) == 1


# ---------------------------------------------------------------- Done screen
def mkapp(tmp_path, target, pkgs=()):
    app = MigrateApp(dest_home=str(tmp_path / "h"), staging=str(tmp_path / "stg")) \
        if False else MigrateApp()
    app.staging = str(tmp_path / "stg")
    app.dest_home = str(tmp_path / "h")
    app.inv = Inventory(home="/home/old", target=get_profile(target), source=get_profile("artix"))
    app.transferred = []
    app.chosen_pkgs = list(pkgs)
    app.mode = "staging"
    return app


def text_of(screen):
    return "\n".join(str(w.render()) for w in screen.query(Static))


async def run_install(tmp_path, monkeypatch, target, pkgs, which=lambda n: None):
    app = mkapp(tmp_path, target, pkgs)
    ran = []
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(T, "_run_tee", lambda c, fd: ran.append(c) or (0, b""))
    monkeypatch.setattr("shutil.which", which)
    monkeypatch.setattr(app, "suspend", lambda: contextlib.nullcontext(), raising=False)
    monkeypatch.setattr("builtins.input", lambda *a: "")
    async with app.run_test(size=(120, 50)) as pilot:
        await app.push_screen(DoneScreen())
        await pilot.pause(0.1)
        before = text_of(app.screen)
        has_btn = bool(app.screen.query("#install"))
        app.screen.install()
        await pilot.pause(0.05)
        after = text_of(app.screen)
    return ran, before, after, has_btn


@pytest.mark.parametrize("be", [b for b in PREFIX if b != "pacman"])
async def test_done_non_pacman_no_arch_wording(tmp_path, monkeypatch, be):
    ran, before, after, btn = await run_install(
        tmp_path, monkeypatch, TARGETS[be], [Pkg("vim", "repo"), Pkg("f", "aur")], lambda n: "/usr/bin/" + n)
    assert ran == [PREFIX[be] + ["vim"]]
    assert btn
    for txt in (before.replace(str(tmp_path), ""), after.replace(str(tmp_path), "")):
        m = re.search(r"(?<![a-z])pacman|yay|paru|\bAUR\b|foreign", txt, re.I)
        assert not m, repr(txt[max(0, m.start() - 60):m.end() + 60])
    assert f"Install packages ({be})" in before


async def test_done_pacman_missing_helper(tmp_path, monkeypatch):
    ran, before, after, _ = await run_install(
        tmp_path, monkeypatch, "arch", [Pkg("vim", "repo"), Pkg("f", "aur")])
    assert ran == [PREFIX["pacman"] + ["vim"]]
    assert "yay (missing)" in after
    assert "pacman / yay, paru" in before


async def test_done_pacman_uses_paru(tmp_path, monkeypatch):
    ran, *_ = await run_install(tmp_path, monkeypatch, "arch", [Pkg("f", "aur")],
                                lambda n: "/x/" + n if n == "paru" else None)
    assert ran == [["paru", "-S", "--needed", "--", "f"]]


async def test_done_generic_files_only(tmp_path, monkeypatch):
    ran, before, after, btn = await run_install(tmp_path, monkeypatch, "generic", [Pkg("vim", "repo")])
    assert ran == [] and not btn
    assert "Install packages" not in before
    assert "not available for this target" in after


# ---------------------------------------------------------------- notes
def notes_for(tmp_path, source, target, **kw):
    app = mkapp(tmp_path, target)
    app.inv.source = get_profile(source)
    for k, v in kw.items():
        setattr(app.inv, k, v)
    ts = TransferScreen.__new__(TransferScreen)
    ts.failures, ts.skipped_lost, ts.warnings, ts.excluded, ts.gnupg_notes = [], [], [], [], []
    ts.write_notes.__func__(SimpleNamespace(
        app=app, failures=[], skipped_lost=[], warnings=[], excluded=[], gnupg_notes=[]))
    import os
    p = os.path.join(app.staging, "MIGRATION_NOTES.md")
    assert oct(os.stat(p).st_mode & 0o777) == "0o600"
    return open(p).read()


def test_notes_cross_family(tmp_path):
    n = notes_for(tmp_path, "artix", "debian", pkgs_skipped=["elogind", "foo"],
                  explicit_raw=["a"], pkg_note="Package names may differ across families.")
    assert "Artix Linux" in n and "Debian" in n and "Package names may differ" in n
    assert "## Skipped (system-level or not available on Debian)" in n
    assert not re.search(r"AUR|pacman|yay|Omarchy|Artix-only", n)
    assert "Foreign / AUR" not in n


def test_notes_no_arch_strings_for_apt(tmp_path):
    n = notes_for(tmp_path, "debian", "ubuntu", pkgs_skipped=["x"])
    assert not re.search(r"pacman|yay|\bAUR\b|Artix|Omarchy", n)


def test_notes_generic(tmp_path):
    n = notes_for(tmp_path, "arch", "generic", pkg_note="Packages are not migrated.")
    assert "Other Linux (files only)" in n and "Packages are not migrated." in n
    assert "Foreign / AUR" not in n
