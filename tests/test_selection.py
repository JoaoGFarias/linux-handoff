"""Saved selection: safe persistence and hostile-input-safe loading."""
import json
import os
import stat

import pytest

from linux_handoff import selection as S
from linux_handoff.inventory import Inventory, Item, Pkg


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    (tmp_path / "home").mkdir()


def make_inv(host="old"):
    inv = Inventory(home="/h", hostname=host)
    inv.items = [Item("folders", "Docs", "/h/Docs", True, selected=True),
                 Item("folders", "Music", "/h/Music", True, selected=False),
                 Item("config", "nvim", "/h/.config/nvim", True, selected=True)]
    inv.pkgs = [Pkg("vim", "repo", True), Pkg("htop", "repo", False)]
    return inv


def test_default_path_uses_xdg(tmp_path):
    assert S.default_path() == str(tmp_path / "xdg" / "linux-handoff" / "selection.json")


def test_default_path_falls_back_to_home(tmp_path, monkeypatch):
    monkeypatch.delenv("XDG_CONFIG_HOME")
    assert S.default_path() == str(tmp_path / "home" / ".config" / "linux-handoff" / "selection.json")


def test_round_trip_and_modes(tmp_path):
    p = S.save_selection(make_inv(), "inplace", host="10.0.0.2", user="bob", port=2222)
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(os.path.dirname(p)).st_mode) == 0o700
    sel = S.load_selection()
    assert sel.hostname == "old" and sel.mode == "inplace"
    assert sel.items == {"folders:Docs", "config:nvim"}
    assert sel.pkgs == {"vim"}
    assert (sel.host, sel.user, sel.port) == ("10.0.0.2", "bob", 2222)


def test_no_password_in_file():
    p = S.save_selection(make_inv(), "smart", host="h", user="u", port=22)
    assert b"password" not in open(p, "rb").read().lower()


def test_load_missing_is_none():
    assert S.load_selection() is None


def test_symlink_target_not_followed(tmp_path):
    p = S.default_path()
    os.makedirs(os.path.dirname(p), mode=0o700)
    victim = tmp_path / "victim"
    victim.write_text("keep")
    os.symlink(victim, p)
    S.save_selection(make_inv(), "smart")
    assert victim.read_text() == "keep"
    assert not os.path.islink(p)
    assert S.load_selection() is not None


def test_load_refuses_symlink(tmp_path):
    real = tmp_path / "real.json"
    real.write_text(json.dumps({"version": 1, "hostname": "old", "items": [], "pkgs": [], "mode": "smart"}))
    p = S.default_path()
    os.makedirs(os.path.dirname(p))
    os.symlink(real, p)
    assert S.load_selection() is None


def _write(raw: bytes):
    p = S.default_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        f.write(raw)


@pytest.mark.parametrize("raw", [
    b"", b"not json", b"[]", b"null", b'"x"', b"\xff\xfe\x00", b"{" * 5000,
    b'{"version": 2}', b'{"version": "1"}', b'{"version": true}',
    json.dumps({"version": 1, "hostname": 5, "items": "x"}).encode(),
    b"x" * (2 * 1024 * 1024),
    json.dumps({"version": 1, "hostname": "old", "items": [1, None, {}], "pkgs": {"a": 1},
                "mode": 7, "host": ["x"], "user": 3, "port": "22"}).encode(),
])
def test_garbage_never_raises(raw):
    _write(raw)
    sel = S.load_selection()
    if sel is not None:
        assert sel.items == set() and sel.pkgs == set()


def test_oversized_valid_json_ignored():
    big = {"version": 1, "hostname": "old", "items": ["folders:a%d" % i for i in range(200000)],
           "pkgs": [], "mode": "smart"}
    _write(json.dumps(big).encode())
    assert S.load_selection() is None


def test_hostile_keys_filtered():
    _write(json.dumps({"version": 1, "hostname": "old", "mode": "weird",
                       "items": ["folders:../../x", "folders:--overwrite", "folders:a\nb", "nocolon",
                                 "bogus:Docs", "folders:ok", "folders:a/b", ":x", "folders:" + "a" * 300],
                       "pkgs": ["vim", "--evil", "../x", "A B", "x\ny", "ok-pkg"],
                       "host": "-oProxyCommand=x", "user": "a b", "port": 99999}).encode())
    sel = S.load_selection()
    assert sel.items == {"folders:ok"}
    assert "folders:../../x" not in sel.items and "folders:a\nb" not in sel.items
    assert sel.pkgs == {"vim", "ok-pkg"}
    assert sel.mode == "smart"
    assert (sel.host, sel.user, sel.port) == ("", "", 22)


