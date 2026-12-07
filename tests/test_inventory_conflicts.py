"""Conflict detection: repo packages that conflict with the installed set are unselected."""
import pytest

from linux_handoff import distros as D
from linux_handoff import inventory as I
from linux_handoff.conn import Conn

PACMAN = D.BACKENDS["pacman"]


def blk(name, prov="None", conf="None", extra=""):
    return (f"Repository      : extra\nName            : {name}\nVersion         : 1.0-1\n"
            f"Provides        : {prov}\nConflicts With  : {conf}\nReplaces        : None\n{extra}"
            f"Description     : x\n\n")


QI = (blk("pipewire-pulse", prov="pulseaudio=17.0  pulseaudio-bluetooth") +
      blk("vi", prov="vi", conf="ex-vi-compat") + blk("bash") +
      blk("superwhisper-bin", conf="None"))
SI_PA = blk("pulseaudio-alsa", conf="pulseaudio-alsa>=0")  # placeholder replaced below


class Fake:
    def __init__(self, qi=QI, si=None, fail=False, missing=False):
        self.qi, self.si, self.fail, self.missing, self.calls = qi, si or {}, fail, missing, []

    async def __call__(self, argv, *a, **k):
        self.calls.append(list(argv))
        assert argv[0] == "pacman" and isinstance(argv, list)
        if self.missing:
            return None
        if self.fail:
            return 1, ""
        if argv[1] == "-Qi":
            return 0, self.qi
        assert argv[2] == "--"
        return 0, "".join(self.si.get(n, blk(n)) for n in argv[3:])


@pytest.fixture
def fake(monkeypatch):
    f = Fake()
    monkeypatch.setattr(I, "_local_argv", f)
    return f


def pk(*names):
    return [I.Pkg(n, "repo") for n in names]


async def run(pkgs):
    return await I.detect_conflicts(pkgs, PACMAN.valid_name)


def test_pkg_note_default_and_positional():
    p = I.Pkg("a", "repo", False)
    assert p.note == "" and p.selected is False and I.Pkg("a", "aur").selected


async def test_provides_conflict_and_vi(fake):
    fake.si = {"pulseaudio-alsa": blk("pulseaudio-alsa", conf="pulseaudio  pulseaudio-alsa<2"),
               "ex-vi-compat": blk("ex-vi-compat", conf="vi")}
    ps = pk("pulseaudio-alsa", "ex-vi-compat", "htop")
    assert await run(ps) is True
    d = {p.name: p for p in ps}
    assert not d["pulseaudio-alsa"].selected
    assert d["pulseaudio-alsa"].note == "conflicts with installed pipewire-pulse"
    assert not d["ex-vi-compat"].selected and d["ex-vi-compat"].note == "conflicts with installed vi"
    assert d["htop"].selected and d["htop"].note == ""


async def test_reverse_conflict(fake):
    # installed vi lists ex-vi-compat in its Conflicts With; requested pkg has no conflicts itself
    ps = pk("ex-vi-compat")
    assert await run(ps)
    assert not ps[0].selected and ps[0].note == "conflicts with installed vi"


async def test_reverse_conflict_via_provides(fake):
    fake.qi = blk("jack2", conf="jack")
    fake.si = {"pipewire-jack": blk("pipewire-jack", prov="jack=1")}
    ps = pk("pipewire-jack")
    await run(ps)
    assert not ps[0].selected and "jack2" in ps[0].note


async def test_version_constraint_stripped(fake):
    fake.si = {"foo": blk("foo", conf="vi>=1.2  bar<3")}
    ps = pk("foo")
    await run(ps)
    assert not ps[0].selected and ps[0].note.endswith("vi")


async def test_requested_set_exemption(fake):
    # conflicting installed package that is itself being installed is not a conflict
    fake.qi = blk("old")
    fake.si = {"foo": blk("foo", conf="old")}
    ps = pk("foo", "old")
    await run(ps)
    assert all(p.selected for p in ps)


async def test_chunking(fake):
    names = [f"p{i}" for i in range(450)]
    ps = pk(*names)
    await run(ps)
    si = [c for c in fake.calls if c[1] == "-Si"]
    assert [len(c) - 3 for c in si] == [200, 200, 50]
    assert sum(c[1] == "-Qi" for c in fake.calls) == 1
    assert all(p.selected for p in ps)


async def test_chunk_cap(fake, monkeypatch):
    monkeypatch.setattr(I, "CONFLICT_MAX_CHUNKS", 2)
    await run(pk(*[f"p{i}" for i in range(1000)]))
    assert sum(c[1] == "-Si" for c in fake.calls) == 2


async def test_failure_is_silent_and_leaves_selection(monkeypatch):
    monkeypatch.setattr(I, "_local_argv", Fake(fail=True))
    ps = pk("pulseaudio-alsa")
    assert await run(ps) is False and ps[0].selected


async def test_si_failure(monkeypatch):
    f = Fake()
    orig = f.__call__

    async def bad(argv, *a, **k):
        return (1, "") if argv[1] == "-Si" else await orig(argv)
    monkeypatch.setattr(I, "_local_argv", bad)
    ps = pk("x")
    assert await run(ps) is False and ps[0].selected


