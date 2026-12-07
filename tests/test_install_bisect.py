"""Failure isolation: conflicts, bisection, bounds, reasons, argv hardening."""
from __future__ import annotations

import pytest

from linux_handoff.distros import get_profile
from linux_handoff.inventory import Pkg
from linux_handoff.screens import transfer as T

CONFLICT = (
    "resolving dependencies...\n"
    "looking for conflicting packages...\n"
    ":: pulseaudio-17.0-5 and pipewire-pulse-1:1.6.12-1 are in conflict. Remove pipewire-pulse? [y/N] y\n"
    "error: failed to prepare transaction (could not satisfy dependencies)\n"
    ":: removing pipewire-pulse breaks dependency 'pipewire-pulse' required by superwhisper-bin\n")

YAY = ("==> ERROR: A failure occurred in build().\n -> error making: youtube-dl-exit status 4\n"
       " -> error making: gnome-pomodoro-git-exit status 4\n"
       "Failed to install the following packages. Manual intervention is required:\n"
       "youtube-dl - exit status 4\ngnome-pomodoro-git - exit status 4\n")


def quiet(*a):
    pass


def be():
    return get_profile("arch").backend


def fake(monkeypatch, always_fail=(), reasons=None, installed=True):
    """Runner where specific names always fail; everything else installs and is tracked."""
    st = {"calls": [], "have": set()}
    reasons = reasons or {}

    def run(c, fd):
        assert isinstance(c, list)
        st["calls"].append(list(c))
        names = T.argv_names(c)
        bad = [n for n in names if n in always_fail]
        if bad:
            return 1, ("error: failed to commit transaction\n").encode()   # not attributable
        st["have"] |= set(names)
        return 0, b""
    monkeypatch.setattr(T, "_run_tee", run)
    monkeypatch.setattr(T, "installed_names", lambda b: set(st["have"]) if installed else None)
    return st


# ---------------------------------------------------------------- parsing
def test_conflict_parse_and_reason():
    req = ["pulseaudio", "vim", "pipewire-pulse"]
    bad, nf = T.parse_failed_names(CONFLICT, req)
    assert "pulseaudio" in bad and "vim" not in bad and nf == []
    r = T.failure_reasons(CONFLICT, ["pulseaudio", "vim"])
    assert r["pulseaudio"] == "conflicts with pipewire-pulse" and r["vim"] == "see log"


def test_conflict_does_not_match_prefix_names():
    r = T.failure_reasons(CONFLICT, ["pulseaudio-alsa", "pulseaudio"])
    assert r["pulseaudio-alsa"] == "see log" and r["pulseaudio"].startswith("conflicts with")


def test_breaks_dependency_reason():
    out = ":: removing pipewire-pulse breaks dependency 'pipewire-pulse' required by superwhisper-bin\n"
    assert T.failure_reasons(out, ["superwhisper-bin"])["superwhisper-bin"] == "conflicts with pipewire-pulse"


def test_yay_lines():
    bad, _ = T.parse_failed_names(YAY, ["youtube-dl", "gnome-pomodoro-git", "other"])
    assert bad == ["youtube-dl", "gnome-pomodoro-git"]
    r = T.failure_reasons(YAY, ["youtube-dl"])
    assert r["youtube-dl"] == "failed to build"
    only = "Failed to install the following packages. Manual intervention is required:\nfoo - exit status 4\nunrelated line\nbar - exit status 1\n"
    assert T.parse_failed_names(only, ["foo", "bar"])[0] == ["foo"]


def test_hostile_reason_text():
    out = (":: \x1b[31mevil\x1b[0m\x00 and pkg are in conflict. Remove \x07x\n"
           "error: failed to commit transaction (conflicting files)\n" + "x" * 5000 + " pkg " + "y" * 5000 + "\n")
    r = T.failure_reasons(out, ["pkg", "q"])
    assert all(len(v) <= T.REASON_CAP and "\x1b" not in v and "\x00" not in v for v in r.values())
    assert r["pkg"] == "conflicts with evil"
    assert T.failure_reasons("", ["a"]) == {"a": "see log"}


# ---------------------------------------------------------------- argv hardening
def test_pacman_noconfirm_before_separator():
    t = get_profile("arch")
    cmds = T.build_install_cmds([Pkg("vim", "repo")], False, t)
    assert cmds == [["sudo", "pacman", "-S", "--needed", "--noconfirm", "--", "vim"]]


def test_yay_not_noconfirm_paru_untouched():
    t = get_profile("arch")
    y = T.build_install_cmds([Pkg("f", "aur")], "yay", t)[0]
    assert "--noconfirm" not in y and y[:3] == ["yay", "-S", "--needed"] and y[-2:] == ["--", "f"]
    assert y[y.index("--answerclean") + 1] == "None" and "--answeredit" in y and "--answerdiff" in y
    assert T.build_install_cmds([Pkg("f", "aur")], "paru", t) == [["paru", "-S", "--needed", "--", "f"]]


@pytest.mark.parametrize("bid,t", [("apt", "debian"), ("dnf", "fedora")])
def test_other_backends_unchanged(bid, t):
    c = T.build_install_cmds([Pkg("vim", "repo")], False, get_profile(t))[0]
    assert "--noconfirm" not in c and c[-2:] == ["--", "vim"]


