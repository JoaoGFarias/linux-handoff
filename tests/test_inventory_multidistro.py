"""Multi-distro inventory: source/target detection, per-backend package listing, notes."""
import pytest

from artix_migrate import distros as D
from artix_migrate import inventory as I
from artix_migrate.conn import Conn
from artix_migrate.distros import Config, get_profile


def osrel(id_, like="", pretty="X"):
    return f'ID={id_}\nID_LIKE="{like}"\nPRETTY_NAME="{pretty}"\n'


class Src(Conn):
    """Fake SOURCE: answers by command text, records every command run."""
    def __init__(self, osr="", bins="", comm="systemd", lists=None, rc_service=1, probe=""):
        super().__init__(local=True)
        self.osr, self.bins, self.comm, self.lists = osr, bins, comm, lists or {}
        self.rc_service, self.probe, self.cmds = rc_service, probe, []

    async def run(self, cmd, timeout=120):
        self.cmds.append(cmd)
        if cmd.startswith("printf"):
            return 0, f"/home/u\nbox\nGNU/Linux\n6.1\n{self.comm}\n"
        if cmd == I.OSREL_CMD:
            return 0, self.osr
        if cmd == I.BINARIES_CMD:
            return 0, self.bins
        if cmd == "command -v rc-service":
            return self.rc_service, ""
        if cmd == I.INIT_PROBE_CMD:
            return 0, self.probe
        if cmd in self.lists:
            return 0, self.lists[cmd]
        return 0, ""

    async def records(self, cmd):
        return
        yield


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Local TARGET is configurable: env.target(osrel_text, cmds, omarchy=False)."""
    monkeypatch.setenv("HOME", str(tmp_path))
    state = {"osr": osrel("arch"), "cmds": {"pacman"}, "om": False, "local": {}, "ran": []}

    async def fake_local(cmd):
        state["ran"].append(cmd)
        return state["local"].get(cmd, "")
    monkeypatch.setattr(I, "_local", fake_local)

    async def no_argv(argv, *a, **k):
        return None   # never run the real pacman from tests
    monkeypatch.setattr(I, "_local_argv", no_argv)
    monkeypatch.setattr(I, "_local_os_release", lambda: state["osr"])
    monkeypatch.setattr(I, "_local_cmds", lambda: set(state["cmds"]))
    monkeypatch.setattr(I, "_local_omarchy", lambda: state["om"])

    class E:
        s = state

        @staticmethod
        def target(osr, cmds, **local):
            state["osr"], state["cmds"] = osr, set(cmds)
            for k, v in local.items():
                state["local"][getattr(D.BACKENDS[k.split("_")[0]], k.split("_")[1] + "_cmd")] = v
    return E


async def scan(conn, **kw):
    return await I.scan(conn, lambda *a: None, **kw)


# ---- source backends -----------------------------------------------------
SOURCES = [
    ("debian", "apt", "debian", "apt-mark showmanual", "vim\nlibfoo1+x\n"),
    ("fedora", "dnf", "rhel", None, "vim\nbash-completion\n"),
    ("opensuse-tumbleweed", "zypper", "suse", None, "vim\nlibfoo2\n"),
    ("alpine", "apk", "alpine", "sed 's/[=<>~].*//' /etc/apk/world", "vim\nmusl-utils\n"),
    ("void", "xbps", "void", None, "vim\nxtools\n"),
    ("arch", "pacman", "arch", "pacman -Qqe", "vim\nyay-bin\n"),
]


@pytest.mark.parametrize("osid,bid,fam,_cmd,out", SOURCES)
async def test_each_source_backend_detected_and_queried(env, osid, bid, fam, _cmd, out):
    b = D.BACKENDS[bid]
    env.target(osrel("arch"), {"pacman"}, **{"pacman_available": "vim\nyay-bin\nlibfoo1+x\n"})
    src = Src(osr=osrel(osid), bins=f"/usr/bin/{b.binaries[0]}\n", lists={b.explicit_cmd: out})
    inv = await scan(src)
    assert inv.source.backend is b and inv.source.family == fam
    assert b.explicit_cmd in src.cmds
    assert "vim" in inv.explicit_raw
    assert inv.target.family == "arch"
    if fam != "arch":
        assert "cross-distro" in inv.pkg_note and "literally" in inv.pkg_note
        assert [p.name for p in inv.pkgs if p.name == "vim"] == ["vim"]
    else:
        assert inv.pkg_note == ""


async def test_binary_fallback_when_osrelease_missing(env):
    env.target(osrel("arch"), {"pacman"})
    inv = await scan(Src(osr="", bins="/usr/bin/apt-get\n"))
    assert inv.source.backend is D.BACKENDS["apt"]


async def test_source_commands_only_use_backend_cmds(env):
    env.target(osrel("arch"), {"pacman"})
    src = Src(osr=osrel("arch"), bins="/usr/bin/pacman\n")
    await scan(src)
    assert "pacman -Qqe" in src.cmds and "pacman -Qqm" in src.cmds
    assert not any("pacman -Slq" in c for c in src.cmds)   # local only


# ---- target backends -----------------------------------------------------
TARGETS = [("debian", "apt", ["apt-get"]), ("fedora", "dnf", ["dnf"]), ("opensuse", "zypper", ["zypper"]),
           ("alpine", "apk", ["apk"]), ("void", "xbps", ["xbps-install"]), ("arch", "pacman", ["pacman"])]


@pytest.mark.parametrize("osid,bid,cmds", TARGETS)
async def test_each_target_backend_used_locally(env, osid, bid, cmds):
    b = D.BACKENDS[bid]
    env.s["osr"], env.s["cmds"] = osrel(osid), set(cmds)
    env.s["local"] = {b.available_cmd: "vim\ngit\n", b.installed_cmd: "git\n"}
    src = Src(osr=osrel("arch"), bins="/usr/bin/pacman\n", lists={"pacman -Qqe": "vim\ngit\nnope\n"})
    inv = await scan(src)
    assert inv.target.backend is b
    assert b.available_cmd in env.s["ran"] and b.installed_cmd in env.s["ran"]
    assert [p.name for p in inv.pkgs] == ["vim"] and inv.pkgs_installed == 1
    assert "nope" in inv.pkgs_skipped
    assert ("cross-distro" in inv.pkg_note) == (bid != "pacman")


async def test_same_family_no_warning(env):
    env.target(osrel("debian"), {"apt-get"}, apt_available="vim\n")
    inv = await scan(Src(osr=osrel("ubuntu", "debian"), bins="/usr/bin/apt-get\n",
                         lists={"apt-mark showmanual": "vim\n"}))
    assert inv.pkg_note == "" and [p.name for p in inv.pkgs] == ["vim"]


# ---- generic -------------------------------------------------------------
async def test_generic_target_files_only(env):
    env.s["osr"], env.s["cmds"] = "ID=weird\n", set()
    src = Src(osr=osrel("arch"), bins="/usr/bin/pacman\n", lists={"pacman -Qqe": "vim\n"})
    inv = await scan(src)
    assert inv.target.id == "generic" and inv.pkgs == [] and inv.explicit_raw == []
    assert "files only" in inv.pkg_note and "target" in inv.pkg_note
    assert "pacman -Qqe" not in src.cmds


async def test_generic_source_files_only(env):
    env.target(osrel("arch"), {"pacman"})
    inv = await scan(Src(osr="ID=weird\n", bins=""))
    assert inv.source.id == "generic" and inv.pkgs == [] and "files only" in inv.pkg_note
    assert "source" in inv.pkg_note


# ---- precedence / omarchy ------------------------------------------------
async def test_cli_overrides_detection_and_config(env):
    env.target(osrel("arch"), {"pacman"})
    cfg = Config(source_os="void", target_os="arch")
    src = Src(osr=osrel("arch"), bins="/usr/bin/pacman\n")
    inv = await scan(src, source_os="debian", config=cfg)
    assert inv.source.id == "debian"
    inv = await scan(src, config=cfg)
    assert inv.source.id == "void"
    inv = await scan(src, source_os="auto", target_os="fedora", config=cfg)
    assert inv.source.id == "arch" and inv.target.id == "fedora"


async def test_omarchy_target_marker_and_managed_config(env, tmp_path):
    env.target(osrel("arch"), {"pacman"})
    env.s["om"] = True
    # real size scan against a real HOME with a hypr dir
    (tmp_path / ".config").mkdir()
    inv = await scan(Src(osr=osrel("arch"), bins="/usr/bin/pacman\n"))
    assert inv.target.id == "omarchy"
    env.s["om"] = False
    inv = await scan(Src(osr=osrel("arch"), bins="/usr/bin/pacman\n"))
    assert inv.target.id == "arch"


class SizeSrc(Src):
    async def records(self, cmd):
        for r in ("C\t5\td\thypr", "C\t5\td\tmyapp", "T\t9\td\t.cargo", "T\t1\td\tDocuments"):
            yield r


async def test_items_use_target_profile_notes(env):
    env.target(osrel("arch"), {"pacman"})
    env.s["om"] = True
    inv = await scan(SizeSrc(osr=osrel("arch"), bins="/usr/bin/pacman\n"))
    d = {i.name: i for i in inv.items}
    assert d["hypr"].selected is False and d["hypr"].note == "managed by Omarchy"
    assert d["myapp"].selected is True
    assert d[".cargo"].selected is False and "package manager" in d[".cargo"].note
    env.s["om"] = False
    inv = await scan(SizeSrc(osr=osrel("arch"), bins="/usr/bin/pacman\n"))
    assert {i.name: i for i in inv.items}["hypr"].selected is True


async def test_custom_profile_managed_config(env):
    p = D.OSProfile("mine", "Mine", "arch", D.BACKENDS["pacman"], managed_config=frozenset({"myapp"}),
                    managed_label="provided by Mine")
    env.target(osrel("arch"), {"pacman"})
    inv = await scan(SizeSrc(osr=osrel("arch"), bins="/usr/bin/pacman\n"), target_os="mine",
                     config=Config(profiles=(p,)))
    it = {i.name: i for i in inv.items}["myapp"]
    assert it.selected is False and it.note == "provided by Mine"


# ---- init ----------------------------------------------------------------
@pytest.mark.parametrize("comm,rc,probe,want", [
    ("systemd", 1, "", "systemd"), ("init", 0, "", "openrc"), ("runit", 1, "", "runit"),
    ("init", 1, "runit\n", "runit"), ("init", 1, "s6\n", "s6"), ("init", 1, "dinit\n", "dinit"),
    ("init", 1, "66\n", "66"), ("init", 1, "evil\x1b[2J\n", "init"), ("", 1, "", "unknown")])
async def test_init_detection(env, comm, rc, probe, want):
    env.target(osrel("arch"), {"pacman"})
    inv = await scan(Src(osr=osrel("arch"), bins="/usr/bin/pacman\n", comm=comm, rc_service=rc, probe=probe))
    assert inv.init == want


# ---- untrusted input -----------------------------------------------------
async def test_hostile_osrelease_and_names(env):
    env.target(osrel("debian"), {"apt-get"}, apt_available="vim\nok-pkg\n")
    hostile = ["--force-yes", "-oAPT::x=1", "a b", "$(reboot)", "x;rm", "vim\x1b[2J", "A" * 300, "`id`",
               "../etc", "ok-pkg", "vim"]
    src = Src(osr="ID=debian\nPRETTY_NAME=\"De\x1b]0;x\x07bian\"\n", bins="/usr/bin/apt-get\n",
              lists={"apt-mark showmanual": "\n".join(hostile) + "\n"})
    inv = await scan(src)
    assert "\x1b" not in inv.distro and "\x07" not in inv.distro
    assert {p.name for p in inv.pkgs} <= {"vim", "ok-pkg"} and {p.name for p in inv.pkgs}
    for n in [p.name for p in inv.pkgs] + inv.explicit_raw:
        assert D.BACKENDS["apt"].valid_name(n) or D.BACKENDS["debian" and "apt"].valid_name(n)
        assert not n.startswith("-") and not any(c in n for c in " $;`\x1b/")
    assert all("\x1b" not in s for s in inv.pkgs_skipped)
    D.BACKENDS["apt"].install_argv([p.name for p in inv.pkgs])  # must not raise


async def test_ansi_in_pkg_names_skipped(env):
    env.target(osrel("arch"), {"pacman"}, pacman_available="vim\n")
    inv = await scan(Src(osr=osrel("arch"), bins="/usr/bin/pacman\n",
                         lists={"pacman -Qqe": "\x1b[31mvim\x1b[0m\nvim\n"}))
    assert [p.name for p in inv.pkgs] == ["vim"]
    assert all("\x1b" not in n for n in inv.explicit_raw + inv.pkgs_skipped)


async def test_huge_lists_capped(env):
    env.target(osrel("debian"), {"apt-get"})
    big = "\n".join(f"pkg{i}" for i in range(120000))
    inv = await scan(Src(osr=osrel("debian"), bins="/usr/bin/apt-get\n", lists={"apt-mark showmanual": big}))
    assert len(inv.explicit_raw) <= I.MAX_LIST and len(inv.pkgs_skipped) <= I.MAX_LIST


async def test_empty_target_repo_list_noted(env):
    env.target(osrel("arch"), {"pacman"})
    inv = await scan(Src(osr=osrel("arch"), bins="/usr/bin/pacman\n", lists={"pacman -Qqe": "vim\n"}))
    assert "could not list" in inv.pkg_note


# ---- classify_packages ---------------------------------------------------
def test_classify_system_from_source_or_target():
    deb, arch = get_profile("debian"), get_profile("arch")
    pk, _, sk = I.classify_packages(["linux-image-amd64", "vim", "base"], [], {"vim", "base", "linux-image-amd64"},
                                    set(), deb, arch)
    assert [p.name for p in pk] == ["vim"] and set(sk) == {"linux-image-amd64", "base"}


def test_classify_foreign_needs_helper():
    pk, _, sk = I.classify_packages(["yay-bin"], ["yay-bin"], set(), set(), get_profile("arch"), get_profile("debian"))
    assert pk == [] and "yay-bin" in sk[0] and "foreign" in sk[0]
    pk, _, _ = I.classify_packages(["yay-bin"], ["yay-bin"], set(), set(), get_profile("arch"), get_profile("arch"))
    assert [(p.name, p.kind, p.selected) for p in pk] == [("yay-bin", "aur", False)]


def test_classify_uses_target_name_rules():
    # uppercase is valid for dnf, not for pacman
    pk, _, _ = I.classify_packages(["NetworkX"], [], {"NetworkX"}, set(), get_profile("arch"), get_profile("fedora"))
    assert [p.name for p in pk] == ["NetworkX"]
    pk, _, sk = I.classify_packages(["NetworkX"], [], {"NetworkX"}, set(), get_profile("fedora"), get_profile("arch"))
    assert pk == [] and sk == ["NetworkX"]


def test_aliases():
    assert I.ARTIX_RE.search("linux-lts") and ".cargo" in I.REINSTALL and "hypr" in I.OMARCHY_CONFIG
