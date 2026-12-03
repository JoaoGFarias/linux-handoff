"""Tests for artix_migrate.distros: backends, profiles, os-release parsing, detection, config."""
import re

import pytest

from artix_migrate import distros as d
from artix_migrate.distros import (BACKENDS, Config, ConfigError, OSProfile, get_profile,
                                   list_profiles, load_config, parse_os_release,
                                   detect_profile, resolve_profiles)

BACKEND_IDS = ["pacman", "apt", "dnf", "zypper", "apk", "xbps"]


# ---------------------------------------------------------------- backends
def test_backend_ids():
    assert sorted(BACKENDS) == sorted(BACKEND_IDS)


@pytest.mark.parametrize("bid,prefix", [
    ("pacman", ["sudo", "pacman", "-S", "--needed", "--"]),
    ("apt", ["sudo", "apt-get", "install", "-y", "--"]),
    ("dnf", ["sudo", "dnf", "install", "-y", "--"]),
    ("zypper", ["sudo", "zypper", "--non-interactive", "install", "--"]),
    ("apk", ["sudo", "apk", "add", "--"]),
    ("xbps", ["sudo", "xbps-install", "-y", "--"]),
])
def test_install_argv_shape(bid, prefix):
    cmds = BACKENDS[bid].install_argv(["git", "neovim"])
    assert cmds == [prefix + ["git", "neovim"]]


@pytest.mark.parametrize("bid", BACKEND_IDS)
def test_install_argv_empty_and_dedup_and_chunk(bid):
    b = BACKENDS[bid]
    assert b.install_argv([]) == []
    assert b.install_argv(["git", "git"])[0][-1:] == ["git"]
    assert len(b.install_argv(["git", "git"])[0]) == len(b.install_argv(["git"])[0])
    names = [f"pkg{i}" for i in range(450)]
    cmds = b.install_argv(names)
    assert len(cmds) >= 2
    flat = [a for c in cmds for a in c[len(b.install_prefix):]]
    assert flat == names


@pytest.mark.parametrize("bid", BACKEND_IDS)
@pytest.mark.parametrize("bad", ["-rf", "--root=/x", "-Syu", "", "a b", "a;b", "a\nb", "$(id)",
                                 "`id`", "a|b", "a/b", "@group", "x" * 300, "pkg\x00", "-"])
def test_install_argv_rejects_hostile(bid, bad):
    if bid == "pacman" and bad == "@group":
        pytest.skip("'@' is legal in pacman names and not special to pacman")
    with pytest.raises(ValueError):
        BACKENDS[bid].install_argv(["git", bad])


@pytest.mark.parametrize("bid", BACKEND_IDS)
def test_dash_name_never_an_option(bid):
    b = BACKENDS[bid]
    assert not b.name_re.fullmatch("-foo")
    assert "--" in b.install_prefix


NAME_TABLE = {
    "pacman": (["git", "neovim", "lib32-glibc", "python-pip", "gtk3", "c++utils", "a@b", "x11_y"],
               ["Git", "-a", ".a", "a b", "a;b", "a/b", "", "a:b", "é"]),
    "apt": (["git", "g++", "libstdc++6", "python3.12", "libc6-dev", "gcc-12-base", "7zip", "x+y"],
            ["Git", "-a", "a", ".a", "+a", "a_b", "a b", "a:i386", ""]),
    "dnf": (["git", "NetworkManager", "python3-pip", "gcc-c++", "libX11", "perl-Foo_Bar", "a+b", "_x"],
            ["-a", ".a", "@core", "a b", "a;b", "a/b", "", "a=1"]),
    "zypper": (["git", "NetworkManager", "libstdc++6", "patterns-base", "openSUSE-release"],
               ["-a", ".a", "@x", "a b", "a|b", "", "a>1"]),
    "apk": (["git", "libstdc++", "py3-pip", "Foo", "a+b", "gcc.1"],
            ["-a", ".a", "a=1.0", "a>2", "a~1", "a b", "", "a/b"]),
    "xbps": (["git", "libstdc++", "python3-pip", "NetworkManager", "a+b"],
             ["-a", ".a", "a>=1", "a b", "", "a/b", "a;b"]),
}


