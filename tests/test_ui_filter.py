"""Filter box on every Choose tab: model-backed ticks, scoped bulk keys, key isolation."""
import time

import pytest
from textual.widgets import DataTable, Input, SelectionList, Static, TabbedContent

from artix_migrate import selection as S
from artix_migrate.app import MigrateApp
from artix_migrate.inventory import Inventory, Item, Pkg, Repo
from artix_migrate.screens import select as SEL
from artix_migrate.screens.select import ReviewModal, SelectScreen
from tests.test_selection_ui import wait_for, select_ready, _home  # noqa: F401  (autouse fixture)
from tests.test_ui_untrusted import screen_text, check_clean

NAMES = ["photos", "photo-raw", "docs", "music", "Photoshop", "notes"]


def make_inv(names=NAMES, note_for=()):
    inv = Inventory(home="/h", hostname="old")
    inv.items = [Item("folders", n, "/h/" + n, True, 5, False) for n in names]
    inv.items += [Item("dotfiles", ".zshrc", "/h/.zshrc", False, 1, False, note="shell")]
    inv.pkgs = [Pkg("vim", "repo", False, note="conflicts with installed vi"),
                Pkg("htop", "repo", True), Pkg("yay-bin", "aur", False), Pkg("photocopy", "repo", True)]
    inv.repos = [Repo("/h/work/alpha", 1, 0, 1, 0), Repo("/h/work/beta", 0, 0, 1, 0)]
    return inv


async def open_select(app, pilot, inv=None):
    app.inv = inv or make_inv()
    app.prepare_selection()
    await app.push_screen(SelectScreen())
    await wait_for(pilot, lambda: select_ready(app), "populated SelectScreen")
    tabs = scr(app).query_one("#tabs", TabbedContent)
    tabs.active = "tab-folders"
    await wait_for(pilot, lambda: tabs.active == "tab-folders", "folders tab")


def scr(app):
    return next(x for x in app.screen_stack if isinstance(x, SelectScreen))


def sl_of(app, tid="folders"):
    return scr(app).query_one(f"#sl-{tid}", SelectionList)


def shown(app, tid="folders"):
    return [o.value for o in sl_of(app, tid).options if not o.value.startswith("\x00")]


def counter(app, tid="folders"):
    return str(scr(app).query_one(f"#cnt-{tid}", Static).render())


async def type_filter(app, pilot, text, tid="folders"):
    scr(app).query_one("#tabs", TabbedContent).active = f"tab-{tid}"
    await wait_for(pilot, lambda: scr(app).query_one("#tabs", TabbedContent).active == f"tab-{tid}", "tab")
    await pilot.press("slash")
    await wait_for(pilot, lambda: app.focused is scr(app).query_one(f"#flt-{tid}", Input), "filter focus")
    inp = scr(app).query_one(f"#flt-{tid}", Input)
    if inp.value:
        inp.value = ""
        await wait_for(pilot, lambda: scr(app)._q[tid] == "", "filter emptied")
    await pilot.press(*text)
    await wait_for(pilot, lambda: scr(app)._q[tid] == text, "filter applied")


@pytest.mark.parametrize("size", [(80, 24), (140, 50)])
async def test_filter_live_case_insensitive_and_counter(size):
    app = MigrateApp(demo=True)
    async with app.run_test(size=size) as pilot:
        await open_select(app, pilot)
        assert "6 of 6 shown" in counter(app)
        await type_filter(app, pilot, "PHOTO")
        assert shown(app) == ["folders:photos", "folders:photo-raw", "folders:Photoshop"]
        assert "3 of 6 shown" in counter(app)


async def test_filter_matches_note_and_pkg_kind():
    app = MigrateApp(demo=True)
    async with app.run_test(size=(120, 40)) as pilot:
        await open_select(app, pilot)
        await type_filter(app, pilot, "shell", "dotfiles")
        assert shown(app, "dotfiles") == ["dotfiles:.zshrc"]
        await type_filter(app, pilot, "aur", "packages")
        assert shown(app, "packages") == ["yay-bin"]
        await pilot.press("backspace", "backspace", "backspace")   # note text is searchable too
        await pilot.press(*"conflicts")
        await wait_for(pilot, lambda: shown(app, "packages") == ["vim"], "note match")


async def test_keys_typed_in_input_do_not_trigger_bindings():
    app = MigrateApp(demo=True)
    async with app.run_test(size=(120, 40)) as pilot:
        await open_select(app, pilot)
        before = dict(scr(app)._m["items"])
        await type_filter(app, pilot, "anirq")   # a, n, i, r, q: all screen bindings
        assert scr(app)._m["items"] == before
        assert scr(app).query_one("#flt-folders", Input).value == "anirq"
        assert app.is_running and app.screen is scr(app)
        assert shown(app) == []                    # nothing matches 'anirq'
        assert "No matches" in str(sl_of(app).get_option_at_index(0).prompt)
        assert "0 of 6 shown" in counter(app)


