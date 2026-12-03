"""Step 3: choose what to bring over, then review and start the transfer."""
from __future__ import annotations

import os
import shutil

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.content import Content
from textual.message import Message
from textual.css.query import NoMatches
from textual.screen import ModalScreen, Screen
from textual.widgets import (Button, DataTable, Footer, Label, Select, SelectionList, Static,
                             TabbedContent, TabPane)
from textual.widgets.selection_list import Selection

from .. import selection
from ..sanitize import clean
from ..inventory import GROUPS, Item, Pkg, human
from ..widgets import StepBar

TABS = [("overview", "Overview"), ("folders", "Folders"), ("dotfiles", "Dotfiles"),
        ("config", "Config"), ("appdata", "App data"), ("secrets", "Secrets"),
        ("packages", "Packages"), ("git", "Git")]
LABELS = dict(TABS)
BIG_KB = 1024 * 1024  # 1 GB
NAME_W = 34


def _lit(s: str) -> str:
    """Untrusted text -> safe literal string (no control chars). Only ever put in Content pieces."""
    return clean(str(s))


def _item_prompt(it: Item) -> Content:
    nm = _lit(it.name) + ("/" if it.is_dir else "")
    pad = " " * max(1, NAME_W - len(nm))
    sz = human(it.size_kb).rjust(10)
    parts: list = [nm, pad, (sz, "b $warning" if it.size_kb >= BIG_KB else "$text-muted")]
    if it.note:
        parts.append(("  " + _lit(it.note), "dim italic"))
    return Content.assemble(*parts)


def _pkg_prompt(p: Pkg) -> Content:
    note = [("  " + _lit(p.note), "dim italic")] if p.note else []
    if p.kind == "repo":
        return Content.assemble(("[repo]", "b $success"), " ", _lit(p.name), *note)
    return Content.assemble(("[aur]", "b $secondary"), " ", _lit(p.name),
                            ("  review PKGBUILD", "b $warning"), *note)


def _profiles(inv):
    """(source, target) OSProfile or None: tolerate an inventory that predates OS profiles."""
    return getattr(inv, "source", None), getattr(inv, "target", None)


def _managed_phrase(inv) -> str:
    """e.g. 'managed by Omarchy', or '' when the target provisions no configs of its own."""
    _, tgt = _profiles(inv)
    return tgt.managed_note if tgt is not None and tgt.managed_config else ""


class _Tabs(TabbedContent):
    """TabbedContent that announces when all of its panes are mounted."""

    class Ready(Message):
        pass

    def on_mount(self) -> None:
        self.post_message(self.Ready())