@pytest.mark.parametrize("bid", BACKEND_IDS)
def test_name_re_tables(bid):
    good, bad = NAME_TABLE[bid]
    b = BACKENDS[bid]
    for n in good:
        assert b.name_re.fullmatch(n), n
    for n in bad:
        assert not b.name_re.fullmatch(n), n


SYSTEM_TABLE = {
    "pacman": (["linux", "linux-lts", "linux-headers", "linux-firmware", "grub", "efibootmgr", "base",
                "base-devel", "intel-ucode", "networkmanager", "openrc", "elogind", "artix-keyring",
                "foo-openrc"], ["git", "neovim", "linux-tools-foo", "firefox"]),
    "apt": (["linux-image-6.1.0-18-amd64", "linux-image-generic", "linux-headers-generic", "grub-efi-amd64",
             "grub-pc", "shim-signed", "systemd", "systemd-sysv", "init", "linux-firmware",
             "network-manager", "initramfs-tools", "intel-microcode", "efibootmgr", "base-files"],
            ["git", "neovim", "linux-sound-base-foo", "firefox", "libsystemd-dev-extra"]),
    "dnf": (["kernel", "kernel-core", "kernel-modules", "kernel-devel", "grub2-efi-x64", "shim-x64",
             "systemd", "systemd-udev", "dracut", "NetworkManager", "linux-firmware", "basesystem",
             "fedora-release", "rocky-release", "efibootmgr"], ["git", "neovim", "firefox", "kernelshark"]),
    "zypper": (["kernel-default", "kernel-firmware", "grub2", "grub2-x86_64-efi", "shim", "systemd",
                "dracut", "NetworkManager", "openSUSE-release", "patterns-base-base", "efibootmgr"],
               ["git", "neovim", "firefox"]),
    "apk": (["linux-lts", "linux-virt", "linux-firmware-none", "alpine-base", "alpine-baselayout", "openrc",
             "busybox", "musl", "grub", "grub-efi", "syslinux", "mkinitfs", "apk-tools"],
            ["git", "neovim", "firefox"]),
    "xbps": (["linux", "linux6.6", "linux6.6-headers", "linux-headers", "linux-firmware",
              "linux-firmware-amd", "base-system", "base-files", "grub", "grub-x86_64-efi", "runit",
              "runit-void", "void-repo-nonfree", "dracut", "efibootmgr", "eudev", "xbps"],
             ["git", "neovim", "firefox"]),
}


@pytest.mark.parametrize("bid", BACKEND_IDS)
def test_system_re_tables(bid):
    yes, no = SYSTEM_TABLE[bid]
    b = BACKENDS[bid]
    for n in yes:
        assert b.is_system(n), n
    for n in no:
        assert not b.is_system(n), n


def test_pacman_system_matches_legacy_artix_re():
    from artix_migrate.inventory import ARTIX_RE
    for n in ["linux", "linux-zen", "base", "git", "s6-rc", "foo-runit", "dinit", "66", "neovim"]:
        assert BACKENDS["pacman"].is_system(n) == bool(ARTIX_RE.search(n)), n


@pytest.mark.parametrize("bid", BACKEND_IDS)
def test_commands_are_nonempty_posix_text(bid):
    b = BACKENDS[bid]
    for c in (b.explicit_cmd, b.available_cmd, b.installed_cmd):
        assert c and "\x00" not in c and "bash" not in c
    assert isinstance(b.foreign_cmd, str)
    assert b.binaries


def test_pacman_specifics():
    b = BACKENDS["pacman"]
    assert "pacman -Qqe" in b.explicit_cmd
    assert "pacman -Qqm" in b.foreign_cmd
    assert b.foreign_helpers == ("yay", "paru")
    assert all(BACKENDS[x].foreign_helpers == () and BACKENDS[x].foreign_cmd == ""
               for x in BACKEND_IDS if x not in ("pacman",))


def test_source_cmds_are_read_only():
    for b in BACKENDS.values():
        for c in (b.explicit_cmd, b.foreign_cmd):
            for bad in (" install", " remove", " rm ", "> /", ">>", "sudo", "-S ", "refresh"):
                assert bad not in c.replace("2>/dev/null", "").replace(">/dev/null", ""), (b.id, c)