async def test_ctrl_n_works_from_input_and_hidden_ticks_count():
    app = MigrateApp(demo=True)
    async with app.run_test(size=(120, 40)) as pilot:
        await open_select(app, pilot)
        await pilot.press("a")                       # tick all 6 (list focused)
        await type_filter(app, pilot, "docs")
        await pilot.press("ctrl+n")
        await wait_for(pilot, lambda: isinstance(app.screen, ReviewModal), "review")
        assert len(app.chosen_items) == 6            # hidden-but-ticked included
        assert S.load_selection() is not None
        assert len(S.load_selection().items) == 6


async def test_ctrl_q_quits_from_input():
    app = MigrateApp(demo=True)
    async with app.run_test(size=(120, 40)) as pilot:
        await open_select(app, pilot)
        await type_filter(app, pilot, "x")
        await pilot.press("ctrl+q")
        await wait_for(pilot, lambda: not app.is_running, "quit", timeout=10)


async def test_ticks_survive_filter_and_clear():
    app = MigrateApp(demo=True)
    async with app.run_test(size=(120, 40)) as pilot:
        await open_select(app, pilot)
        await pilot.press("n")
        await wait_for(pilot, lambda: not any(scr(app)._m["items"].values()), "none")
        await type_filter(app, pilot, "photo")
        await pilot.press("escape")      # clears + returns focus to list
        await wait_for(pilot, lambda: app.focused is sl_of(app), "list focus")
        assert scr(app)._q["folders"] == "" and len(shown(app)) == 6
        await type_filter(app, pilot, "music")
        sl_of(app).select("folders:music")
        await wait_for(pilot, lambda: scr(app)._m["items"]["folders:music"], "model write-back")
        await type_filter(app, pilot, "x")           # hides music
        assert shown(app) == []
        await pilot.press("escape")
        await wait_for(pilot, lambda: len(shown(app)) == 6, "all rows back")
        assert sl_of(app).selected == ["folders:music"]
        assert [i.name for i in scr(app)._selected_items()] == ["music"]


async def test_select_all_none_invert_only_visible():
    app = MigrateApp(demo=True)
    async with app.run_test(size=(120, 40)) as pilot:
        await open_select(app, pilot)
        await type_filter(app, pilot, "photo")
        await pilot.press("escape")      # leave input, filter text cleared; refilter via helper
        await type_filter(app, pilot, "photo")
        await pilot.press("escape")
        scr(app).query_one("#flt-folders", Input).value = "photo"
        await wait_for(pilot, lambda: scr(app)._q["folders"] == "photo", "applied")
        sl_of(app).focus()
        await pilot.press("a")
        await wait_for(pilot, lambda: sum(scr(app)._m["items"].values()) == 3, "3 ticked")
        m = scr(app)._m["items"]
        assert m["folders:docs"] is False and m["folders:photos"] is True
        await pilot.press("i")
        await wait_for(pilot, lambda: sum(m.values()) == 0, "inverted visible only")
        await pilot.press("a", "n")
        await wait_for(pilot, lambda: sum(m.values()) == 0, "none")
        # invert with a hidden tick: hidden stays
        m["folders:docs"] = True
        await pilot.press("i")
        await wait_for(pilot, lambda: m["folders:photos"], "invert applied")
        assert m["folders:docs"] is True and m["folders:music"] is False


async def test_reset_clears_filters_and_restores_defaults():
    app = MigrateApp(demo=True)
    async with app.run_test(size=(120, 40)) as pilot:
        await open_select(app, pilot)
        await type_filter(app, pilot, "photo", "packages")
        await pilot.press("escape")
        await type_filter(app, pilot, "doc")
        await pilot.press("escape")
        scr(app).query_one("#flt-folders", Input).value = "doc"
        await wait_for(pilot, lambda: scr(app)._q["folders"] == "doc", "applied")
        sl_of(app).focus()
        await pilot.press("a", "r")
        await wait_for(pilot, lambda: scr(app)._q["folders"] == "" and len(shown(app)) == 6, "reset")
        assert scr(app).query_one("#flt-folders", Input).value == ""
        assert scr(app).query_one("#flt-packages", Input).value == ""
        assert not any(scr(app)._m["items"].values())          # defaults: all unticked
        assert len(shown(app, "packages")) == 4


