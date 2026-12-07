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
from textual.widgets import (Button, DataTable, Footer, Input, Label, Select, SelectionList,
                             Static, TabbedContent, TabPane)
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
RENDER_LIMIT = 2000          # rows drawn per list; a/n/i still act on every match
DEBOUNCE = 0.15
FILTER_TABS = (*GROUPS, "packages", "git")
_NONE, _MORE = "\x00none", "\x00more"   # disabled placeholder rows (never real keys)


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


class _Filter(Input):
    """One-line filter box. Esc clears it and hands focus back to the list."""
    BINDINGS = [Binding("escape", "clear_filter", "Clear filter")]

    def action_clear_filter(self) -> None:
        self.screen.clear_filter(self.id.removeprefix("flt-"))


class SelectScreen(Screen):
    BINDINGS = [
        Binding("ctrl+n", "continue", "Continue"),
        Binding("slash", "focus_filter", "Filter"),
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
    SelectScreen .frow { height: 1; }
    SelectScreen .frow Input { width: 1fr; height: 1; border: none; padding: 0 1; }
    SelectScreen .fcount { width: auto; max-width: 70%; color: $text-muted; padding: 0 1; }
    SelectScreen #conflict { height: auto; color: $warning; }
    SelectScreen #conflict.-empty { display: none; }
    SelectScreen #pkgnote { height: auto; margin: 0 2; color: $warning; }
    SelectScreen #pkgnote.-empty { display: none; }
    SelectScreen #bar { height: 3; border: round $primary; background: $surface; padding: 0 2;
                        margin: 0 2; }
    SelectScreen #summary { width: 1fr; content-align: left middle; height: 1; margin-top: 0; }
    SelectScreen #bar Button { min-width: 16; height: 1; border: none; margin: 0; }
    """

    def compose(self) -> ComposeResult:
        inv = self.app.inv
        self._init_model()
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
            yield Static(f"{hints[tid]}  [dim]a all · n none · i invert · / filter · space toggle[/]",
                         classes="hint")
            yield from self._frow(tid)
            yield SelectionList[str](*self._options(tid), id=f"sl-{tid}")
            if not inv.by_group(tid):
                yield Static("[dim]Nothing found here.[/]", classes="foot")
        elif tid == "packages":
            yield Static("Explicitly installed packages missing on this machine.  "
                         "[dim]a all · n none · i invert · / filter[/]", classes="hint")
            yield Static("", id="conflict", classes="-empty")
            yield from self._frow(tid)
            yield SelectionList[str](*self._options(tid), id="sl-packages")
            yield Static(f"[dim]{inv.pkgs_installed} already installed here · "
                         f"{len(inv.pkgs_skipped)} skipped as system-level or unavailable[/]",
                         classes="foot")
        elif tid == "git":
            yield Static("Git repositories found on the old laptop.", classes="hint")
            yield from self._frow(tid)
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
        self._repo_rows = [(self._repo_path(r, home), r) for r in repos]
        self._render_repos()
        n = sum(r.risky for r in repos)
        self.query_one("#legend", Static).update(
            f"[$warning]■[/] {n} of {len(repos)} repos need attention: commit/push these before "
            "wiping the old laptop. Git history is copied as part of the folder, but unpushed work "
            "is only safe once it lives on a remote." if n else
            "[$success]All repositories are clean and pushed.[/]")
        for tid in FILTER_TABS:
            self._update_counter(tid)
        self._refresh()

    def on_selection_list_selected_changed(self, ev: SelectionList.SelectedChanged) -> None:
        tid = (ev.selection_list.id or "").removeprefix("sl-")
        if tid in self._shown:
            self._dirty.add(tid)
        if not self._refresh_pending:      # a rebuild fires one event per row: coalesce them
            self._refresh_pending = True
            self.call_later(self._flush_events)

    def _flush_events(self) -> None:
        self._refresh_pending = False
        dirty, self._dirty = self._dirty, set()
        for tid in dirty:
            self._sync(tid)
        self._refresh()

    # ---- model: the single source of truth for ticks ---------------------
    def _init_model(self) -> None:
        inv = self.app.inv
        self._m = {"items": {i.key: bool(i.selected) for i in inv.items},
                   "pkgs": {p.name: bool(p.selected) for p in inv.pkgs}}
        self._ents: dict[str, list[tuple[str, str]]] = {}
        self._objs: dict[str, dict] = {}
        for g in GROUPS:
            its = inv.by_group(g)
            self._ents[g] = [(i.key, f"{i.name} {i.note}".lower()) for i in its]
            self._objs[g] = {i.key: i for i in its}
        self._ents["packages"] = [(p.name, f"{p.name} {p.note} {p.kind}".lower()) for p in inv.pkgs]
        self._objs["packages"] = {p.name: p for p in inv.pkgs}
        self._q = {t: "" for t in FILTER_TABS}
        self._matches = {t: [k for k, _ in self._ents[t]] for t in (*GROUPS, "packages")}
        self._shown = {t: [] for t in (*GROUPS, "packages")}
        self._ftimers: dict = {}
        self._dirty: set[str] = set()
        self._refresh_pending = False
        self._repo_rows: list = []
        self._repo_matches = 0

    def _mdl(self, tid: str) -> dict[str, bool]:
        return self._m["pkgs" if tid == "packages" else "items"]

    def _prompt(self, tid: str, key: str) -> Content:
        o = self._objs[tid][key]
        return _pkg_prompt(o) if tid == "packages" else _item_prompt(o)

    def _options(self, tid: str) -> list:
        """Recompute the matches for `tid` and return the rows to draw (ticks come from the model)."""
        q = self._q[tid].strip().lower()
        ents = self._ents[tid]
        matches = [k for k, h in ents if q in h] if q else [k for k, _ in ents]
        self._matches[tid] = matches
        shown = matches[:RENDER_LIMIT]
        self._shown[tid] = shown
        model = self._mdl(tid)
        opts = [Selection(self._prompt(tid, k), k, model.get(k, False)) for k in shown]
        if not matches and ents:
            opts = [Selection(Content.styled("No matches", "dim"), _NONE, False, disabled=True)]
        elif len(matches) > len(shown):
            opts.append(Selection(Content.styled(
                f"+{len(matches) - len(shown)} more, refine the filter", "dim"),
                _MORE, False, disabled=True))
        return opts

    def _sync(self, tid: str) -> None:
        """Write the widget's ticks back into the model (rendered rows only)."""
        try:
            sl = self.query_one(f"#sl-{tid}", SelectionList)
        except NoMatches:
            return
        on = set(sl.selected)
        model = self._mdl(tid)
        for k in self._shown[tid]:
            if k in model:
                model[k] = k in on

    def _sync_all(self) -> None:
        for tid in self._shown:
            self._sync(tid)

    def _rebuild(self, tid: str, keep_view: bool = False, sync: bool = True) -> None:
        try:
            sl = self.query_one(f"#sl-{tid}", SelectionList)
        except NoMatches:
            return
        if sync:
            self._sync(tid)    # never lose a tick the model has not heard about yet
        hl, sy = sl.highlighted, sl.scroll_y
        opts = self._options(tid)
        sl.clear_options()
        sl.add_options(opts)
        if keep_view and hl is not None and hl < len(opts):
            sl.highlighted = hl
            self.call_after_refresh(sl.scroll_to, y=sy, animate=False)
        elif opts:
            sl.highlighted = 0
            self.call_after_refresh(sl.scroll_to, y=0, animate=False)
        self._update_counter(tid)

    # ---- filter ----------------------------------------------------------
    @staticmethod
    def _frow(tid: str) -> ComposeResult:
        with Horizontal(classes="frow"):
            yield _Filter(placeholder="/ to filter", id=f"flt-{tid}", select_on_focus=False)
            yield Static("", id=f"cnt-{tid}", classes="fcount")

    def _update_counter(self, tid: str) -> None:
        if tid == "git":
            m, total = self._repo_matches, len(self._repo_rows)
        else:
            m, total = len(self._matches[tid]), len(self._ents[tid])
        shown = min(m, RENDER_LIMIT)
        txt = f"{shown} of {total} shown"
        if m > RENDER_LIMIT:
            txt = (f"first {shown} of {m} matches shown ({total} total); "
                   + ("a/n/i apply to all of them" if tid != "git" else "refine the filter"))
        try:
            self.query_one(f"#cnt-{tid}", Static).update(Content(txt))
        except NoMatches:
            pass

    def _active_tid(self) -> str:
        return self.query_one("#tabs", TabbedContent).active.removeprefix("tab-")

    def action_focus_filter(self) -> None:
        tid = self._active_tid()
        if tid in FILTER_TABS:
            self.query_one(f"#flt-{tid}", Input).focus()

    @on(Input.Changed)
    def _filter_changed(self, ev: Input.Changed) -> None:
        iid = ev.input.id or ""
        if not iid.startswith("flt-"):
            return
        ev.stop()
        tid = iid.removeprefix("flt-")
        old = self._ftimers.pop(tid, None)
        if old is not None:
            old.stop()
        if ev.value == self._q[tid]:
            return
        self._ftimers[tid] = self.set_timer(DEBOUNCE, lambda: self._apply_filter(tid))

    def _apply_filter(self, tid: str) -> None:
        self._ftimers.pop(tid, None)
        try:
            val = self.query_one(f"#flt-{tid}", Input).value
        except NoMatches:
            return
        if val == self._q[tid]:
            return
        self._q[tid] = val
        self._redraw(tid)

    def _redraw(self, tid: str, sync: bool = True) -> None:
        if tid == "git":
            self._render_repos()
        else:
            self._rebuild(tid, sync=sync)

    def clear_filter(self, tid: str) -> None:
        old = self._ftimers.pop(tid, None)
        if old is not None:
            old.stop()
        inp = self.query_one(f"#flt-{tid}", Input)
        had = bool(self._q[tid]) or bool(inp.value)
        self._q[tid] = ""
        inp.value = ""
        if had:
            self._redraw(tid)
        target = "#repos" if tid == "git" else f"#sl-{tid}"
        self.query_one(target).focus()

    # ---- repos table -----------------------------------------------------
    @staticmethod
    def _repo_path(r, home: str) -> str:
        path = r.path[len(home):].lstrip("/") or r.path if home and r.path.startswith(home) else r.path
        return "~/" + path if home and r.path.startswith(home) else path

    def _render_repos(self) -> None:
        try:
            t = self.query_one("#repos", DataTable)
        except NoMatches:
            return
        q = self._q["git"].strip().lower()
        rows = [(p, r) for p, r in self._repo_rows if q in p.lower()] if q else self._repo_rows
        self._repo_matches = len(rows)
        t.clear()

        def cell(v, bad):
            s = str(v)
            return Content.from_markup(f"[b $warning]{s}[/]" if bad else f"[dim]{s}[/]")

        for path, r in rows[:RENDER_LIMIT]:
            tint = "$warning" if r.risky else ""
            t.add_row(Content.styled(_lit(path), tint) if tint else Content(_lit(path)),
                      cell(r.dirty, r.dirty), cell(r.unpushed, r.unpushed),
                      Content.from_markup("[b $warning]none[/]" if r.remotes == 0
                                          else f"[dim]{r.remotes}[/]"),
                      cell(r.stashes, r.stashes))
        if not rows and self._repo_rows:
            t.add_row(Content.styled("No matches", "dim"), "", "", "", "")
        elif len(rows) > RENDER_LIMIT:
            t.add_row(Content.styled(f"+{len(rows) - RENDER_LIMIT} more, refine the filter", "dim"),
                      "", "", "", "")
        self._update_counter("git")

    # ---- state -----------------------------------------------------------
    def _selected_items(self) -> list[Item]:
        self._sync_all()
        m = self._m["items"]
        return [i for i in self.app.inv.items if m.get(i.key)]

    def _selected_pkgs(self) -> list[Pkg]:
        self._sync("packages")
        m = self._m["pkgs"]
        return [p for p in self.app.inv.pkgs if m.get(p.name)]

    def _refresh(self) -> None:
        inv = self.app.inv
        items, pkgs = self._selected_items(), self._selected_pkgs()
        kb = sum(i.size_kb for i in items)
        self.query_one("#summary", Static).update(Content.from_markup(
            f"[b]{len(items)}[/] items · [b $primary]{human(kb)}[/] to copy · [b]{len(pkgs)}[/] packages"))
        per: dict[str, int] = {}
        for i in items:
            per[i.group] = per.get(i.group, 0) + 1
        left = sum(1 for p in inv.pkgs if p.note and not self._m["pkgs"].get(p.name))
        try:
            self._conflict_banner(left)
            tabs = self.query_one("#tabs", TabbedContent)
            for g in GROUPS:
                tabs.get_tab(f"tab-{g}").label = f"{LABELS[g]} {per.get(g, 0)}/{len(inv.by_group(g))}"
            tabs.get_tab("tab-packages").label = (f"Packages {len(pkgs)}/{len(inv.pkgs)}"
                                                  + (f" ⚠{left}" if left else ""))
            risky = sum(r.risky for r in inv.repos)
            tabs.get_tab("tab-git").label = f"Git {risky}!" if risky else "Git"
        except NoMatches:   # tab strip not built yet: _Tabs.Ready triggers _populate -> _refresh
            return

    def _conflict_banner(self, n: int) -> None:
        b = self.query_one("#conflict", Static)
        if n:
            b.update(Content(
                f"⚠ {n} package{'s' if n != 1 else ''} left out (conflict with installed ones). "
                "Tick to try anyway; the installer skips real conflicts."))
            b.remove_class("-empty")
        else:
            b.update("")
            b.add_class("-empty")

    # ---- actions ---------------------------------------------------------
    def _bulk(self, how: str) -> None:
        tid = self._active_tid()
        if tid not in (*GROUPS, "packages"):
            return
        self._sync(tid)
        model = self._mdl(tid)
        for k in self._matches[tid]:       # every match, rendered or not
            model[k] = (True if how == "all" else False if how == "none" else not model[k])
        self._rebuild(tid, keep_view=True, sync=False)
        self._refresh()

    def action_select_all(self) -> None:
        self._bulk("all")

    def action_select_none(self) -> None:
        self._bulk("none")

    def action_invert(self) -> None:
        self._bulk("invert")

    def action_quit(self) -> None:
        self.app.exit()

    def action_reset(self) -> None:
        app = self.app
        if app.default_selection is None:
            return
        selection.reset_to_defaults(app.inv, app.default_selection)
        self._m = {"items": {i.key: bool(i.selected) for i in app.inv.items},
                   "pkgs": {p.name: bool(p.selected) for p in app.inv.pkgs}}
        for tid in FILTER_TABS:
            old = self._ftimers.pop(tid, None)
            if old is not None:
                old.stop()
            self._q[tid] = ""
            self.query_one(f"#flt-{tid}", Input).value = ""
            self._redraw(tid, sync=False)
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