# ---------------------------------------------------------------- profiles
BUILTIN = ["arch", "artix", "omarchy", "manjaro", "endeavouros", "cachyos", "debian", "ubuntu",
           "linuxmint", "pop", "fedora", "rhel", "opensuse", "alpine", "void", "generic"]


def test_builtin_profiles_present():
    ids = [p.id for p in list_profiles()]
    for i in BUILTIN:
        assert i in ids
    assert len(ids) == len(set(ids))


def test_profile_families_and_backends():
    exp = {"arch": ("arch", "pacman"), "artix": ("arch", "pacman"), "omarchy": ("arch", "pacman"),
           "manjaro": ("arch", "pacman"), "endeavouros": ("arch", "pacman"), "cachyos": ("arch", "pacman"),
           "debian": ("debian", "apt"), "ubuntu": ("debian", "apt"), "linuxmint": ("debian", "apt"),
           "pop": ("debian", "apt"), "fedora": ("rhel", "dnf"), "rhel": ("rhel", "dnf"),
           "opensuse": ("suse", "zypper"), "alpine": ("alpine", "apk"), "void": ("void", "xbps")}
    for pid, (fam, be) in exp.items():
        p = get_profile(pid)
        assert p.backend is BACKENDS[be], pid
        assert p.name and p.init_hint
    assert get_profile("fedora").family in ("rhel", "fedora")
    g = get_profile("generic")
    assert g.backend is None and g.family == "generic"
    assert g.is_system("linux") is False


def test_omarchy_managed_config_moved_here():
    p = get_profile("omarchy")
    assert {"hypr", "waybar", "walker", "starship.toml"} <= p.managed_config
    assert isinstance(p.managed_config, frozenset)
    assert p.managed_note == "managed by Omarchy"
    assert get_profile("arch").managed_config == frozenset()
    assert ".cargo" in p.reinstall and ".nvm" in p.reinstall
    from artix_migrate.inventory import OMARCHY_CONFIG
    assert set(OMARCHY_CONFIG) <= p.managed_config


def test_profile_is_system_uses_extra():
    assert get_profile("linuxmint").is_system("mint-meta-cinnamon")
    assert get_profile("manjaro").is_system("mhwd")
    assert get_profile("debian").is_system("linux-image-amd64")
    assert not get_profile("debian").is_system("git")


def test_get_profile_unknown_lists_valid():
    with pytest.raises(ValueError) as e:
        get_profile("nope")
    assert "arch" in str(e.value) and "nope" in str(e.value)
    with pytest.raises(ValueError):
        get_profile("x" * 10000)


def test_profiles_frozen():
    with pytest.raises(Exception):
        get_profile("arch").id = "x"  # type: ignore[misc]


# ---------------------------------------------------------------- os-release parsing
def test_parse_basic():
    r = parse_os_release('NAME="Arch Linux"\nID=arch\n# c\nID_LIKE=\'a b\'\n  \nnonsense\n=x\nA B=c\n')
    assert r["NAME"] == "Arch Linux" and r["ID"] == "arch" and r["ID_LIKE"] == "a b"
    assert "nonsense" not in r and "A B" not in r


def test_parse_no_trailing_newline_and_crlf_and_dupes():
    r = parse_os_release('ID=first\r\nID="second"\r\nNAME=x')
    assert r["ID"] == "second" and r["NAME"] == "x"


def test_parse_controls_and_nul():
    r = parse_os_release('ID=ar\x00ch\nNAME="a\x1b[31mred"\nPRETTY_NAME="x‮y"\n')
    for v in r.values():
        assert not re.search("[\x00-\x08\x0b-\x1f\x7f‮]", v)


def test_parse_huge_input_bounded():
    big = "ID=arch\n" + ("X=" + "a" * 1000 + "\n") * 100000
    r = parse_os_release(big)
    assert r["ID"] == "arch"
    assert len(r) <= 300
    assert all(len(v) <= 256 for v in r.values())
    r2 = parse_os_release("PRETTY_NAME=" + "b" * 10_000_000)
    assert len(r2.get("PRETTY_NAME", "")) <= 256
    assert parse_os_release("") == {}
    assert parse_os_release(None) == {}  # type: ignore[arg-type]


