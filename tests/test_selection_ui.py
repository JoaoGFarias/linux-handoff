"""Save/restore of the selection through the real screens (demo mode, tmp HOME)."""
import asyncio
import os

import pytest
from textual.css.query import NoMatches
from textual.worker import WorkerCancelled
from textual.widgets import Button, Input, SelectionList, Select, Static

from linux_handoff import selection as S
from linux_handoff.app import MigrateApp
from linux_handoff.inventory import Inventory, Item, Pkg
from linux_handoff.screens import connect as C
from linux_handoff.screens.connect import ConnectScreen
from linux_handoff.screens.select import ReviewModal, SelectScreen


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    for d in ("Documents", "Music", "Pictures", "Videos", "Work"):
        (h / d).mkdir()
        (h / d / "f").write_text("x")
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    return h


def inv():
    i = Inventory(home="/h", hostname="old")
    i.items = [Item("folders", n, "/h/" + n, True, 5, True) for n in ("A", "B", "C", "D")]
    i.pkgs = [Pkg("vim", "repo", True), Pkg("htop", "repo", False)]
    return i


async def wait_for(pilot, cond, what="condition", timeout=30.0):
    """Poll real state (never a fixed sleep) until cond() is truthy; fail loudly on timeout."""
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while True:
        await pilot.pause()
        try:
            if cond():
                return
        except NoMatches:
            pass
        if loop.time() > end:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(0.02)


def select_ready(app):
    """A SelectScreen (possibly under a modal) is fully populated: panes mounted, summary rendered."""
    s = next((x for x in app.screen_stack if isinstance(x, SelectScreen)), None)
    return s is not None and "items" in str(s.query_one("#summary", Static).render())


async def scan_to_select(app, pilot):
    """Demo flow: click Connect, wait for the scan to land on a populated SelectScreen."""
    await wait_for(pilot, lambda: app.screen.query_one("#connect"), "connect button")
    await pilot.click("#connect")
    await wait_for(pilot, lambda: select_ready(app), "populated SelectScreen")


async def to_select(app, pilot, **attrs):
    for k, v in attrs.items():
        setattr(app, k, v)
    app.inv = inv()
    app.prepare_selection()
    await app.push_screen(SelectScreen())
    await wait_for(pilot, lambda: select_ready(app), "populated SelectScreen")


def banner(app):
    return str(app.screen.query_one("#restored", Static).render())


async def test_continue_saves_then_second_app_restores_and_r_resets():
    app = MigrateApp(demo=True)
    async with app.run_test(size=(140, 50)) as pilot:
        await to_select(app, pilot)
        sl = app.screen.query_one("#sl-folders", SelectionList)
        sl.deselect_all()
        sl.select("folders:A"); sl.select("folders:B"); sl.select("folders:C")
        await pilot.click("#go")
        await pilot.pause()
        assert isinstance(app.screen, ReviewModal)
    sel = S.load_selection()
    assert sel and sel.items == {"folders:A", "folders:B", "folders:C"} and sel.pkgs == {"vim"}

    app2 = MigrateApp(demo=True)
    async with app2.run_test(size=(140, 50)) as pilot:
        await to_select(app2, pilot)
        sl = app2.screen.query_one("#sl-folders", SelectionList)
        assert set(sl.selected) == {"folders:A", "folders:B", "folders:C"}
        t = banner(app2)
        assert "Restored your previous selection (3 items, 1 packages; 0 new items" in t
        assert "Press `r` to reset to defaults." in t
        await pilot.press("r")
        await pilot.pause()
        assert set(sl.selected) == {"folders:A", "folders:B", "folders:C", "folders:D"}
        assert "Restored" not in banner(app2)
        assert app2.screen.query_one("#sl-packages", SelectionList).selected == ["vim"]


async def test_start_saves_mode():
    app = MigrateApp(demo=True)
    async with app.run_test(size=(140, 50)) as pilot:
        await to_select(app, pilot)
        await pilot.click("#go")
        await pilot.pause()
        app.screen.query_one("#mode", Select).value = "staging"
        await pilot.pause()
        app.screen.query_one("#start", Button).press()
        await wait_for(pilot, lambda: S.load_selection() and S.load_selection().mode == "staging",
                       "saved mode")
        # The transfer worker must not outlive the app (it touches widgets that get torn down).
        app.workers.cancel_all()
        try:
            await app.workers.wait_for_complete()
        except WorkerCancelled:
            pass
    assert S.load_selection().mode == "staging"


async def test_fresh_ignores_file_but_still_saves():
    S.save_selection(_one_item_inv(), "inplace")
    app = MigrateApp(demo=True)
    async with app.run_test(size=(140, 50)) as pilot:
        await to_select(app, pilot, fresh=True)
        sl = app.screen.query_one("#sl-folders", SelectionList)
        assert len(sl.selected) == 4
        assert "Restored" not in banner(app)
        await pilot.click("#go")
        await pilot.pause()
    assert len(S.load_selection().items) == 4


