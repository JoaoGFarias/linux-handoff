"""Conflict notes on package rows, the Review count line, and conflicts beating stale saved ticks."""
import pytest
from textual.widgets import TabbedContent

from linux_handoff import selection
from linux_handoff.app import MigrateApp
from linux_handoff.inventory import Inventory, Pkg
from linux_handoff.screens.select import ReviewModal, SelectScreen
from tests.test_ui_untrusted import screen_text, check_clean


def _inv(note="conflicts with installed vi"):
    inv = Inventory(home="/home/u", hostname="old")
    inv.pkgs = [Pkg("vim", "repo", selected=False, note=note), Pkg("git", "repo")]
    return inv


@pytest.mark.parametrize("size", [(80, 24), (200, 50)])
async def test_note_on_row_and_in_review(size):
    app = MigrateApp(demo=True)
    async with app.run_test(size=size) as pilot:
        app.inv = _inv()
        await app.push_screen(SelectScreen())
        await pilot.pause()
        app.screen.query_one("#tabs", TabbedContent).active = "tab-packages"
        await pilot.pause(0.1)
        txt, *_ = screen_text(app)
        assert "vim" in txt and "conflicts with installed vi" in txt
        app.screen.action_continue()
        await pilot.pause(0.3)
        assert isinstance(app.screen, ReviewModal)
        txt, *_ = screen_text(app)
        assert "1 package left out: conflict with installed packages" in txt


async def test_hostile_note_is_literal():
    app = MigrateApp(demo=True)
    async with app.run_test(size=(120, 40)) as pilot:
        app.inv = _inv("conflicts with [@click=app.quit]x\x1b]0;P")
        await app.push_screen(SelectScreen())
        await pilot.pause()
        app.screen.query_one("#tabs", TabbedContent).active = "tab-packages"
        await pilot.pause(0.1)
        txt, metas, links = screen_text(app)
        check_clean(txt, metas, links)
        assert "[@click=app.quit]x" in txt


def test_conflict_beats_stale_saved_tick():
    inv = _inv()
    sel = selection.Selection(hostname="old", pkgs={"vim", "git"}, seen_pkgs={"vim", "git"})
    selection.apply_selection(inv, sel)
    vim = next(p for p in inv.pkgs if p.name == "vim")
    assert vim.selected is False and vim.note