class SelectScreen(Screen):
    BINDINGS = [
        Binding("ctrl+n", "continue", "Continue"),
        Binding("a", "select_all", "All"),
        Binding("n", "select_none", "None"),
        Binding("i", "invert", "Invert"),
        Binding("r", "reset", "Reset"),
        Binding("escape", "quit", "Quit"),
        Binding("ctrl+q", "quit", "Quit", show=False),
    ]
    DEFAULT_CSS = """
    SelectScreen #body { padding: 1 2 0 2; }
    SelectScreen TabbedContent { height: 1fr; }
    SelectScreen TabPane { padding: 1 1 0 1; }
    SelectScreen SelectionList { height: 1fr; border: round $panel; background: $surface; padding: 0 1; }
    SelectScreen SelectionList:focus { border: round $primary; }
    SelectScreen .hint { color: $text-muted; height: auto; margin-bottom: 1; }
    SelectScreen .foot { color: $text-muted; height: auto; margin-top: 1; }
    SelectScreen #ov { height: 1fr; }
    SelectScreen .card { border: round $panel; background: $surface; padding: 1 2; margin-bottom: 1;
                         height: auto; }
    SelectScreen .card-title { text-style: bold; color: $primary; }
    SelectScreen DataTable { height: 1fr; border: round $panel; background: $surface; }
    SelectScreen #legend { height: auto; margin-top: 1; color: $text-muted; }
    SelectScreen #restored { height: auto; color: $text-muted; text-style: italic; margin: 0 2; }
    SelectScreen #restored.-empty { display: none; }
    SelectScreen #osline { height: auto; margin: 0 2; color: $text-muted; }
    SelectScreen #osline.-empty { display: none; }
    SelectScreen #pkgnote { height: auto; margin: 0 2; color: $warning; }
    SelectScreen #pkgnote.-empty { display: none; }
    SelectScreen #bar { height: 3; border: round $primary; background: $surface; padding: 0 2;
                        margin: 0 2; }
    SelectScreen #summary { width: 1fr; content-align: left middle; height: 1; margin-top: 0; }
    SelectScreen #bar Button { min-width: 16; height: 1; border: none; margin: 0; }
    """

    def compose(self) -> ComposeResult:
        inv = self.app.inv
        yield StepBar(2)
        osline = self._osline()
        yield Static(osline, id="osline", classes="" if osline.plain else "-empty")
        note = _lit(getattr(inv, "pkg_note", "") or "")
        yield Static(Content(note), id="pkgnote", classes="" if note else "-empty")
        with Vertical(id="body"):
            with _Tabs(id="tabs"):
                for tid, label in TABS:
                    with TabPane(label, id=f"tab-{tid}"):
                        yield from self._pane(tid)
        banner = self._banner()
        yield Static(banner, id="restored", classes="" if banner.plain else "-empty")
        with Horizontal(id="bar"):
            yield Static(id="summary")
            yield Button("Continue ▸", id="go", variant="primary")
        yield Footer()

    def _osline(self) -> Content:
        src, tgt = _profiles(self.app.inv)
        if src is None and tgt is None:
            return Content("")
        return Content.assemble("Migrating ", (_lit(src.name if src else "?"), "b"), " → ",
                                (_lit(tgt.name if tgt else "?"), "b"))

    def _banner(self) -> Content:
        """Counts and fixed text only: nothing from the saved file is ever interpolated."""
        app = self.app
        r = app.restored
        if r is not None:
            return Content(f"Restored your previous selection ({r.items} items, {r.pkgs} packages; "
                           f"{r.new_count} new items on the old laptop use defaults). "
                           "Press `r` to reset to defaults.")
        return Content(app.sel_notice)

    # ---- panes -----------------------------------------------------------
    def _pane(self, tid: str) -> ComposeResult:
        inv = self.app.inv
        if tid == "overview":
            yield from self._overview()
        elif tid in GROUPS:
            mp = _managed_phrase(inv)
            hints = {
                "folders": "Your personal folders. Large ones are highlighted.",
                "dotfiles": "Hidden files in ~. Toolchains are better reinstalled than copied.",
                "config": "Application settings from ~/.config." + (
                    f" Ones {mp} are off by default." if mp else ""),
                "appdata": "Data from ~/.local/share (off by default; tick what you really need).",
                "secrets": "SSH keys, GPG keyring, password store. Keys are copied with their original permissions.",
            }
            yield Static(f"{hints[tid]}  [dim]a all · n none · i invert · space toggle[/]",
                         classes="hint")
            sl = SelectionList[str](*[Selection(_item_prompt(i), i.key, i.selected)
                                       for i in inv.by_group(tid)], id=f"sl-{tid}")
            yield sl
            if not inv.by_group(tid):
                yield Static("[dim]Nothing found here.[/]", classes="foot")
        elif tid == "packages":
            yield Static("Explicitly installed packages missing on this machine.  "
                         "[dim]a all · n none · i invert[/]", classes="hint")
            yield SelectionList[str](*[Selection(_pkg_prompt(p), p.name, p.selected)
                                        for p in inv.pkgs], id="sl-packages")
            yield Static(f"[dim]{inv.pkgs_installed} already installed here · "
                         f"{len(inv.pkgs_skipped)} skipped as system-level or unavailable[/]",
                         classes="foot")
        elif tid == "git":
            yield Static("Git repositories found on the old laptop.", classes="hint")
            yield DataTable(id="repos", cursor_type="row", zebra_stripes=False)
            yield Static("", id="legend")

    def _overview(self) -> ComposeResult:
        inv = self.app.inv
        total_kb = sum(i.size_kb for i in inv.items)
        with VerticalScroll(id="ov"):
            counts = Content.from_markup("  ").join(
                Content.assemble((str(len(inv.by_group(g))), "b"), " " + g) for g in GROUPS)
            yield Static(Content.assemble(
                ("Old machine", "b $primary"), "\n",
                ("Host", "$text-muted"), "    ", _lit(inv.hostname or "?"), "\n",
                ("Distro", "$text-muted"), "  ", _lit(inv.distro or "?"), "\n",
                ("Kernel", "$text-muted"), "  ", _lit(inv.kernel or "?"), "\n",
                ("Init", "$text-muted"), "    ", _lit(inv.init or "?"), "\n\n",
                ("Found", "$text-muted"), "   ", counts, "\n",
                ("        ", "$text-muted"),
                f"{len(inv.pkgs)} packages to install · "
                f"{len(inv.repos)} git repos · {human(total_kb)} measured"),
                classes="card")
            _, tgt = _profiles(inv)
            port = ("port these to systemd units by hand (`systemctl enable --now …`)."
                    if tgt is None or tgt.init_hint in ("systemd", "unknown") else
                    f"port these to {_lit(tgt.name)}'s init ({_lit(tgt.init_hint)}) by hand.")
            yield Static(Content.assemble(
                ("Enabled services", "b $primary"), "\n",
                self._services_text(inv.services), "\n\n",
                ("Services are not migrated.", "$warning"),
                " Init systems can differ, so ", port), classes="card")
            mp = _managed_phrase(inv)
            defaults = (f"configs {mp} and things that already exist here are off"
                        if mp else "things that already exist here are off")
            yield Static(
                "[b $primary]How this works[/]\n"
                f"Go through each tab and tick what to bring. Defaults are sensible: {_lit(defaults)}. "
                "Selection totals update live "
                "in the bar below. Press [b]Ctrl+N[/] to review and start.", classes="card")

    @staticmethod
    def _services_text(raw: str) -> Content:
        out: list[Content] = []
        cur: list[str] = []
        head = None

        def flush():
            if head and cur:
                out.append(Content.assemble((_lit(head), "b"), "  ",
                                            (_lit(", ".join(cur)), "dim")))

        for ln in raw.splitlines():
            ln = ln.strip()
            if ln.startswith("##"):
                flush()
                head, cur = ln.lstrip("# ").strip(), []
            elif ln:
                cur.append(ln)
        flush()
        return Content("\n").join(out) if out else Content.styled("none detected", "dim")

    # ---- lifecycle -------------------------------------------------------
    @on(_Tabs.Ready)
    def _tabs_ready(self, ev: _Tabs.Ready) -> None:
        """Populate once every pane exists.

        TabbedContent composes its TabPane children itself, *after* the screen's own Mount
        event, so Screen.on_mount can run before `#repos` / `#sl-*` are in the DOM (seen on
        slow 1-2 CPU runners). `_Tabs` posts Ready from its own Mount, which only fires once
        all descendants are mounted.
        """
        ev.stop()
        self._populate()

    def _populate(self) -> None:
        app = self.app
        if app.resume and app.restored is not None:
            app.resume = False
            self.call_after_refresh(self._resume)
        t = self.query_one("#repos", DataTable)
        home = self.app.inv.home
        repos = sorted(self.app.inv.repos, key=lambda r: (not r.risky, r.path))
        # Explicit width: auto-width measures hidden-tab Content as ~0 and truncates the path.
        t.add_column("Repo", width=min(80, max([4, *(len(_lit(r.path)) + 2 for r in repos)])))
        t.add_columns("Uncommitted", "Unpushed", "Remote", "Stashes")
        for r in repos:
            path = r.path[len(home):].lstrip("/") or r.path if home and r.path.startswith(home) else r.path
            path = "~/" + path if home and r.path.startswith(home) else path
            tint = "$warning" if r.risky else ""

            def cell(v, bad):
                s = str(v)
                return Content.from_markup(f"[b $warning]{s}[/]" if bad else f"[dim]{s}[/]")

            t.add_row(Content.styled(_lit(path), tint) if tint else Content(_lit(path)),
                      cell(r.dirty, r.dirty), cell(r.unpushed, r.unpushed),
                      Content.from_markup("[b $warning]none[/]" if r.remotes == 0
                                          else f"[dim]{r.remotes}[/]"),
                      cell(r.stashes, r.stashes))
        n = sum(r.risky for r in repos)
        self.query_one("#legend", Static).update(
            f"[$warning]■[/] {n} of {len(repos)} repos need attention: commit/push these before "
            "wiping the old laptop. Git history is copied as part of the folder, but unpushed work "
            "is only safe once it lives on a remote." if n else
            "[$success]All repositories are clean and pushed.[/]")
        self._refresh()

    def on_selection_list_selected_changed(self, ev: SelectionList.SelectedChanged) -> None:
        self._refresh()

    # ---- state -----------------------------------------------------------
    def _lists(self) -> dict[str, SelectionList]:
        return {g: self.query_one(f"#sl-{g}", SelectionList) for g in (*GROUPS, "packages")}

    def _selected_items(self) -> list[Item]:
        keys: set[str] = set()
        for g in GROUPS:
            keys.update(self.query_one(f"#sl-{g}", SelectionList).selected)
        return [i for i in self.app.inv.items if i.key in keys]

    def _selected_pkgs(self) -> list[Pkg]:
        names = set(self.query_one("#sl-packages", SelectionList).selected)
        return [p for p in self.app.inv.pkgs if p.name in names]

    def _refresh(self) -> None:
        inv = self.app.inv
        items, pkgs = self._selected_items(), self._selected_pkgs()
        kb = sum(i.size_kb for i in items)
        self.query_one("#summary", Static).update(Content.from_markup(
            f"[b]{len(items)}[/] items · [b $primary]{human(kb)}[/] to copy · [b]{len(pkgs)}[/] packages"))
        tabs = self.query_one("#tabs", TabbedContent)
        try:
            for g in GROUPS:
                n = len(self.query_one(f"#sl-{g}", SelectionList).selected)
                tabs.get_tab(f"tab-{g}").label = f"{LABELS[g]} {n}/{len(inv.by_group(g))}"
            tabs.get_tab("tab-packages").label = f"Packages {len(pkgs)}/{len(inv.pkgs)}"
            risky = sum(r.risky for r in inv.repos)
            tabs.get_tab("tab-git").label = f"Git {risky}!" if risky else "Git"
        except NoMatches:   # tab strip not built yet: _Tabs.Ready triggers _populate -> _refresh
            return

    # ---- actions ---------------------------------------------------------
    def _focused_list(self) -> SelectionList | None:
        tid = self.query_one("#tabs", TabbedContent).active.removeprefix("tab-")
        if tid in (*GROUPS, "packages"):
            return self.query_one(f"#sl-{tid}", SelectionList)
        return None

    def action_select_all(self) -> None:
        if (sl := self._focused_list()):
            sl.select_all()

    def action_select_none(self) -> None:
        if (sl := self._focused_list()):
            sl.deselect_all()

    def action_invert(self) -> None:
        if (sl := self._focused_list()):
            sl.toggle_all()

    def action_quit(self) -> None:
        self.app.exit()

    def action_reset(self) -> None:
        app = self.app
        if app.default_selection is None:
            return
        selection.reset_to_defaults(app.inv, app.default_selection)
        for g in GROUPS:
            sl = self.query_one(f"#sl-{g}", SelectionList)
            for it in app.inv.by_group(g):
                (sl.select if it.selected else sl.deselect)(it.key)
        sl = self.query_one("#sl-packages", SelectionList)
        for p in app.inv.pkgs:
            (sl.select if p.selected else sl.deselect)(p.name)
        app.restored, app.sel_notice = None, ""
        b = self.query_one("#restored", Static)
        b.update("")
        b.add_class("-empty")
        self._refresh()

    def _resume(self) -> None:
        self._commit()
        self.app.push_screen(ReviewModal())

    @on(Button.Pressed, "#go")
    def action_continue(self) -> None:
        self._commit()
        self.app.save_current_selection()
        self.app.push_screen(ReviewModal())

    def _commit(self) -> None:
        items, pkgs = self._selected_items(), self._selected_pkgs()
        chosen = {i.key for i in items}
        for i in self.app.inv.items:
            i.selected = i.key in chosen
        names = {p.name for p in pkgs}
        for p in self.app.inv.pkgs:
            p.selected = p.name in names
        self.app.chosen_items, self.app.chosen_pkgs = items, pkgs