def test_hostname_mismatch_ignored():
    inv = make_inv("other")
    S.save_selection(make_inv("old"), "smart")
    sel = S.load_selection()
    r = S.apply_selection(inv, sel)
    assert r is None
    assert [i.selected for i in inv.items] == [True, False, True]


def test_apply_with_new_items():
    S.save_selection(make_inv(), "smart")
    inv = make_inv()
    inv.items.append(Item("folders", "Videos", "/h/Videos", True, selected=True))
    inv.items.append(Item("folders", "Tmp", "/h/Tmp", True, selected=False))
    inv.pkgs.append(Pkg("newpkg", "repo", True))
    sel = S.load_selection()
    sel.items = {"folders:Music", "config:nvim"}   # as if the user had ticked Music, not Docs
    sel.pkgs = set()
    r = S.apply_selection(inv, sel)
    by = {i.key: i.selected for i in inv.items}
    assert by == {"folders:Docs": False, "folders:Music": True, "config:nvim": True,
                  "folders:Videos": True, "folders:Tmp": False}
    assert {p.name: p.selected for p in inv.pkgs} == {"vim": False, "htop": False, "newpkg": True}
    assert (r.items, r.pkgs, r.new_count) == (3, 1, 2)


def test_defaults_snapshot_and_reset():
    inv = make_inv()
    d = S.snapshot_defaults(inv)
    for i in inv.items:
        i.selected = not i.selected
    for p in inv.pkgs:
        p.selected = not p.selected
    S.reset_to_defaults(inv, d)
    assert [i.selected for i in inv.items] == [True, False, True]
    assert [p.selected for p in inv.pkgs] == [True, False]


def test_clear_selection():
    p = S.save_selection(make_inv(), "smart")
    assert S.clear_selection() is True
    assert not os.path.exists(p)
    assert S.clear_selection() is False


def test_custom_path(tmp_path):
    p = str(tmp_path / "sub" / "s.json")
    assert S.save_selection(make_inv(), "smart", path=p) == p
    assert S.load_selection(path=p).hostname == "old"
    assert S.load_selection() is None


# ---- source/target OS ids (optional, untrusted) ----
def test_os_ids_roundtrip(tmp_path):
    import json
    from linux_handoff import selection as S
    from linux_handoff.inventory import Inventory
    p = str(tmp_path / "s.json")
    S.save_selection(Inventory(hostname="h"), "smart", path=p, source_os="debian", target_os="fedora")
    assert json.load(open(p))["source_os"] == "debian"
    sel = S.load_selection(p)
    assert (sel.source_os, sel.target_os) == ("debian", "fedora")


def test_old_file_without_os_ids_loads(tmp_path):
    import json
    from linux_handoff import selection as S
    p = tmp_path / "s.json"
    p.write_text(json.dumps({"version": 1, "hostname": "h", "items": [], "pkgs": []}))
    sel = S.load_selection(str(p))
    assert sel is not None and sel.source_os == "" and sel.target_os == ""


def test_hostile_os_ids_dropped(tmp_path):
    import json
    from linux_handoff import selection as S
    p = tmp_path / "s.json"
    for bad in ("../x", "A" * 100, "a b", "\x1b[2J", 5, ["debian"], None, ""):
        p.write_text(json.dumps({"version": 1, "hostname": "h", "source_os": bad, "target_os": bad}))
        sel = S.load_selection(str(p))
        assert sel is not None and sel.source_os == "" and sel.target_os == ""


def test_save_skips_invalid_os_ids(tmp_path):
    import json
    from linux_handoff import selection as S
    from linux_handoff.inventory import Inventory
    p = str(tmp_path / "s.json")
    S.save_selection(Inventory(hostname="h"), path=p, source_os="bad id", target_os="")
    d = json.load(open(p))
    assert "source_os" not in d and "target_os" not in d


def test_system_probe_hostname_without_hostname_binary(tmp_path):
    """Minimal Arch/Fedora/openSUSE images have no `hostname` binary; the probe must still name the
    host or the saved selection (matched by hostname) silently never restores."""
    import shutil
    import subprocess
    from linux_handoff.inventory import SYSTEM_CMD
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "uname").symlink_to(shutil.which("uname"))   # deliberately no `hostname`
    out = subprocess.run([shutil.which("sh"), "-c", SYSTEM_CMD], env={"PATH": str(bindir), "HOME": "/h"},
                         capture_output=True, text=True).stdout.split("\n")
    assert out[0] == "/h" and out[1].strip()