async def test_filter_text_kept_across_tabs_and_never_saved():
    app = MigrateApp(demo=True)
    async with app.run_test(size=(120, 40)) as pilot:
        await open_select(app, pilot)
        await type_filter(app, pilot, "photo")
        scr(app).query_one("#flt-packages", Input).value = "zqxj"
        tabs = scr(app).query_one("#tabs", TabbedContent)
        tabs.active = "tab-packages"
        await wait_for(pilot, lambda: tabs.active == "tab-packages", "tab")
        tabs.active = "tab-folders"
        await wait_for(pilot, lambda: tabs.active == "tab-folders", "tab")
        assert scr(app).query_one("#flt-folders", Input).value == "photo"
        assert shown(app) == ["folders:photos", "folders:photo-raw", "folders:Photoshop"]
        scr(app).action_continue()
        await wait_for(pilot, lambda: isinstance(app.screen, ReviewModal), "review")
        raw = open(S.default_path()).read()
        assert "zqxj" not in raw and "filter" not in raw


async def test_git_tab_filter():
    app = MigrateApp(demo=True)
    async with app.run_test(size=(120, 40)) as pilot:
        await open_select(app, pilot)
        t = scr(app).query_one("#repos", DataTable)
        assert t.row_count == 2
        await type_filter(app, pilot, "beta", "git")
        await wait_for(pilot, lambda: t.row_count == 1, "one repo")
        assert "1 of 2 shown" in counter(app, "git")
        await pilot.press("escape")
        await wait_for(pilot, lambda: t.row_count == 2 and app.focused is t, "cleared")


async def test_packages_filter_and_nothing_crashes_on_empty_group():
    app = MigrateApp(demo=True)
    async with app.run_test(size=(120, 40)) as pilot:
        await open_select(app, pilot)
        await type_filter(app, pilot, "zzz", "config")      # empty group: no rows, no crash
        assert shown(app, "config") == []
        await type_filter(app, pilot, "photo", "packages")
        assert shown(app, "packages") == ["photocopy"]


async def test_hostile_names_stay_literal_after_rebuild():
    names = ["a[b]x", "[@click=app.quit]x", "\x1b]0;PWNED", "\x1b[2J", "a[/zz]"]
    inv = make_inv(names)
    inv.pkgs.append(Pkg("[link=https://x]x", "repo"))
    app = MigrateApp(demo=True)
    async with app.run_test(size=(140, 50)) as pilot:
        await open_select(app, pilot, inv)
        await type_filter(app, pilot, "x")
        await pilot.press("escape")
        await wait_for(pilot, lambda: len(shown(app)) == 5, "rows")
        await pilot.press("i")
        await wait_for(pilot, lambda: all(scr(app)._m["items"][f"folders:{n}"] for n in names), "inv")
        await pilot.pause(0.1)
        check_clean(*screen_text(app))


async def test_large_inventory_limits_render_but_bulk_keys_hit_all(monkeypatch):
    n = 50_000
    inv = Inventory(home="/h", hostname="old")
    inv.items = [Item("folders", f"item{i:05d}", f"/h/i{i}", False, 1, False) for i in range(n)]
    app = MigrateApp(demo=True)
    async with app.run_test(size=(120, 40)) as pilot:
        t0 = time.monotonic()
        await open_select(app, pilot, inv)
        assert time.monotonic() - t0 < 20
        assert len(shown(app)) == SEL.RENDER_LIMIT
        assert sl_of(app).option_count == SEL.RENDER_LIMIT + 1      # + "+N more" row
        assert f"+{n - SEL.RENDER_LIMIT} more" in str(sl_of(app).get_option_at_index(SEL.RENDER_LIMIT).prompt)
        await type_filter(app, pilot, "item1")                       # 10,000 matches
        assert len(scr(app)._matches["folders"]) == 10_000
        assert "a/n/i apply to all of them" in counter(app)
        await pilot.press("escape")
        scr(app).query_one("#flt-folders", Input).value = "item1"
        await wait_for(pilot, lambda: len(scr(app)._matches["folders"]) == 10_000, "applied")
        sl_of(app).focus()
        await pilot.press("a")
        await wait_for(pilot, lambda: sum(scr(app)._m["items"].values()) == 10_000, "all matches ticked", 60)
        assert len(scr(app)._selected_items()) == 10_000


async def test_resume_and_restore_keep_mount_race_fix():
    # the Ready-driven populate must still exist and fill counters / rows
    assert hasattr(SEL._Tabs, "Ready") and hasattr(SelectScreen, "_tabs_ready")
    app = MigrateApp(demo=True)
    async with app.run_test(size=(80, 24)) as pilot:
        await open_select(app, pilot)
        assert scr(app).query_one("#repos", DataTable).row_count == 2