# ---------------------------------------------------------------- bisection
def cmd_for(names):
    return T.harden_argv(be().install_argv(names)[0], be())


def test_single_bad_in_batch_minimal(monkeypatch):
    names = [f"p{i}" for i in range(16)]
    st = fake(monkeypatch, always_fail={"p5"})
    rep = T.run_install([cmd_for(names)], be(), None, out=quiet)
    assert rep.failed == ["p5"] and rep.installed == 15
    assert set(names) - {"p5"} == st["have"]
    # bounded by 2*log2(n)+1 extra runs
    assert len(st["calls"]) - 1 <= 2 * 4 + 1
    assert all(c[:5] == ["sudo", "pacman", "-S", "--needed", "--noconfirm"] and "--" in c for c in st["calls"])


def test_all_good_one_call(monkeypatch):
    st = fake(monkeypatch)
    rep = T.run_install([cmd_for(["a", "b", "c"])], be(), None, out=quiet)
    assert len(st["calls"]) == 1 and rep.failed == []


def test_multiple_bad(monkeypatch):
    names = [f"p{i}" for i in range(10)]
    st = fake(monkeypatch, always_fail={"p1", "p8"})
    rep = T.run_install([cmd_for(names)], be(), None, out=quiet)
    assert sorted(rep.failed) == ["p1", "p8"] and rep.installed == 8 and len(st["calls"]) <= 41


def test_bound_of_40_extra_runs(monkeypatch):
    names = [f"p{i}" for i in range(200)]
    st = fake(monkeypatch, always_fail=set(names))
    rep = T.run_install([cmd_for(names)], be(), None, out=quiet)
    assert len(st["calls"]) <= 1 + T.MAX_EXTRA_RUNS
    assert sorted(rep.failed) == sorted(names)     # unresolved ones are reported, never dropped silently


def test_without_installed_query(monkeypatch):
    st = fake(monkeypatch, always_fail={"b"}, installed=False)
    rep = T.run_install([cmd_for(["a", "b", "c", "d"])], be(), None, out=quiet)
    assert rep.failed == ["b"] and {"a", "c", "d"} <= st["have"]


def test_conflict_then_rest_installs_and_progress(monkeypatch):
    names = ["pulseaudio", "vim", "git"]
    calls, have, lines = [], set(), []

    def run(c, fd):
        n = T.argv_names(c)
        calls.append(n)
        if "pulseaudio" in n:
            return 1, CONFLICT.encode()
        have.update(n)
        return 0, b""
    monkeypatch.setattr(T, "_run_tee", run)
    monkeypatch.setattr(T, "installed_names", lambda b: set(have))
    rep = T.run_install([cmd_for(names)], be(), None, out=lines.append)
    assert calls == [names, ["vim", "git"]]
    assert rep.failed == ["pulseaudio"] and rep.reasons["pulseaudio"] == "conflicts with pipewire-pulse"
    assert any("Retrying" in l for l in lines)
    msg = T.describe_report(rep)
    assert "Installed 2 of 3 packages." in msg and "Failed (1): pulseaudio (conflicts with pipewire-pulse)" in msg


def test_nothing_removed_no_shell(monkeypatch):
    st = fake(monkeypatch, always_fail={"b"})
    T.run_install([cmd_for(["a", "b", "c"])], be(), None, out=quiet)
    for c in st["calls"]:
        assert c[0] == "sudo" and "-R" not in c and "-Rs" not in c and not any(" " in x or ";" in x for x in c)


def test_aur_failures_reported_separately(monkeypatch):
    be_ = be()
    repo = cmd_for(["vim", "pulseaudio-alsa"])
    aur = T.build_install_cmds([Pkg("youtube-dl", "aur"), Pkg("gnome-pomodoro-git", "aur")], "yay", get_profile("arch"))[0]
    have = set()

    def run(c, fd):
        n = T.argv_names(c)
        if c[0] == "yay":
            return 1, YAY.encode()
        if "pulseaudio-alsa" in n:
            return 1, b":: pulseaudio-alsa-1.2-1 and pipewire-pulse-1:1.6-1 are in conflict.\n"
        have.update(n)
        return 0, b""
    monkeypatch.setattr(T, "_run_tee", run)
    monkeypatch.setattr(T, "installed_names", lambda b: set(have))
    rep = T.run_install([repo, aur], be_, None, out=quiet)
    msg = T.describe_report(rep)
    assert "Installed 1 of 4 packages." in msg
    assert "Failed (1): pulseaudio-alsa (conflicts with pipewire-pulse)." in msg
    assert "AUR build failed: youtube-dl, gnome-pomodoro-git - see log." in msg
    assert rep.foreign_failed == ["youtube-dl", "gnome-pomodoro-git"]


def test_notes_have_reasons(tmp_path):
    from types import SimpleNamespace
    rep = T.InstallReport(requested=["a", "b", "c"], failed=["a", "c"], reasons={"a": "conflicts with x"},
                          foreign_failed=["c"])
    T.append_install_notes(SimpleNamespace(staging=str(tmp_path)), rep)
    txt = (tmp_path / "MIGRATION_NOTES.md").read_text()
    assert "a  (conflicts with x)" in txt and "AUR build failed" in txt and "c  (see log)" in txt