def test_parse_unterminated_quote_and_inline_comment():
    assert parse_os_release('NAME="abc\n')["NAME"] == "abc"
    assert parse_os_release("ID=arch # comment\n")["ID"] == "arch"
    assert parse_os_release('NAME="a \\"q\\" b"\n')["NAME"] == 'a "q" b'


# ---------------------------------------------------------------- detection fixtures
FIX = {
    "arch": 'NAME="Arch Linux"\nPRETTY_NAME="Arch Linux"\nID=arch\nBUILD_ID=rolling\n',
    "artix": 'NAME="Artix Linux"\nPRETTY_NAME="Artix Linux"\nID=artix\nBUILD_ID=rolling\n',
    "manjaro": 'NAME="Manjaro Linux"\nPRETTY_NAME="Manjaro Linux"\nID=manjaro\nID_LIKE=arch\nBUILD_ID=rolling\n',
    "endeavouros": 'NAME="EndeavourOS"\nPRETTY_NAME="EndeavourOS"\nID=endeavouros\nID_LIKE=arch\n',
    "cachyos": 'NAME="CachyOS Linux"\nPRETTY_NAME="CachyOS Linux"\nID=cachyos\nID_LIKE=arch\n',
    "debian": 'PRETTY_NAME="Debian GNU/Linux 12 (bookworm)"\nNAME="Debian GNU/Linux"\nVERSION_ID="12"\n'
              'VERSION_CODENAME=bookworm\nID=debian\nHOME_URL="https://www.debian.org/"\n',
    "ubuntu": 'PRETTY_NAME="Ubuntu 24.04.1 LTS"\nNAME="Ubuntu"\nVERSION_ID="24.04"\nID=ubuntu\nID_LIKE=debian\n'
              'UBUNTU_CODENAME=noble\n',
    "linuxmint": 'NAME="Linux Mint"\nVERSION="22 (Wilma)"\nID=linuxmint\nID_LIKE="ubuntu debian"\n'
                 'PRETTY_NAME="Linux Mint 22"\n',
    "pop": 'NAME="Pop!_OS"\nVERSION="22.04 LTS"\nID=pop\nID_LIKE="ubuntu debian"\nPRETTY_NAME="Pop!_OS 22.04 LTS"\n',
    "fedora": 'NAME="Fedora Linux"\nVERSION="40 (Workstation Edition)"\nID=fedora\nVERSION_ID=40\n',
    "rhel": 'NAME="Rocky Linux"\nVERSION="9.4 (Blue Onyx)"\nID="rocky"\nID_LIKE="rhel centos fedora"\n'
            'VERSION_ID="9.4"\n',
    "opensuse": 'NAME="openSUSE Leap"\nVERSION="15.6"\nID="opensuse-leap"\nID_LIKE="suse opensuse"\n',
    "alpine": 'NAME="Alpine Linux"\nID=alpine\nVERSION_ID=3.20.3\nPRETTY_NAME="Alpine Linux v3.20"\n',
    "void": 'NAME="Void"\nID="void"\nPRETTY_NAME="Void Linux"\nHOME_URL="https://voidlinux.org/"\n',
}


@pytest.mark.parametrize("pid", sorted(FIX))
def test_detect_real_fixtures(pid):
    assert detect_profile(FIX[pid]).id == pid


@pytest.mark.parametrize("osid,exp", [
    ("almalinux", "rhel"), ("centos", "rhel"), ("rhel", "rhel"), ("ol", "rhel"),
    ("opensuse-tumbleweed", "opensuse"), ("sles", "opensuse"), ("omarchy", "omarchy"),
])
def test_detect_more_ids(osid, exp):
    assert detect_profile(f"ID={osid}\n").id == exp


def test_detect_id_like_chains():
    assert detect_profile("ID=garuda\nID_LIKE=arch\n").id == "arch"
    assert detect_profile('ID=zorin\nID_LIKE="ubuntu debian"\n').id == "ubuntu"
    assert detect_profile('ID=kali\nID_LIKE=debian\n').id == "debian"
    assert detect_profile('ID=nobara\nID_LIKE="rhel centos fedora"\n').id == "rhel"
    assert detect_profile('ID=weird\nID_LIKE="foo suse"\n').id == "opensuse"
    assert detect_profile('ID=mystery\nID_LIKE="fedora"\n').id == "fedora"


