"""OS-aware UI: Connect selects, scan wiring, no hard-coded distro names on Select/Review."""
import pytest
from textual.widgets import Button, Input, Select, TabbedContent

import artix_migrate.inventory as inventory
from artix_migrate import distros
from artix_migrate.app import MigrateApp
from artix_migrate.inventory import Inventory, Item, Pkg, Repo
from artix_migrate.screens import connect as C
from artix_migrate.screens.connect import ConnectScreen, ScanScreen
from artix_migrate.screens.select import ReviewModal, SelectScreen

from .test_ui_untrusted import screen_text


class FakeConn:
    def __init__(self, host="", user="", port=22, password="", local=False):
        self.host, self.local = host, local

    async def hostkey_status(self):
        return "SHA256:x", True

    async def trust_hostkey(self): ...
    async def connect(self): ...
    async def close(self): ...
    async def run(self, *a, **k):
        return 0, ""


def _inv(src="debian", tgt="fedora", note=""):
    inv = Inventory(home="/home/u", hostname="box", distro="Some Distro", kernel="6.1", init="systemd")
    for g in ("folders", "dotfiles", "config", "appdata", "secrets"):
        inv.items.append(Item(g, "thing", "/home/u/x", True, 5, True, note="n"))
    inv.pkgs.append(Pkg("abc", "repo"))
    inv.repos.append(Repo("/home/u/r", 1, 0, 1, 0))
    inv.services = "## systemd\nsshd"
    inv.pkgs_skipped = ["linux-image"]
    inv.source, inv.target = distros.get_profile(src), distros.get_profile(tgt)
    inv.pkg_note = note
    return inv


# ---------------------------------------------------------------- Connect
async def test_connect_selects_populated_default_auto():
    app = MigrateApp(demo=False)
    async with app.run_test(size=(120, 40)) as pilot:
        s = app.screen
        assert isinstance(s, ConnectScreen)
        for sid in ("#source-os", "#target-os"):
            sel = s.query_one(sid, Select)
            assert sel.value == "auto"
            vals = [v for _, v in sel._options]
            assert vals[0] == Select.BLANK or "auto" in vals
            assert {"auto", "debian", "fedora", "omarchy"} <= {str(v) for v in vals}


async def test_connect_defaults_from_app_and_config():
    app = MigrateApp(demo=False)
    app.config = distros.Config("alpine", "void")
    app.source_os = "debian"      # CLI beats config
    async with app.run_test(size=(120, 40)) as pilot:
        s = app.screen
        assert s.query_one("#source-os", Select).value == "debian"
        assert s.query_one("#target-os", Select).value == "void"


async def test_connect_custom_profile_listed():
    app = MigrateApp(demo=False)
    prof = distros.OSProfile("mydistro", "My Distro", "debian", distros.BACKENDS["apt"])
    app.config = distros.Config("mydistro", "auto", (prof,))
    async with app.run_test(size=(120, 40)) as pilot:
        sel = app.screen.query_one("#source-os", Select)
        assert sel.value == "mydistro"


async def test_connect_fits_80x24():
    app = MigrateApp(demo=False)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        s = app.screen
        for sid in ("#host", "#port", "#user", "#password", "#source-os", "#target-os", "#connect"):
            r = s.query_one(sid).region
            assert r.y >= 0 and r.bottom <= 24 and r.right <= 80, (sid, r)


async def test_chosen_os_goes_to_app_and_scan(monkeypatch):
    monkeypatch.setattr(C, "Conn", FakeConn)
    got = {}

    async def fake_scan(conn, report, **kw):
        got.update(kw)
        return _inv()
    monkeypatch.setattr(inventory, "scan", fake_scan)
    app = MigrateApp(demo=False)
    app.config = distros.Config("alpine", "auto")
    async with app.run_test(size=(120, 40)) as pilot:
        s = app.screen
        s.query_one("#host", Input).value = "10.0.0.9"
        s.query_one("#user", Input).value = "bob"
        s.query_one("#source-os", Select).value = "ubuntu"
        s.query_one("#target-os", Select).value = "auto"
        await pilot.pause()
        await pilot.click("#connect")
        for _ in range(30):
            await pilot.pause(0.1)
            if isinstance(app.screen, SelectScreen):
                break
        assert (app.source_os, app.target_os) == ("ubuntu", "auto")
        assert got == {"source_os": "ubuntu", "target_os": "auto", "config": app.config}
        assert isinstance(app.screen, SelectScreen)


# ---------------------------------------------------------------- Select / Review
FORBIDDEN = ("Artix", "Omarchy", "pacman", "AUR", "yay")


async def _all_text(app, pilot):
    out = []
    await app.push_screen(SelectScreen())
    await pilot.pause()
    tabs = app.screen.query_one("#tabs", TabbedContent)
    for tid in ("overview", "folders", "dotfiles", "config", "appdata", "secrets", "packages", "git"):
        tabs.active = f"tab-{tid}"
        await pilot.pause(0.1)
        out.append(screen_text(app)[0])
    await pilot.click("#go")
    await pilot.pause(0.2)
    assert isinstance(app.screen, ReviewModal)
    out.append(screen_text(app)[0])
    return "\n".join(out)


async def test_no_hardcoded_distro_strings_debian_to_fedora():
    app = MigrateApp(demo=True)
    async with app.run_test(size=(200, 60)) as pilot:
        app.inv = _inv("debian", "fedora", note="3 packages have no Fedora equivalent")
        app.chosen_items, app.chosen_pkgs = list(app.inv.items), list(app.inv.pkgs)
        txt = await _all_text(app, pilot)
        for w in FORBIDDEN:
            assert w not in txt, w
        assert "Debian" in txt and "Fedora" in txt
        assert "3 packages have no Fedora equivalent" in txt
        assert "system-level or unavailable" in txt


async def test_omarchy_target_uses_managed_note():
    app = MigrateApp(demo=True)
    async with app.run_test(size=(200, 60)) as pilot:
        app.inv = _inv("artix", "omarchy")
        app.chosen_items, app.chosen_pkgs = list(app.inv.items), list(app.inv.pkgs)
        txt = await _all_text(app, pilot)
        assert "managed by Omarchy" in txt
        assert "Artix Linux" in txt


async def test_select_without_profiles_still_renders():
    """Older inventory (no source/target/pkg_note): fallbacks, no crash."""
    app = MigrateApp(demo=True)
    async with app.run_test(size=(200, 60)) as pilot:
        inv = _inv()
        del inv.source, inv.target
        del inv.pkg_note
        app.inv = inv
        app.chosen_items, app.chosen_pkgs = list(inv.items), list(inv.pkgs)
        await app.push_screen(SelectScreen())
        await pilot.pause()
        assert app.is_running
