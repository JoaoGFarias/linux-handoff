"""Hostile remote strings must render literally (no markup, no actions, no escapes)."""
import pytest
from textual.widgets import TabbedContent

from artix_migrate.app import MigrateApp
from artix_migrate.inventory import Inventory, Item, Pkg, Repo
from artix_migrate.screens.connect import ConnectScreen
from artix_migrate.screens.select import ReviewModal, SelectScreen

HOSTILE = ["foo[", "bad[/zzz]", "[link=https://x]x", "[@click=app.quit]x"]
ESCS = ["\x1b]0;PWNED", "\x1b]52;c;QUJD\x07", "\x1b[2J"]
BAD = [chr(c) for c in (*range(0, 9), *range(11, 32), 127, *range(128, 160))]


def _inv(names):
    inv = Inventory(home="/home/u", hostname=names[0], distro=names[1 % len(names)],
                    kernel=names[2 % len(names)], init=names[3 % len(names)])
    for n in names:
        for g in ("folders", "dotfiles", "config", "appdata", "secrets"):
            inv.items.append(Item(g, n, "/home/u/x", True, 5, True, note=n))
        inv.pkgs.append(Pkg(n, "repo"))
        inv.pkgs.append(Pkg(n + "-a", "aur", selected=False))
        inv.repos.append(Repo("/home/u/" + n, 1, 0, 1, 0))
    inv.services = "## " + names[0] + "\n" + "\n".join(names)
    return inv


def screen_text(app):
    strips = app.screen._compositor.render_strips()
    txt = "\n".join("".join(s.text for s in st) for st in strips)
    metas = [s.style.meta for st in strips for s in st if s.style and s.style.meta]
    links = [s.style.link for st in strips for s in st if s.style and s.style.link]
    return txt, metas, links


def check_clean(txt, metas, links):
    assert not any(c in txt for c in BAD if c != "\n")
    assert not links
    assert not any("@click" in m for m in metas)


@pytest.mark.parametrize("names", [HOSTILE, ESCS])
async def test_select_all_tabs_and_review(names):
    app = MigrateApp(demo=True)
    async with app.run_test(size=(220, 60)) as pilot:
        app.inv = _inv(names)
        app.chosen_items, app.chosen_pkgs = list(app.inv.items), list(app.inv.pkgs)
        await app.push_screen(SelectScreen())
        await pilot.pause()
        tabs = app.screen.query_one("#tabs", TabbedContent)
        for tid in ("overview", "folders", "dotfiles", "config", "appdata", "secrets",
                    "packages", "git"):
            tabs.active = f"tab-{tid}"
            await pilot.pause(0.1)
            txt, metas, links = screen_text(app)
            check_clean(txt, metas, links)
            if names is HOSTILE and tid != "overview":
                assert "foo[" in txt, tid
            if names is HOSTILE and tid == "overview":
                assert "bad[/zzz]" in txt and "[@click=app.quit]x" in txt
        await pilot.click("#go")
        await pilot.pause(0.2)
        assert isinstance(app.screen, ReviewModal)
        check_clean(*screen_text(app))
        assert app.is_running


async def test_aur_badge_review_pkgbuild():
    app = MigrateApp(demo=True)
    async with app.run_test(size=(220, 60)) as pilot:
        app.inv = _inv(["abc"])
        await app.push_screen(SelectScreen())
        await pilot.pause()
        app.screen.query_one("#tabs", TabbedContent).active = "tab-packages"
        await pilot.pause(0.1)
        txt, _, _ = screen_text(app)
        assert "review PKGBUILD" in txt


async def test_secrets_hint_honest():
    app = MigrateApp(demo=True)
    async with app.run_test(size=(220, 60)) as pilot:
        app.inv = _inv(["abc"])
        await app.push_screen(SelectScreen())
        await pilot.pause()
        app.screen.query_one("#tabs", TabbedContent).active = "tab-secrets"
        await pilot.pause(0.1)
        txt, _, _ = screen_text(app)
        assert "strict permissions" not in txt
        assert "original permissions" in txt


@pytest.mark.parametrize("banner", ["SSH-2.0-OpenSSH_9[/x", "SSH-2.0-\x1b]0;PWNED\x07x",
                                    "\x1b[2J" + "A" * 100])
async def test_discovered_host_banner(banner):
    app = MigrateApp(demo=False)
    async with app.run_test(size=(200, 50)) as pilot:
        scr = app.screen
        assert isinstance(scr, ConnectScreen)
        scr._on_found("10.0.0.5", "evil[/host]\x1b]0;h", banner)
        await pilot.pause(0.2)
        txt, metas, links = screen_text(app)
        check_clean(txt, metas, links)
        assert "10.0.0.5" in txt
        assert "evil" not in txt          # F9: no hostname shown
        assert "A" * 61 not in txt        # truncated to 60
        assert app.is_running
