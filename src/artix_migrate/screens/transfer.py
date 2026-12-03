"""Transfer + Done screens."""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import stat
import subprocess
import time

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.content import Content
from textual.markup import escape as markup_escape
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.widgets import Button, DataTable, Footer, Input, ProgressBar, RichLog, Static

from .. import gnupg, sanitize
from ..conn import Conn, ConnError, ConnLost
from ..distros import OSProfile, get_profile
from ..inventory import EXCLUDES, Item, human
from ..widgets import StepBar

PROGRESS_RE = re.compile(r"^\s*([\d,]+)\s+(\d+)%\s+(\S+/s)\s+(\d+:\d{2}:\d{2})")
SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
IN_PLACE_GROUPS = ("folders", "secrets")
# executable / config files we never write into the real home (they can run code or open access)
RISKY_IN_PLACE = {
    ".ssh": ["authorized_keys", "authorized_keys2", "rc", "environment", "config", "config.d"],
    ".gnupg": ["gpg-agent.conf", "gpg.conf", "scdaemon.conf", "dirmngr.conf", "common.conf"],
    ".password-store": [".git/hooks"],
}
SECRET_DIRS = (".ssh", ".gnupg", ".password-store")
RISKY_NOTE = "left on old laptop (executable/config files: review manually)"
RESUME_HINT = "Interrupted? Re-run the same selection: it resumes where it stopped (rsync --partial)."
UNSAFE = "refused: unsafe path"
DRY_LABEL = ("DRY RUN - no files were copied or modified "
             "(the SSH host key you trusted was recorded in known_hosts)")


def clean(s: str) -> str:
    """Single-line display/log text: sanitize.clean() leaves \n and \t, which we also flatten."""
    return sanitize.clean(s).replace("\n", "?").replace("\t", " ")


def _name_ok(n: str) -> bool:
    return sanitize.safe_name(n) and "\n" not in n and "\t" not in n


def mk(markup: str, **vals: str) -> Content:
    """Markup template whose $placeholders are literal (never parsed) and cleaned."""
    return Content.from_markup(markup, **{k: clean(v) for k, v in vals.items()})


def dest_home(app) -> str:
    return getattr(app, "dest_home", None) or os.path.expanduser("~")


def rel_under_home(app, item: Item) -> str:
    home = (app.inv.home or "").rstrip("/")
    if home and item.path.startswith(home + "/"):
        return item.path[len(home) + 1:]
    if item.group == "config":
        return f".config/{item.name}"
    if item.group == "appdata":
        return f".local/share/{item.name}"
    return item.name


def _checked(base: str, *parts: str) -> str:
    for p in parts:
        if not _name_ok(p):
            raise ValueError(UNSAFE)
    path = os.path.join(base, *parts)
    if not sanitize.inside(base, path):      # realpath: also catches symlinked parents
        raise ValueError(UNSAFE)
    return path


def destination(app, item: Item) -> tuple[str, bool]:
    """(local destination path, ignore_existing). Raises ValueError for unsafe remote-supplied names."""
    if not _name_ok(item.name) or not _name_ok(item.group):
        raise ValueError(UNSAFE)
    def staged():
        return _checked(app.staging, item.group, item.name)

    def inplace():
        return _checked(dest_home(app), *rel_under_home(app, item).split("/"))
    if app.mode == "staging":
        return staged(), False
    if app.mode == "inplace":
        return inplace(), True
    if item.group in IN_PLACE_GROUPS:
        return inplace(), True
    return staged(), False


def is_staged(app, dest: str) -> bool:
    return os.path.realpath(dest).startswith(os.path.realpath(app.staging) + os.sep)


def extra_excludes(app, item: Item, dest: str) -> list[str]:
    if item.group != "secrets" or is_staged(app, dest):
        return []
    return ["/" + n for n in RISKY_IN_PLACE.get(item.name, [])]


def tighten_secret_dir(app, item: Item, dest: str) -> None:
    """In-place secrets dirs get 0700; never through a symlink, never outside dest_home."""
    if item.group != "secrets" or item.name not in SECRET_DIRS or is_staged(app, dest):
        return
    try:
        if os.path.islink(dest) or not os.path.isdir(dest) or not sanitize.inside(dest_home(app), dest):
            return
        os.chmod(dest, 0o700)
    except OSError:
        pass