async def test_missing_binary_is_none(monkeypatch):
    monkeypatch.setattr(I, "_local_argv", Fake(missing=True))
    assert await run(pk("x")) is None


async def test_aur_and_unrequested_untouched(fake):
    fake.si = {"a": blk("a", conf="vi")}
    ps = [I.Pkg("a", "aur", False), I.Pkg("b", "repo")]
    await run(ps)
    assert ps[0].note == "" and ps[1].selected


async def test_hostile_output(monkeypatch):
    evil = ("Name : htop\nConflicts With : \x1b[31mvi\x00  " + "x" * 100000 + "\n\n"
            "Name : not-requested\nConflicts With : vi\n\n"
            "Name : \x1b]0;evil\x07\nConflicts With : vi\n\n" + "junk\n" * 1000)

    async def fk(argv, *a, **k):
        return 0, (QI if argv[1] == "-Qi" else evil + blk("safe", conf="nothing"))
    monkeypatch.setattr(I, "_local_argv", fk)
    ps = pk("htop", "safe")
    await run(ps)
    d = {p.name: p for p in ps}
    assert d["safe"].selected and d["safe"].note == ""
    # htop's hostile entries are invalid names -> dropped; nothing outside the set changed
    assert d["htop"].selected
    assert [p.name for p in ps] == ["htop", "safe"]


async def test_hostile_installed_name_cannot_inject(monkeypatch):
    qi = "Name : evil\x1b[2J\nProvides : x\nConflicts With : htop\n\n"

    async def fk(argv, *a, **k):
        return 0, (qi if argv[1] == "-Qi" else blk("htop"))
    monkeypatch.setattr(I, "_local_argv", fk)
    ps = pk("htop")
    await run(ps)
    assert ps[0].selected   # invalid installed name block rejected entirely


async def test_note_capped_and_clean(fake):
    long = "a" * 70
    fake.qi = blk(long, prov="None", conf="None")
    fake.si = {"foo": blk("foo", conf=long)}
    ps = pk("foo")
    await run(ps)
    assert len(ps[0].note) <= 80 and "\x1b" not in ps[0].note


# ---- through scan() ----------------------------------------------------------
from tests.test_inventory_multidistro import Src, osrel, env, scan  # noqa: E402,F401


async def test_scan_applies_and_notes(env, monkeypatch):
    env.target(osrel("arch"), {"pacman"}, pacman_available="pulseaudio-alsa\nhtop\n",
               pacman_installed="")
    f = Fake(si={"pulseaudio-alsa": blk("pulseaudio-alsa", conf="pulseaudio")})
    monkeypatch.setattr(I, "_local_argv", f)
    src = Src(osr=osrel("arch"), bins="/usr/bin/pacman\n",
              lists={"pacman -Qqe": "pulseaudio-alsa\nhtop\n"})
    inv = await scan(src)
    d = {p.name: p for p in inv.pkgs}
    assert not d["pulseaudio-alsa"].selected and d["htop"].selected
    assert "unavailable" not in inv.pkg_note


async def test_scan_failure_note(env, monkeypatch):
    env.target(osrel("arch"), {"pacman"}, pacman_available="htop\n")
    monkeypatch.setattr(I, "_local_argv", Fake(fail=True))
    src = Src(osr=osrel("arch"), bins="/usr/bin/pacman\n", lists={"pacman -Qqe": "htop\n"})
    inv = await scan(src)
    assert inv.pkgs[0].selected and "conflict check unavailable" in inv.pkg_note


async def test_scan_missing_binary_silent(env, monkeypatch):
    env.target(osrel("arch"), {"pacman"}, pacman_available="htop\n")
    monkeypatch.setattr(I, "_local_argv", Fake(missing=True))
    src = Src(osr=osrel("arch"), bins="/usr/bin/pacman\n", lists={"pacman -Qqe": "htop\n"})
    inv = await scan(src)
    assert "unavailable" not in inv.pkg_note


async def test_scan_non_pacman_target_skips(env, monkeypatch):
    env.target(osrel("debian", "", "Debian"), {"apt-get"}, apt_available="htop\n")
    f = Fake()
    monkeypatch.setattr(I, "_local_argv", f)
    src = Src(osr=osrel("debian"), bins="/usr/bin/apt-get\n", lists={"apt-mark showmanual": "htop\n"})
    await scan(src)
    assert f.calls == []


async def test_scan_generic_target_skips(env, monkeypatch):
    env.target(osrel("plan9"), set())
    f = Fake()
    monkeypatch.setattr(I, "_local_argv", f)
    await scan(Src(osr=osrel("arch"), bins="/usr/bin/pacman\n"))
    assert f.calls == []


async def test_local_argv_missing_binary_and_no_shell():
    assert await I._local_argv(["definitely-not-a-binary-xyz", "a"]) is None
    r = await I._local_argv(["echo", "-n", "a;b $(x)"])
    assert r == (0, "a;b $(x)")
    r = await I._local_argv(["yes"], timeout=0.5, max_bytes=1000)
    assert r[0] == 124 and len(r[1]) <= 1000