def _one_item_inv():
    i = inv()
    for it in i.items:
        it.selected = it.name == "A"
    return i


async def test_custom_selection_path(tmp_path):
    p = str(tmp_path / "other.json")
    S.save_selection(_one_item_inv(), "smart", path=p)
    app = MigrateApp(demo=True)
    async with app.run_test(size=(140, 50)) as pilot:
        await to_select(app, pilot, selection_path=p)
        assert app.screen.query_one("#sl-folders", SelectionList).selected == ["folders:A"]


async def test_resume_goes_to_review_with_saved_mode():
    S.save_selection(_one_item_inv(), "inplace")
    app = MigrateApp(demo=True)
    async with app.run_test(size=(140, 50)) as pilot:
        await to_select(app, pilot, resume=True)
        await pilot.pause(0.2)
        assert isinstance(app.screen, ReviewModal)
        assert [i.name for i in app.chosen_items] == ["A"]
        assert app.screen.query_one("#mode", Select).value == "inplace"


async def test_resume_without_file_falls_back_with_notice():
    app = MigrateApp(demo=True)
    async with app.run_test(size=(140, 50)) as pilot:
        await to_select(app, pilot, resume=True)
        await pilot.pause(0.2)
        assert isinstance(app.screen, SelectScreen)
        assert "--resume" in banner(app)


async def test_resume_hostname_mismatch_falls_back():
    other = _one_item_inv()
    other.hostname = "elsewhere"
    S.save_selection(other, "smart")
    app = MigrateApp(demo=True)
    async with app.run_test(size=(140, 50)) as pilot:
        await to_select(app, pilot, resume=True)
        await pilot.pause(0.2)
        assert isinstance(app.screen, SelectScreen)
        assert len(app.screen.query_one("#sl-folders", SelectionList).selected) == 4


async def test_hostile_names_in_file_not_rendered():
    import json
    p = S.default_path()
    os.makedirs(os.path.dirname(p))
    open(p, "w").write(json.dumps({"version": 1, "hostname": "old", "items": ["folders:[b]x\x1b]0;P"],
                                   "pkgs": ["[b]"], "mode": "smart"}))
    app = MigrateApp(demo=True)
    async with app.run_test(size=(140, 50)) as pilot:
        await to_select(app, pilot)
        t = banner(app)
        assert "\x1b" not in t and "[b]" not in t


async def test_full_flow_through_scan(tmp_path):
    app = MigrateApp(demo=True)
    async with app.run_test(size=(140, 50)) as pilot:
        await scan_to_select(app, pilot)
        sl = app.screen.query_one("#sl-folders", SelectionList)
        sl.deselect_all()
        sl.select("folders:Documents")
        await pilot.pause()
        assert sl.selected == ["folders:Documents"]
        await pilot.click("#go")
        await wait_for(pilot, lambda: os.path.exists(S.default_path()), "saved selection file")
        await wait_for(pilot, lambda: isinstance(app.screen, ReviewModal), "review modal")
    app2 = MigrateApp(demo=True)
    async with app2.run_test(size=(140, 50)) as pilot:
        await scan_to_select(app2, pilot)
        sl = app2.screen.query_one("#sl-folders", SelectionList)
        assert sl.selected == ["folders:Documents"]
        assert "Restored" in banner(app2)


# ---- connect prefill -------------------------------------------------------
class FakeConn:
    def __init__(self, host="", user="", port=22, password="", local=False):
        self.host, self.user, self.port, self.local = host, user, port, local
    async def close(self): pass


async def test_connect_prefill_leaves_password_empty(monkeypatch):
    monkeypatch.setattr(C, "Conn", FakeConn)
    S.save_selection(inv(), "smart", host="10.1.2.3", user="bob", port=2200)
    app = MigrateApp(demo=False)
    async with app.run_test(size=(140, 50)) as pilot:
        await pilot.pause()
        s = app.screen
        assert isinstance(s, ConnectScreen)
        assert s.query_one("#host", Input).value == "10.1.2.3"
        assert s.query_one("#user", Input).value == "bob"
        assert s.query_one("#port", Input).value == "2200"
        assert s.query_one("#password", Input).value == ""
        assert app.focused is s.query_one("#password", Input)


async def test_connect_no_prefill_when_fresh(monkeypatch):
    S.save_selection(inv(), "smart", host="10.1.2.3", user="bob", port=2200)
    app = MigrateApp(demo=False)
    app.fresh = True
    async with app.run_test(size=(140, 50)) as pilot:
        await pilot.pause()
        assert app.screen.query_one("#host", Input).value == ""
        assert app.focused is app.screen.query_one("#host", Input)