def fenced(lines) -> list[str]:
    """Fenced block whose fence is longer than any backtick run inside (content cannot close it)."""
    lines = list(lines)
    longest = max((len(m) for ln in lines for m in re.findall(r"`+", ln)), default=0)
    f = "`" * max(3, longest + 1)
    return [f, *lines, f]


def safe_dest(app, item: Item) -> str:
    try:
        return destination(app, item)[0]
    except ValueError:
        return "(refused)"


def lock_down(path: str) -> None:
    """Strip group/other access below a staged destination (dirs 0700, files 0600/0700)."""
    def fix(p: str) -> None:
        try:
            st = os.lstat(p)
            if stat.S_ISLNK(st.st_mode):
                return
            os.chmod(p, 0o700 if stat.S_ISDIR(st.st_mode) else stat.S_IMODE(st.st_mode) & 0o700)
        except OSError:
            pass
    fix(path)
    if os.path.isdir(path) and not os.path.islink(path):
        for root, dirs, files in os.walk(path):
            for n in dirs + files:
                fix(os.path.join(root, n))


def _target_of(inv_or_app=None, target=None) -> OSProfile:
    if target is not None:
        return target
    inv = getattr(inv_or_app, "inv", inv_or_app)
    t = getattr(inv, "target", None)
    return t if t is not None else get_profile("arch")


def pick_helper(target: OSProfile) -> str:
    """First foreign-package helper of the target backend that is installed here, else ''."""
    be = target.backend
    if be is None:
        return ""
    for h in be.foreign_helpers:
        if shutil.which(h):
            return h
    return ""


def plan_install(pkgs, helper="", target: OSProfile | None = None):
    """-> (cmds, repo_names, foreign_names, skipped_foreign, dropped). Names are validated by the
    target backend before they reach argv; no backend -> no commands."""
    target = _target_of(None, target)
    be = target.backend
    if be is None:
        return [], [], [], [], []
    if helper is True:
        helper = be.foreign_helpers[0] if be.foreign_helpers else ""
    if helper not in be.foreign_helpers:
        helper = ""
    repo, foreign, dropped = [], [], []
    for p in pkgs:
        if p.kind not in ("repo", "aur"):
            continue
        if not be.valid_name(p.name):
            dropped.append(p.name)
            continue
        (repo if p.kind == "repo" else foreign).append(p.name)
    repo = list(dict.fromkeys(repo))
    foreign = list(dict.fromkeys(foreign))
    cmds = be.install_argv(repo) if repo else []
    skipped: list[str] = []
    if foreign:
        if helper:
            cmds.append([helper, "-S", "--needed", "--", *foreign])
        else:
            skipped = foreign
    return cmds, repo, foreign, skipped, dropped


def build_install_cmds(pkgs, have_helper=False, target: OSProfile | None = None) -> list[list[str]]:
    """argv lists (no shell). ``have_helper``: False, True (first foreign helper of the backend)
    or the helper's name. Foreign packages need a helper, else they are skipped."""
    return plan_install(pkgs, have_helper, target)[0]


def _fmt_bytes(n: float) -> str:
    return human(int(n / 1024))


LOST = "Connection to the old laptop was lost. Enter the password to reconnect"
SKIP_LOST = "skipped: connection lost"


class ReconnectModal(ModalScreen[bool]):
    """Asks for the password and re-opens the SSH master. Dismisses True once reconnected, False on Cancel.
    The password is only ever read from the Input, handed to conn.reconnect(), then cleared."""
    BINDINGS = [Binding("escape", "cancel", "Cancel", show=False)]
    DEFAULT_CSS = """
    ReconnectModal { align: center middle; }
    ReconnectModal #box { width: 64; height: auto; border: round $warning; background: $surface; padding: 1 2; }
    ReconnectModal #msg { margin-bottom: 1; }
    ReconnectModal #err { color: $error; height: auto; }
    ReconnectModal #btns { height: auto; align: right middle; margin-top: 1; }
    ReconnectModal #btns Button { margin-left: 1; }
    """

    def __init__(self, conn) -> None:
        super().__init__()
        self._conn = conn
        self._busy = False

    def compose(self) -> ComposeResult:
        with Vertical(id="box"):
            yield Static(Content(LOST), id="msg")
            yield Input(password=True, placeholder="password", id="pw")
            yield Static(Content(""), id="err")
            with Horizontal(id="btns"):
                yield Button("Cancel", id="cancel")
                yield Button("Reconnect", id="reconnect", variant="primary")

    def on_mount(self) -> None:
        self.query_one("#pw", Input).focus()

    def action_cancel(self) -> None:
        if not self._busy:
            self.dismiss(False)

    def on_input_submitted(self, ev: Input.Submitted) -> None:
        ev.stop()
        self.run_worker(self._try(), exclusive=True)

    def on_button_pressed(self, ev: Button.Pressed) -> None:
        ev.stop()
        if ev.button.id == "cancel":
            self.action_cancel()
        elif ev.button.id == "reconnect":
            self.run_worker(self._try(), exclusive=True)

    async def _try(self) -> None:
        if self._busy:
            return
        self._busy = True
        inp = self.query_one("#pw", Input)
        pw, inp.value = inp.value, ""
        err = self.query_one("#err", Static)
        err.update(Content("Reconnecting…"))
        try:
            await self._conn.reconnect(pw)
        except Exception as e:
            err.update(Content("Failed: " + clean(str(e) or type(e).__name__)))
            self._busy = False
            inp.focus()
            return
        finally:
            pw = ""
        self.dismiss(True)