class ReviewModal(ModalScreen):
    BINDINGS = [Binding("escape", "back", "Back"), Binding("ctrl+q", "app.quit", "Quit", show=False)]
    DEFAULT_CSS = """
    ReviewModal { align: center middle; background: $background 70%; }
    ReviewModal #panel { width: 78; max-width: 95%; height: auto; max-height: 95%; border: round $primary;
                         background: $surface; padding: 1 2; }
    ReviewModal #title { text-style: bold; color: $primary; margin-bottom: 1; }
    ReviewModal #summary { height: auto; }
    ReviewModal #warn { height: auto; margin-top: 1; }
    ReviewModal #where { margin-top: 1; color: $text; }
    ReviewModal Select { margin-top: 0; }
    ReviewModal #explain { color: $text-muted; height: auto; margin-top: 1; }
    ReviewModal #buttons { height: 3; margin-top: 1; align-horizontal: right; }
    ReviewModal #buttons Button { margin-left: 2; }
    """

    def compose(self) -> ComposeResult:
        app = self.app
        self._staging = app.staging
        with Vertical(id="panel"):
            yield Label("Review & start", id="title")
            yield Static(id="summary")
            yield Static(id="warn")
            yield Label("Where should files go?", id="where")
            yield Select([
                ("Smart (recommended): folders & keys in place, configs to staging", "smart"),
                (f"Staging only: everything under {app.staging}", "staging"),
                ("In place: straight into ~ (never overwrites existing files)", "inplace"),
            ], value="smart", allow_blank=False, id="mode")
            yield Static(id="explain")
            with Horizontal(id="buttons"):
                yield Button("Back", id="back")
                yield Button("Start transfer", id="start", variant="primary")

    EXPLAIN = {
        "smart": "Folders, dotfiles and keys land in your home; app configs and app data go to "
                 "the staging folder so you can merge them by hand without breaking your new setup.",
        "staging": "Nothing touches your home. Everything is copied under the staging folder and "
                   "you move things over yourself. Safest option.",
        "inplace": "Everything is copied straight into ~. Existing files are never overwritten; "
                   "conflicting files are skipped. Can clash with configs the new system already provides.",
    }

    def on_mount(self) -> None:
        app = self.app
        items, pkgs = app.chosen_items, app.chosen_pkgs
        lines = []
        for g in GROUPS:
            gi = [i for i in items if i.group == g]
            if gi:
                lines.append(f"[b]{g:<10}[/] {len(gi):>4} items   [$primary]{human(sum(i.size_kb for i in gi)):>10}[/]")
        total = sum(i.size_kb for i in items)
        if items:
            lines.append(f"[b]{'total':<10}[/] {len(items):>4} items   [b $primary]{human(total):>10}[/]")
        nrepo = sum(p.kind == "repo" for p in pkgs)
        naur = len(pkgs) - nrepo
        _, tgt = _profiles(app.inv)
        foreign = naur > 0 or bool(tgt is not None and tgt.backend is not None
                                   and tgt.backend.foreign_helpers)
        detail = f"{nrepo} repo · {naur} AUR" if foreign else f"{nrepo} from repositories"
        lines.append(f"[b]{'packages':<10}[/] {len(pkgs):>4}         [dim]{detail}[/]")
        self.query_one("#summary", Static).update(Content.from_markup("\n".join(lines)))
        chosen = {p.name for p in pkgs}
        nleft = sum(1 for p in app.inv.pkgs if p.note and p.name not in chosen)
        if nleft:
            lines_left = (f"[dim]{nleft} package{'s' if nleft != 1 else ''} left out: "
                          "conflict with installed packages[/]")
        else:
            lines_left = ""

        warns = [lines_left] if lines_left else []
        risky = sum(r.risky for r in app.inv.repos)
        if risky:
            warns.append(f"[$warning]▲ {risky} git repo(s) have uncommitted/unpushed work. Commit and "
                         "push before wiping the old laptop.[/]")
        try:
            free = shutil.disk_usage(os.path.expanduser("~")).free
            if total * 1024 > free:
                warns.append(f"[b $error]✗ Not enough disk space:[/] need {human(total)}, only "
                             f"{human(free // 1024)} free here.")
            else:
                warns.append(f"[dim]{human(free // 1024)} free on this machine.[/]")
        except OSError:
            pass
        start = self.query_one("#start", Button)
        if not items and not pkgs:
            warns.insert(0, "[b $error]Nothing selected.[/] Go back and pick something to transfer.")
            start.disabled = True
        self.query_one("#warn", Static).update(Content.from_markup("\n".join(warns)))
        mode = app.mode if app.mode in self.EXPLAIN else "smart"
        self.query_one("#mode", Select).value = mode
        self._explain(mode)
        start.focus() if not start.disabled else self.query_one("#back", Button).focus()

    def _explain(self, mode: str) -> None:
        self.query_one("#explain", Static).update(self.EXPLAIN.get(mode, ""))

    @on(Select.Changed, "#mode")
    def _mode(self, ev: Select.Changed) -> None:
        if ev.value is not Select.BLANK:
            self._explain(str(ev.value))

    def action_back(self) -> None:
        self.dismiss()

    @on(Button.Pressed, "#back")
    def _back(self) -> None:
        self.dismiss()

    @on(Button.Pressed, "#start")
    def _start(self) -> None:
        val = self.query_one("#mode", Select).value
        self.app.mode = "smart" if val is Select.BLANK else str(val)
        self.app.save_current_selection()
        from .transfer import TransferScreen
        self.dismiss()
        self.app.switch_screen(TransferScreen())