def test_detect_omarchy_hint():
    assert detect_profile(FIX["arch"], omarchy=True).id == "omarchy"
    assert detect_profile(FIX["debian"], omarchy=True).id == "debian"


def test_detect_binary_fallback_and_generic():
    assert detect_profile("ID=mystery\n", {"apk", "ls"}).id == "alpine"
    assert detect_profile("", {"pacman"}).id == "arch"
    assert detect_profile("", {"apt-get"}).id == "debian"
    assert detect_profile("", {"dnf"}).id == "fedora"
    assert detect_profile("", {"zypper"}).id == "opensuse"
    assert detect_profile("", {"xbps-install"}).id == "void"
    assert detect_profile("ID=mystery\n", {"ls"}).id == "generic"
    assert detect_profile("ID=mystery\n").id == "generic"
    # ID beats binaries
    assert detect_profile("ID=debian\n", {"pacman"}).id == "debian"


@pytest.mark.parametrize("text", ["ID=" + "a" * 100000, "ID=\x00\x00", "ID=../../etc", "ID=\x1b]0;x\x07",
                                  "ID=$(id)\nID_LIKE=;rm -rf /", "\xff\xfe", "ID_LIKE=" + "x " * 50000,
                                  None, 123, b"ID=arch"])
def test_detect_hostile_never_raises(text):
    p = detect_profile(text, {"weird"})  # type: ignore[arg-type]
    assert isinstance(p, OSProfile)


# ---------------------------------------------------------------- config
def w(tmp_path, text):
    p = tmp_path / "config.toml"
    p.write_text(text)
    return p


def test_config_default_path_xdg(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "x"))
    assert d.default_config_path() == tmp_path / "x" / "artix-migrate" / "config.toml"
    monkeypatch.delenv("XDG_CONFIG_HOME")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert d.default_config_path() == tmp_path / ".config" / "artix-migrate" / "config.toml"
    monkeypatch.setenv("XDG_CONFIG_HOME", "relative/path")  # spec: must be absolute, else ignored
    assert d.default_config_path() == tmp_path / ".config" / "artix-migrate" / "config.toml"


def test_config_missing_is_defaults(tmp_path, monkeypatch):
    c = load_config(tmp_path / "nope.toml")
    assert c == Config()
    assert c.source_os == "auto" and c.target_os == "auto" and c.profiles == ()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert load_config() == Config()


def test_config_basic(tmp_path):
    c = load_config(w(tmp_path, '[source]\nos="artix"\n[target]\nos="omarchy"\n'))
    assert (c.source_os, c.target_os) == ("artix", "omarchy")


def test_config_custom_profile(tmp_path):
    c = load_config(w(tmp_path, '''
[target]
os = "mydistro"
[[profile]]
id = "mydistro"
name = "My Distro"
backend = "apt"
managed_config = ["foo", "bar"]
reinstall = [".mything"]
extra_system_re = "^mydistro-"
'''))
    assert c.target_os == "mydistro"
    p = c.profiles[0]
    assert p.backend is BACKENDS["apt"] and p.family == "debian"
    assert p.managed_config == {"foo", "bar"}
    assert ".mything" in p.reinstall and ".cargo" in p.reinstall
    assert p.is_system("mydistro-base") and p.is_system("linux-image-amd64") and not p.is_system("git")
    assert get_profile("mydistro", c.profiles) is p
    assert "mydistro" in [x.id for x in list_profiles(c.profiles)]


def test_config_profile_without_backend_is_generic(tmp_path):
    c = load_config(w(tmp_path, '[[profile]]\nid="x1"\n'))
    assert c.profiles[0].backend is None and c.profiles[0].family == "generic"