class TransferScreen(Screen):
    BINDINGS = [Binding("escape", "cancel", "Cancel & finish"),
                Binding("ctrl+c", "cancel", "Cancel & finish", show=False)]
    DEFAULT_CSS = """
    TransferScreen #body { padding: 1 3; }
    TransferScreen #title { text-style: bold; color: $primary; margin-bottom: 1; }
    TransferScreen #overall { height: 3; border: round $panel; padding: 0 1; background: $surface; }
    TransferScreen ProgressBar { width: 1fr; }
    TransferScreen Bar { width: 1fr; }
    TransferScreen #stats { height: 1; margin: 1 0 0 0; }
    TransferScreen #now { height: 1; color: $text-muted; text-overflow: ellipsis; }
    TransferScreen #speed { width: 1fr; }
    TransferScreen #eta { width: auto; }
    TransferScreen DataTable { height: 1fr; min-height: 5; border: round $panel; background: $surface; margin-top: 1; }
    TransferScreen RichLog { height: 7; border: round $panel; background: $surface; margin-top: 1; }
    """

    def __init__(self) -> None:
        super().__init__()
        self._proc: asyncio.subprocess.Process | None = None
        self._cancel = False
        self._running_row: int | None = None
        self._spin = 0
        self._dry = False
        self.excluded: list[str] = []
        self.failures: list[tuple[Item, str]] = []
        self.warnings: list[Item] = []
        self.skipped_lost: list[Item] = []
        self.gnupg_notes: list[str] = []

    def compose(self) -> ComposeResult:
        self._dry = bool(getattr(self.app, "dry_run", False))
        yield StepBar(3)
        with Vertical(id="body"):
            yield Static("Transferring" + ("  (DRY RUN)" if self._dry else ""), id="title")
            with Horizontal(id="overall"):
                yield ProgressBar(total=100, show_eta=False, id="bar")
            with Horizontal(id="stats"):
                yield Static("Speed: —", id="speed")
                yield Static("ETA: —", id="eta")
            yield Static("Now: —", id="now")
            yield DataTable(id="items", cursor_type="none", zebra_stripes=True)
            yield RichLog(id="log", wrap=True)
        yield Footer()

    def on_mount(self) -> None:
        t = self.query_one(DataTable)
        t.add_column(" ", width=2, key="st")
        t.add_column("Group", width=10, key="grp")
        t.add_column("Name", key="name")
        t.add_column("Size", width=10, key="size")
        self.items: list[Item] = list(self.app.chosen_items)
        for i in self.items:
            t.add_row(Text("·", style="dim"), Text(clean(i.group)), Text(clean(i.name)), Text(human(i.size_kb)), key=i.key)
        self.total = sum(i.size_kb for i in self.items) * 1024 or 1
        self.query_one(ProgressBar).update(total=self.total, progress=0)
        self.set_interval(0.1, self._tick)
        self.run_transfer()

    # ---- ui helpers ----
    def _tick(self) -> None:
        if self._running_row is None:
            return
        self._spin = (self._spin + 1) % len(SPIN)
        self._set_status(self._running_row, SPIN[self._spin], "primary")

    def _set_status(self, idx: int, glyph: str, color: str = "") -> None:
        th = self.app.current_theme
        col = getattr(th, color, None) if color else None
        self.query_one(DataTable).update_cell(self.items[idx].key, "st", Text(glyph, style=col or "dim"))

    def _log(self, msg: str, color: str = "") -> None:
        col = getattr(self.app.current_theme, color, None) if color else None
        self.query_one(RichLog).write(Text(clean(msg), style=col or ""))

    def action_cancel(self) -> None:
        self._cancel = True
        if self._proc and self._proc.returncode is None:
            try:
                self._proc.terminate()
            except ProcessLookupError:
                pass

    # ---- core ----
    @work(exclusive=True)
    async def run_transfer(self) -> None:
        app = self.app
        app.transferred = []
        done_bytes = 0
        bar = self.query_one(ProgressBar)
        lost = False
        for idx, item in enumerate(self.items):
            if self._cancel or lost:
                app.transferred.append((item, "skipped"))
                if lost:
                    self.skipped_lost.append(item)
                    self._set_status(idx, "–", "warning")
                continue
            if not await self._ensure_conn():
                lost = True
                self._log(SKIP_LOST, "warning")
                app.transferred.append((item, "skipped"))
                self.skipped_lost.append(item)
                self._set_status(idx, "–", "warning")
                continue
            self._running_row = idx
            size = item.size_kb * 1024
            self.query_one("#now", Static).update(mk("Now: [b]$n[/]", n=item.name))
            try:
                dest, ignore = destination(app, item)
            except ValueError:
                self._finish_item(idx, item, "failed", UNSAFE)
                done_bytes += size
                continue
            staged = is_staged(app, dest)
            if not self._dry:
                try:
                    if staged:
                        self._make_staging(item)
                    os.makedirs(dest if item.is_dir else os.path.dirname(dest), exist_ok=True,
                                mode=0o700 if staged else 0o777)
                except OSError as e:
                    self._finish_item(idx, item, "failed", f"cannot create destination: {e}")
                    continue
            rdest = dest
            if self._dry and not item.is_dir and not os.path.isdir(os.path.dirname(dest)):
                rdest = os.path.dirname(dest).rstrip("/") + "/"   # rsync -n cannot create parents; nothing is written
            gpg_home = item.group == "secrets" and item.name == ".gnupg" and not staged and not self._dry
            keep_keyring = gpg_home and gnupg.has_own_keyring(dest)
            extra = extra_excludes(app, item, dest)
            if extra:
                self.excluded.append(f"{item.name}: " + ", ".join(e.lstrip("/") for e in extra))
            kw = {"dry_run": True} if self._dry else {}
            if staged or item.group == "secrets":
                kw["secure_modes"] = True
            locks = gnupg.LOCKS if item.group == "secrets" and item.name == ".gnupg" else []
            argv = app.conn.rsync_argv(item.path, rdest, excludes=[*EXCLUDES, *extra, *locks],
                                       ignore_existing=ignore, is_dir=item.is_dir, **kw)
            self._log(f"{item.group}/{item.name} → {dest}")
            try:
                rc, err = await self._rsync(argv, item, done_bytes, size, bar)
            except Exception as e:   # never leave a partial staged tree open
                rc, err = 125, f"internal error: {type(e).__name__}"
            if not self._dry:
                if staged:
                    lock_down(dest)
                else:
                    tighten_secret_dir(app, item, dest)
            if self._cancel:
                app.transferred.append((item, "skipped"))
                self._set_status(idx, "–", "warning")
                self._running_row = None
                self._log("Cancelled.", "warning")
                continue
            if rc == 23 and "No such file" in err and ("link_stat" in err or "change_dir" in err):
                rc = 1   # source itself is missing: a real failure, not a partial copy
            if rc in (0, 23, 24):
                if rc:
                    self.warnings.append(item)
                    self._log(f"{item.name}: finished with warnings (rsync {rc})", "warning")
                done_bytes += size
                bar.update(progress=min(done_bytes, self.total))
                good, msg = await self._finish_gnupg(item, dest, keep_keyring) if gpg_home else (True, "")
                if good:
                    self._finish_item(idx, item, "ok", warn=bool(rc))
                else:
                    self._finish_item(idx, item, "failed", "GnuPG: " + msg)
            else:
                lines = [l for l in err.splitlines() if l.strip()]
                keep = [l for l in lines if not l.startswith("rsync error")] or lines
                self._finish_item(idx, item, "failed",
                                  clean(" | ".join(keep[-3:])) if keep else f"rsync exited {rc}")
                done_bytes += size
                bar.update(progress=min(done_bytes, self.total))
        self._running_row = None
        self.query_one("#now", Static).update(Content("Now: finished" if not self._cancel else "Now: cancelled"))
        if not self._dry:
            try:
                self.write_notes()
            except OSError as e:
                self._log(f"Could not write notes: {e}", "error")
        await asyncio.sleep(0.8)
        app.switch_screen(DoneScreen())

    async def _finish_gnupg(self, item: Item, dest: str, keep_keyring: bool) -> tuple[bool, str]:
        if not hasattr(self.app.conn, "run"):
            return True, ""
        try:
            good, msg = await gnupg.finish(self.app.conn, Conn(local=True), item.path.rstrip("/"),
                                           dest, keep_keyring)
        except Exception as e:
            good, msg = False, f"check failed: {type(e).__name__}"
        self.gnupg_notes.append(msg)
        self._log("GnuPG: " + msg, "success" if good else "error")
        return good, msg

    async def _ensure_conn(self) -> bool:
        """True when the SSH master is usable (possibly after the user re-entered the password)."""
        conn = self.app.conn
        check = getattr(conn, "ensure_alive", None)
        if check is None:
            return True
        try:
            await check()
            return True
        except ConnLost:
            pass
        except ConnError:
            pass
        self._running_row = None
        self._log("Connection lost: waiting for the password to reconnect.", "warning")
        ok = await self.app.push_screen_wait(ReconnectModal(conn))
        if ok:
            self._log("Reconnected.", "success")
        return bool(ok)

    def _make_staging(self, item: Item) -> None:
        for d in (self.app.staging, os.path.join(self.app.staging, item.group)):
            os.makedirs(d, mode=0o700, exist_ok=True)
            os.chmod(d, 0o700)

    def _finish_item(self, idx: int, item: Item, result: str, err: str = "", warn: bool = False) -> None:
        self._running_row = None
        self.app.transferred.append((item, result))
        if result == "ok":
            self._set_status(idx, "✓", "warning" if warn else "success")
        else:
            self.failures.append((item, err))
            self._set_status(idx, "✗", "error")
            self._log(f"✗ {item.name}: {err}", "error")

    async def _rsync(self, argv, item, done_bytes, size, bar) -> tuple[int, str]:
        speed = self.query_one("#speed", Static)
        eta = self.query_one("#eta", Static)
        now = self.query_one("#now", Static)
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        except OSError as e:
            return 127, str(e)
        self._proc = proc
        errs: list[str] = []

        async def read_err():
            assert proc.stderr
            async for ln in proc.stderr:
                s = ln.decode(errors="replace").strip()
                if s:
                    errs.append(s)

        err_task = asyncio.create_task(read_err())
        assert proc.stdout
        buf = ""
        last_ui = 0.0
        while True:
            chunk = await proc.stdout.read(4096)
            if not chunk:
                break
            buf += chunk.decode(errors="replace")
            parts = re.split(r"[\r\n]", buf)
            buf = parts.pop()
            for ln in parts:
                if not ln.strip():
                    continue
                m = PROGRESS_RE.match(ln)
                if m:
                    cur = int(m.group(1).replace(",", ""))
                    t = time.monotonic()
                    if t - last_ui > 0.05:
                        last_ui = t
                        bar.update(progress=min(done_bytes + min(cur, size), self.total))
                        speed.update(mk("Speed: [b]$s[/]  [dim]$p%[/]", s=m.group(3), p=m.group(2)))
                        eta.update(mk("ETA: [b]$e[/]", e=m.group(4)))
                else:
                    now.update(mk("Now: [b]$n[/]", n=ln.strip()[-90:]))
        await proc.wait()
        await err_task
        self._proc = None
        return proc.returncode or 0, "\n".join(errs[-6:])

    # ---- notes ----
    def write_notes(self) -> None:
        app, inv = self.app, self.app.inv
        src = getattr(inv, "source", None)
        tgt = _target_of(inv)
        be = tgt.backend
        os.makedirs(app.staging, mode=0o700, exist_ok=True)
        os.chmod(app.staging, 0o700)
        L = [f"# Migration notes", "",
             f"From **{clean(inv.hostname) or 'old laptop'}** ({clean(inv.distro) or '?'}, "
             f"init: {clean(inv.init) or '?'}). "
             f"Mode: `{app.mode}`. Generated {time.strftime('%Y-%m-%d %H:%M')}.", ""]
        if src is not None:
            L += [f"Migrated from **{clean(src.name)}** to **{clean(tgt.name)}**.", ""]
        pkg_note = clean(getattr(inv, "pkg_note", "") or "")
        if pkg_note:
            L += [pkg_note, ""]
        L += ["## Transferred", ""]
        for item, res in app.transferred:
            L.append(f"- [{res}] {clean(item.group)}/{clean(item.name)} ({human(item.size_kb)}) "
                     f"-> `{clean(safe_dest(app, item))}`")
        if self.failures:
            L += ["", "## Failures", ""] + [f"- {clean(i.group)}/{clean(i.name)}: {clean(e)}" for i, e in self.failures]
        if self.skipped_lost:
            L += ["", "## Skipped (connection lost)", ""]
            L += [f"- {clean(i.group)}/{clean(i.name)}: {SKIP_LOST}" for i in self.skipped_lost]
        if self.warnings:
            L += ["", "## Finished with warnings (partial or vanished files)", ""]
            L += [f"- {clean(i.group)}/{clean(i.name)}" for i in self.warnings]
        if self.excluded:
            L += ["", f"## {RISKY_NOTE}", ""] + [f"- {clean(e)}" for e in self.excluded]
        if self.gnupg_notes:
            L += ["", "## GnuPG", ""] + [f"- {clean(m)}" for m in self.gnupg_notes]
        L += ["", "## Resume", "", RESUME_HINT]
        L += ["", "## Explicitly installed packages (old laptop)", "", *fenced(map(clean, inv.explicit_raw))]
        if getattr(inv, "foreign_raw", None) or (be is not None and be.foreign_helpers):
            L += ["", "## Packages not in any repository (old laptop)", "", *fenced(map(clean, inv.foreign_raw))]
        if inv.pkgs_skipped:
            L += ["", f"## Skipped (system-level or not available on {clean(tgt.name)})", "",
                  *fenced(map(clean, inv.pkgs_skipped))]
        if inv.services.strip():
            L += ["", f"## Services on the old laptop (port to {clean(tgt.init_hint) or 'the target init'})", "",
                  *fenced(sanitize.clean(inv.services.strip()).split("\n"))]
        risky = [r for r in inv.repos if r.risky]
        if risky:
            L += ["", "## Git repos needing attention", ""]
            for r in risky:
                L.append(f"- `{clean(r.path)}`: {r.dirty} dirty, {r.unpushed} unpushed, "
                         f"{r.remotes} remotes, {r.stashes} stashes")
        fd = os.open(os.path.join(app.staging, "MIGRATION_NOTES.md"),
                     os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write("\n".join(L) + "\n")


class DoneScreen(Screen):
    BINDINGS = [Binding("q", "quit", "Quit"), Binding("o", "open", "Open staging"),
                Binding("escape", "quit", "Quit", show=False)]
    DEFAULT_CSS = """
    DoneScreen #scroll { padding: 1 3; }
    DoneScreen .card { border: round $panel; background: $surface; padding: 1 2; margin-bottom: 1; height: auto; }
    DoneScreen #hero { text-align: center; text-style: bold; color: $success; margin: 1 0; }
    DoneScreen #buttons { height: auto; align: center middle; }
    DoneScreen #buttons Button { margin: 0 1; }
    DoneScreen #result { text-align: center; height: auto; margin-top: 1; }
    DoneScreen .head { text-style: bold; color: $primary; }
    """

    def compose(self) -> ComposeResult:
        app = self.app
        dry = bool(getattr(app, "dry_run", False))
        res = app.transferred
        ok = [i for i, r in res if r == "ok"]
        bad = [(i, r) for i, r in res if r == "failed"]
        skipped = [i for i, r in res if r == "skipped"]
        total = sum(i.size_kb for i in ok)
        notes = os.path.join(app.staging, "MIGRATION_NOTES.md")
        tgt = _target_of(app)
        be = tgt.backend
        pkg_line = (f"☐ Install packages ({be.label}"
                    + (" / " + ", ".join(be.foreign_helpers) if be.foreign_helpers else "") + ")\n"
                    if be is not None else "")
        init_line = tgt.init_hint if tgt.init_hint not in ("", "unknown") else "the new init system"
        yield StepBar(4)
        with VerticalScroll(id="scroll"):
            if dry:
                yield Static(DRY_LABEL, id="hero")
            elif bad:
                yield Static(f"✦  Mostly there. {len(bad)} item(s) need a look  ✦", id="hero")
            else:
                yield Static("✦  Migration complete  ✦", id="hero")
            where = ["$ok transferred ([b]$size[/])"]
            if bad:
                where.append(f"[$error]{len(bad)} failed[/]")
            if skipped:
                where.append(f"[$warning]{len(skipped)} skipped[/]")
            by: dict[str, int] = {"staged": 0, "placed": 0}
            for i in ok:
                by["staged" if is_staged(app, safe_dest(app, i)) else "placed"] += 1
            tail = [f"Staged in [b]$stg[/]: {by['staged']} item(s)",
                    f"Placed in your home: {by['placed']} item(s)"]
            if not dry:
                tail.append("Notes: [b]$notes[/]")
            yield Static(mk("  ·  ".join(where) + "\n\n" + "\n".join(tail), ok=str(len(ok)),
                            size=human(total), stg=app.staging, notes=notes), classes="card")
            yield Static(RESUME_HINT, classes="card")
            if bad:
                yield Static(mk("[$error b]Failed[/]") + Content("\n" + "\n".join(
                    f"✗ {clean(i.group)}/{clean(i.name)}" for i, _ in bad)), classes="card")
            yield Static(
                "[b $primary]Next steps[/]\n"
                + pkg_line
                + f"☐ Port services to {markup_escape(init_line)} (see the notes file)\n"
                f"☐ Review staged dotfiles in {markup_escape(app.staging)}/dotfiles and "
                f"{markup_escape(app.staging)}/config, copy what you want\n"
                "☐ Re-run toolchains via mise (node, python, rust, …)\n"
                "☐ Don't wipe the old laptop yet. Live with this one for a week first",
                classes="card")
            with Horizontal(id="buttons"):
                if app.chosen_pkgs and not dry and be is not None:
                    yield Button("Install packages", id="install", variant="primary")
                yield Button("Open staging folder", id="open")
                yield Button("Quit", id="quit", variant="error")
            yield Static("", id="result")
        yield Footer()

    def action_quit(self) -> None:
        self.app.exit()

    def action_open(self) -> None:
        if getattr(self.app, "dry_run", False):
            return
        os.makedirs(self.app.staging, mode=0o700, exist_ok=True)
        try:
            subprocess.Popen(["xdg-open", self.app.staging], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
        except OSError as e:
            self.query_one("#result", Static).update(mk("[$error]xdg-open failed: $e[/]", e=str(e)))

    def on_button_pressed(self, ev: Button.Pressed) -> None:
        if ev.button.id == "quit":
            self.action_quit()
        elif ev.button.id == "open":
            self.action_open()
        elif ev.button.id == "install":
            self.install()

    def install(self) -> None:
        if getattr(self.app, "dry_run", False):
            return
        tgt = _target_of(self.app)
        be = tgt.backend
        r = self.query_one("#result", Static)
        if be is None:
            r.update(mk("[$warning]Package install is not available for this target (files only).[/]"))
            return
        pk = list(self.app.chosen_pkgs)
        helper = pick_helper(tgt)
        cmds, repo, foreign, skipped, dropped = plan_install(pk, helper, tgt)
        failed = []
        with self.app.suspend():
            for c in cmds:
                print("\n$ " + " ".join(c), flush=True)
                if subprocess.run(c).returncode != 0:
                    failed.append(c[0] if c[0] != "sudo" else be.label)
            if skipped:
                names = "/".join(be.foreign_helpers) or "helper"
                print(f"\n{names} not found; skipping packages not in the {be.label} repositories: "
                      + " ".join(skipped))
                failed.append(f"{be.foreign_helpers[0] if be.foreign_helpers else 'helper'} (missing)")
            try:
                input("\nPress Enter to return… ")
            except EOFError:
                pass
        if failed:
            r.update(mk("[$error]Install finished with problems: $f[/]", f=", ".join(failed)))
        elif be.foreign_helpers:
            r.update(mk(f"[$success]✓ Installed {len(repo)} repo and {len(foreign)} foreign package(s)[/]"))
        else:
            r.update(mk(f"[$success]✓ Installed {len(repo)} package(s) with {be.label}[/]"))
