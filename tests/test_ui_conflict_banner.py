"""Conflict banner above the Packages list and the badge on the Packages tab label."""
import pytest
from textual.widgets import SelectionList, Static, TabbedContent

from linux_handoff.app import MigrateApp
from linux_handoff.inventory import Inventory, Pkg
from linux_handoff.screens.select import SelectScreen
from tests.test_selection_ui import wait_for, select_ready, _home  # noqa: F401
from tests.test_ui_untrusted import screen_text, check_clean


def _inv(n=3, note="conflicts with installed vi"):
    inv = Inventory(home="/h", hostname="old")
    inv.pkgs = [Pkg(f"c{i}", "repo", False, note) for i in range(n)] + [Pkg("git", "repo")]
    return inv


async def _open(app, pilot, inv):
    app.inv = inv
    app.prepare_selection()
    await app.push_screen(SelectScreen())
    await wait_for(pilot, lambda: select_ready(app), "select ready")
    s = app.screen
    s.query_one("#tabs", TabbedContent).active = "tab-packages"
    await wait_for(pilot, lambda: s.query_one("#tabs", TabbedContent).active == "tab-packages", "tab")
    return s


def banner(s):
    b = s.query_one("#conflict", Static)
    return str(b.render()), b.has_class("-empty")


def label(s):
    return str(s.query_one("#tabs", TabbedContent).get_tab("tab-packages").label)


@pytest.mark.parametrize("size", [(80, 24), (140, 50)])
async def test_banner_text_badge_and_live_update(size):
    app = MigrateApp(demo=True)
    async with app.run_test(size=size) as pilot:
        s = await _open(app, pilot, _inv(3))
        txt, hidden = banner(s)
        assert not hidden
        assert ("⚠ 3 packages left out (conflict with installed ones). "
                "Tick to try anyway; the installer skips real conflicts.") in txt
        assert "⚠3" in label(s) and "Packages 1/4" in label(s)
        s.query_one("#sl-packages", SelectionList).select("c0")
        await wait_for(pilot, lambda: "⚠ 2 packages" in banner(s)[0] and "⚠2" in label(s), "live")
        s.query_one("#sl-packages", SelectionList).select("c1")
        s.query_one("#sl-packages", SelectionList).select("c2")
        await wait_for(pilot, lambda: banner(s)[1] and "⚠" not in label(s), "hidden at zero")


async def test_banner_hidden_without_conflicts_and_survives_filter():
    app = MigrateApp(demo=True)
    async with app.run_test(size=(120, 40)) as pilot:
        s = await _open(app, pilot, _inv(0))
        assert banner(s)[1] and "⚠" not in label(s)
    app = MigrateApp(demo=True)
    async with app.run_test(size=(120, 40)) as pilot:
        s = await _open(app, pilot, _inv(2))
        s.query_one("#flt-packages").value = "git"
        await wait_for(pilot, lambda: s._q["packages"] == "git", "filtered")
        assert "⚠ 2 packages" in banner(s)[0] and "⚠2" in label(s)    # hidden rows still counted


async def test_banner_ignores_untrusted_note_text():
    app = MigrateApp(demo=True)
    async with app.run_test(size=(120, 40)) as pilot:
        s = await _open(app, pilot, _inv(2, "[@click=app.quit]x\x1b]0;P"))
        check_clean(*screen_text(app))
        assert "@click" not in banner(s)[0]