@pytest.mark.parametrize("text", [
    "[source\n", "os = = 1", '[source]\nos = 5\n', '[source]\nos = "Bad ID!"\n',
    '[source]\nos = "nonexistent"\n', '[source]\nos = "../x"\n', 'source = 3\n',
    '[[profile]]\nname="x"\n', '[[profile]]\nid="UPPER"\n', '[[profile]]\nid="' + "a" * 33 + '"\n',
    '[[profile]]\nid="a"\nbackend="rpm"\n', '[[profile]]\nid="a"\nbackend=3\n',
    '[[profile]]\nid="a"\nextra_system_re="("\n',
    '[[profile]]\nid="a"\nextra_system_re="' + "a" * 500 + '"\n',
    '[[profile]]\nid="a"\nextra_system_re="(a+)+$"\n',
    '[[profile]]\nid="a"\nextra_system_re="(a*)*b"\n',
    '[[profile]]\nid="a"\nextra_system_re="(?=a)b"\n',
    '[[profile]]\nid="a"\nextra_system_re="(a)\\\\1"\n',
    '[[profile]]\nid="a"\nmanaged_config=["a/b"]\n', '[[profile]]\nid="a"\nmanaged_config=[".."]\n',
    '[[profile]]\nid="a"\nmanaged_config=[""]\n', '[[profile]]\nid="a"\nmanaged_config=[1]\n',
    '[[profile]]\nid="a"\nmanaged_config="x"\n', '[[profile]]\nid="a"\nreinstall=["a\\\\b"]\n',
    '[[profile]]\nid="a"\nmanaged_config=[' + ",".join(f'"d{i}"' for i in range(300)) + ']\n',
    '[[profile]]\nid="a"\n[[profile]]\nid="a"\n',
    '[[profile]]\nid="a"\nbogus=1\n',
    '[source]\nos="auto"\nbogus=1\n',
    "profile = 3\n",
])
def test_config_bad_inputs_raise_configerror(tmp_path, text):
    with pytest.raises(ConfigError) as e:
        load_config(w(tmp_path, text))
    assert str(e.value)


def test_config_non_utf8_oversize_and_directory(tmp_path):
    p = tmp_path / "c.toml"
    p.write_bytes(b"\xff\xfe\x00bad")
    with pytest.raises(ConfigError):
        load_config(p)
    p.write_text("# " + "x" * 200000 + "\n")
    with pytest.raises(ConfigError):
        load_config(p)
    with pytest.raises(ConfigError):
        load_config(tmp_path)


def test_config_error_mentions_path(tmp_path):
    p = w(tmp_path, "[source\n")
    with pytest.raises(ConfigError) as e:
        load_config(p)
    assert str(p) in str(e.value)


def test_config_override_builtin_allowed(tmp_path):
    c = load_config(w(tmp_path, '[[profile]]\nid="omarchy"\nbackend="pacman"\nmanaged_config=["only"]\n'))
    assert get_profile("omarchy", c.profiles).managed_config == {"only"}
    assert get_profile("omarchy").managed_config != {"only"}


# ---------------------------------------------------------------- resolve
def test_resolve_precedence():
    det_s, det_t = get_profile("debian"), get_profile("fedora")
    cfg = Config(source_os="artix", target_os="omarchy")
    s, t = resolve_profiles("alpine", None, cfg, det_s, det_t)
    assert (s.id, t.id) == ("alpine", "omarchy")            # cli > config
    s, t = resolve_profiles(None, "void", cfg, det_s, det_t)
    assert (s.id, t.id) == ("artix", "void")
    s, t = resolve_profiles(None, None, Config(), det_s, det_t)
    assert (s.id, t.id) == ("debian", "fedora")             # detected
    s, t = resolve_profiles("auto", "auto", cfg, det_s, det_t)
    assert (s.id, t.id) == ("debian", "fedora")             # "auto" CLI means detect, beats config
    s, t = resolve_profiles(None, None, Config(source_os="auto"), None, None)
    assert (s.id, t.id) == ("generic", "generic")


def test_resolve_custom_and_unknown(tmp_path):
    c = load_config(w(tmp_path, '[[profile]]\nid="mine"\nbackend="dnf"\n'))
    s, _ = resolve_profiles("mine", None, c, get_profile("arch"), get_profile("arch"))
    assert s.id == "mine"
    with pytest.raises(ValueError):
        resolve_profiles("bogus", None, Config(), get_profile("arch"), get_profile("arch"))
