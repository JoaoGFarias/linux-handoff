from __future__ import annotations

import os
import re
import time

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.content import Content
from textual.screen import ModalScreen, Screen
from textual.widgets import Button, Footer, Input, Label, LoadingIndicator, OptionList, Select, Static
from textual.widgets.option_list import Option

from .. import distros
from ..conn import Conn, ConnError, scan_network
from ..sanitize import clean, safe_host, safe_user
from ..widgets import StepBar

USER_RE = re.compile(r"^[^\s\x00-\x1f\x7f-\x9f-][^\s\x00-\x1f\x7f-\x9f]*$")
BANNER_MAX = 60


class HostKeyModal(ModalScreen[bool]):
    """Unknown SSH host key: the user must compare the fingerprint out-of-band."""
    BINDINGS = [Binding("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    HostKeyModal { align: center middle; background: $background 70%; }
    HostKeyModal #panel { width: 80; max-width: 95%; height: auto; border: round $warning;
                          background: $surface; padding: 1 2; }
    HostKeyModal #hk-title { text-style: bold; color: $warning; margin-bottom: 1; }
    HostKeyModal #hk-fp { margin: 1 0; text-style: bold; }
    HostKeyModal #hk-buttons { height: 3; margin-top: 1; align-horizontal: right; }
    HostKeyModal #hk-buttons Button { margin-left: 2; }
    """

    def __init__(self, host: str, port: int, fingerprint: str) -> None:
        super().__init__()
        self._host, self._port, self._fp = host, port, fingerprint

    def compose(self) -> ComposeResult:
        with Vertical(id="panel"):
            yield Static("Unknown host key", id="hk-title")
            yield Static(Content.assemble("Host: ", clean(self._host), f"   Port: {self._port}"))
            yield Static(Content.assemble("Fingerprint: ", (clean(self._fp), "b")), id="hk-fp")
            yield Static(
                "This machine has never connected to this host. Compare the fingerprint above "
                "with the one shown on the OLD laptop by prepare-source, or by running:\n\n"
                "    ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub\n\n"
                "Only trust it if they match; otherwise someone on the network may be "
                "impersonating it.")
            with Horizontal(id="hk-buttons"):
                yield Button("Cancel", id="cancel")
                yield Button("Trust this host", id="trust", variant="warning")

    def on_mount(self) -> None:
        self.query_one("#cancel", Button).focus()

    def action_cancel(self) -> None:
        self.dismiss(False)

    @on(Button.Pressed, "#cancel")
    def _cancel(self) -> None:
        self.dismiss(False)

    @on(Button.Pressed, "#trust")
    def _trust(self) -> None:
        self.dismiss(True)


class ConnectScreen(Screen):
    BINDINGS = [
        Binding("escape", "app.quit", "Quit"),
        Binding("ctrl+q", "app.quit", "Quit"),
        Binding("ctrl+s", "scan", "Scan network"),
    ]
    DEFAULT_CSS = """
    ConnectScreen { align: center top; }
    ConnectScreen #body { align: center middle; width: 100%; height: 1fr; }
    ConnectScreen #card {
        width: 72; max-width: 100%; height: auto; max-height: 100%;
        padding: 0 3; background: $surface; border: round $primary;
    }
    ConnectScreen #title { text-style: bold; color: $primary; width: 100%; text-align: center; }
    ConnectScreen #tagline { color: $text-muted; width: 100%; text-align: center; }
    ConnectScreen .lbl { color: $text-muted; }
    ConnectScreen Input { border: round $panel; background: $background; }
    ConnectScreen Input:focus { border: round $primary; }
    ConnectScreen .row { height: auto; }
    ConnectScreen .row > Vertical { height: auto; width: 1fr; }
    ConnectScreen .row > Vertical:first-child { margin-right: 2; }
    ConnectScreen #portcol { width: 14; }
    ConnectScreen #hostcol { width: 1fr; }
    ConnectScreen #found { height: auto; max-height: 7; border: round $panel;
                           background: $background; display: none; }
    ConnectScreen #scanstatus { color: $text-muted; height: auto; }
    ConnectScreen #buttons { height: auto; align-horizontal: right; }
    ConnectScreen #buttons Button { margin-left: 2; }
    ConnectScreen #error { color: $error; border: round $error; padding: 0 1; margin-top: 1;
                           height: auto; display: none; }
    ConnectScreen #demo { color: $warning; border: round $warning; padding: 0 1; margin-top: 1;
                          height: auto; display: none; }
    ConnectScreen.-demo #demo { display: block; }
    ConnectScreen.-demo .formfield { display: none; }
    """

    def __init__(self) -> None:
        super().__init__()
        self._busy = False
        self._scanning = False
        self._seen: set[str] = set()

    def compose(self) -> ComposeResult:
        yield StepBar(0)
        with VerticalScroll(id="body"):
            with Vertical(id="card"):
                yield Static("linux-handoff", id="title")
                yield Static("Bring your old Linux laptop home", id="tagline")
                yield Static("Demo mode: this machine is the old laptop", id="demo")
                with Horizontal(id="row", classes="row formfield"):
                    with Vertical(id="hostcol"):
                        yield Label("Host", classes="lbl")
                        yield Input(placeholder="192.168.1.20 or old-laptop.local", id="host")
                    with Vertical(id="portcol"):
                        yield Label("Port", classes="lbl")
                        yield Input("22", id="port", type="integer")
                with Horizontal(id="credrow", classes="row formfield"):
                    with Vertical():
                        yield Label("User", classes="lbl")
                        yield Input(os.environ.get("USER", ""), id="user")
                    with Vertical():
                        yield Label("Password", classes="lbl")
                        yield Input(placeholder="empty = SSH keys", password=True, id="password")
                with Horizontal(id="osrow", classes="row"):
                    with Vertical():
                        yield Label("Source OS (old laptop)", classes="lbl")
                        yield Select(self._os_options(), value=self._os_default("source"),
                                     allow_blank=False, id="source-os")
                    with Vertical():
                        yield Label("Target OS (this machine)", classes="lbl")
                        yield Select(self._os_options(), value=self._os_default("target"),
                                     allow_blank=False, id="target-os")
                yield OptionList(id="found")
                yield Static("", id="scanstatus")
                yield Static("", id="error")
                with Horizontal(id="buttons"):
                    yield Button("Scan network", id="scan", classes="formfield")
                    yield Button("Connect", id="connect", variant="primary")
        yield Footer()

    def _os_options(self) -> list[tuple[str, str]]:
        opts = [("Auto-detect", "auto")]
        for p in distros.list_profiles(self.app.config.profiles):
            opts.append((f"{clean(p.name)} ({p.id})", p.id))
        return opts

    def _os_default(self, side: str) -> str:
        """CLI value, else config value, else auto; anything unknown falls back to auto."""
        app = self.app
        v = getattr(app, f"{side}_os") or getattr(app.config, f"{side}_os") or "auto"
        return v if v == "auto" or any(p.id == v for p in app.config.profiles) or \
            any(p.id == v for p in distros.list_profiles()) else "auto"

    def on_mount(self) -> None:
        self.set_class(self.app.demo, "-demo")
        target = "#connect" if self.app.demo else "#host"
        sel = None if self.app.demo else self.app.saved_selection()
        if sel is not None and sel.host:
            self.query_one("#host", Input).value = sel.host
            self.query_one("#port", Input).value = str(sel.port)
            if sel.user:
                self.query_one("#user", Input).value = sel.user
                target = "#password"   # never stored: the user types it
        self.query_one(target).focus()

    # ---- network scan ----
    def action_scan(self) -> None:
        if not self.app.demo:
            self._start_scan()

    @on(Button.Pressed, "#scan")
    def _start_scan(self) -> None:
        if self._scanning:
            return
        self._scanning = True
        self._seen.clear()
        found = self.query_one("#found", OptionList)
        found.clear_options()
        found.display = False
        self.query_one("#scan", Button).disabled = True
        self._t0 = time.monotonic()
        self._frame = 0
        self._tick = self.set_interval(0.1, self._spin)
        self.run_worker(self._do_scan(), exclusive=True, group="scan")

    def _spin(self) -> None:
        self._frame += 1
        f = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"[self._frame % 10]
        n = len(self._seen)
        self.query_one("#scanstatus", Static).update(
            f"[$primary]{f}[/] Scanning local network for SSH hosts… {n} found")

    def _on_found(self, ip: str, *rest: str) -> None:
        # LAN-derived data: show IP + cleaned/truncated banner only (no hostname, no DNS).
        banner = rest[-1] if rest else ""
        if ip in self._seen or not safe_host(ip):
            return
        self._seen.add(ip)
        found = self.query_one("#found", OptionList)
        found.display = True
        label = Content.assemble(f"{clean(ip):<16}", (clean(banner)[:BANNER_MAX], "dim"))
        found.add_option(Option(label, id=ip))

    async def _do_scan(self) -> None:
        status = self.query_one("#scanstatus", Static)
        try:
            n = await scan_network(self._on_found)
            msg = (f"Found {n} SSH host(s). Pick one below." if n
                   else "No SSH hosts found. Enter the address by hand.")
        except Exception as e:  # noqa: BLE001
            msg = Content.styled(clean(f"Scan failed: {e}"), "$error")
        self._tick.stop()
        self._scanning = False
        status.update(msg)
        self.query_one("#scan", Button).disabled = False

    @on(OptionList.OptionSelected, "#found")
    def _picked(self, ev: OptionList.OptionSelected) -> None:
        self.query_one("#host", Input).value = str(ev.option.id)
        self.query_one("#user", Input).focus()

    # ---- connect ----
    @on(Input.Submitted)
    def _submitted(self, ev: Input.Submitted) -> None:
        order = ["host", "port", "user", "password"]
        if ev.input.id == "password" or self.app.demo:
            self._connect()
        elif ev.input.id == "host":
            self.query_one("#user", Input).focus()
        elif ev.input.id == "user":
            self.query_one("#password", Input).focus()
        else:
            self._connect()

    @on(Button.Pressed, "#connect")
    def _connect(self) -> None:
        if self._busy:
            return
        self.run_worker(self._do_connect(), exclusive=True, group="connect")

    def _error(self, text: str) -> None:
        err = self.query_one("#error", Static)
        err.update(Content(clean(text)))   # literal: never parsed as markup
        err.display = bool(text)

    @staticmethod
    async def _close(conn) -> None:
        try:
            await conn.close()
        except Exception:  # noqa: BLE001
            pass

    async def _do_connect(self) -> None:
        app = self.app
        self._error("")
        btn = self.query_one("#connect", Button)
        if app.demo:
            conn = Conn(local=True)
        else:
            host = self.query_one("#host", Input).value.strip()
            user = self.query_one("#user", Input).value.strip()
            port_s = self.query_one("#port", Input).value.strip() or "22"
            if not host:
                self._error("Enter a host or pick one from the scan.")
                self.query_one("#host", Input).focus()
                return
            if not safe_host(host):
                self._error("Invalid host: use a hostname or IP address (no spaces, and it "
                            "must not start with '-').")
                self.query_one("#host", Input).focus()
                return
            if user and not safe_user(user):
                self._error("Invalid user: letters, digits, _ . - only, and it must "
                            "not start with '-'.")
                self.query_one("#user", Input).focus()
                return
            if not port_s.isdigit() or not 0 < int(port_s) < 65536:
                self._error("Port must be a number between 1 and 65535.")
                self.query_one("#port", Input).focus()
                return
            conn = Conn(host, user, int(port_s), self.query_one("#password", Input).value,
                        local=False)
        for side in ("source", "target"):
            v = self.query_one(f"#{side}-os", Select).value
            setattr(app, f"{side}_os", "auto" if v is Select.BLANK else str(v))
        self._busy = True
        btn.disabled = True
        btn.label = "Connecting…"
        ok = False
        try:
            if not app.demo:
                # Verify the host key BEFORE connect(): the password is never used until it passes.
                fp, known = await conn.hostkey_status()
                if not known:
                    trusted = await app.push_screen_wait(HostKeyModal(host, int(port_s), fp))
                    if not trusted:
                        await self._close(conn)
                        return
                    await conn.trust_hostkey()
            await conn.connect()
            ok = True
        except ConnError as e:
            msg = str(e)
            if "host key" in msg.lower() or "fingerprint" in msg.lower():
                msg = ("WARNING: possible MITM (man-in-the-middle) attack. " + msg
                       + " Do not continue unless you know why the key changed.")
            self._error(f"Could not connect: {msg}")
        except Exception as e:  # noqa: BLE001
            self._error(f"Unexpected error: {type(e).__name__}: {e}")
        finally:
            self._busy = False
            if self.is_attached:
                btn.disabled = False
                btn.label = "Connect"
            if not ok:
                await self._close(conn)
        if ok:
            app.conn = conn
            app.switch_screen(ScanScreen())


STEP_LABELS = {
    "system": "System info",
    "packages": "Installed packages",
    "services": "Services",
    "git": "Git repositories",
    "sizes": "Folder sizes",
}


class ScanScreen(Screen):
    BINDINGS = [
        Binding("escape", "back", "Back"),
        Binding("ctrl+q", "app.quit", "Quit"),
    ]
    DEFAULT_CSS = """
    ScanScreen { align: center top; }
    ScanScreen #body { align: center middle; width: 100%; height: 1fr; }
    ScanScreen #card { width: 76; max-width: 100%; height: auto; padding: 1 3;
                       background: $surface; border: round $primary; }
    ScanScreen #title { text-style: bold; color: $primary; width: 100%; text-align: center; }
    ScanScreen #sub { color: $text-muted; width: 100%; text-align: center; margin-bottom: 1; }
    ScanScreen .step { height: 1; margin-top: 1; }
    ScanScreen #elapsed { color: $text-muted; margin-top: 2; text-align: center; width: 100%; }
    ScanScreen #error { color: $error; border: round $error; padding: 0 1; margin-top: 1;
                        height: auto; display: none; }
    ScanScreen #back { display: none; margin-top: 1; }
    ScanScreen.-failed #back { display: block; }
    """

    def __init__(self) -> None:
        super().__init__()
        self._state = {k: ("pending", "") for k in STEP_LABELS}
        self._t0 = time.monotonic()
        self._frame = 0
        self._done = False

    def compose(self) -> ComposeResult:
        yield StepBar(1)
        with VerticalScroll(id="body"):
            with Vertical(id="card"):
                yield Static("Scanning the old laptop", id="title")
                yield Static("Reading packages, services, repos and sizes (read-only)", id="sub")
                for k in STEP_LABELS:
                    yield Static("", id=f"s-{k}", classes="step")
                yield Static("", id="elapsed")
                yield Static("", id="error")
                yield Button("Back", id="back")
        yield Footer()

    def on_mount(self) -> None:
        self._render_all()
        self._tick = self.set_interval(0.1, self._spin)
        self.run_worker(self._run(), exclusive=True, group="scan")

    def _spin(self) -> None:
        self._frame += 1
        self._render_all()

    def _report(self, step: str, state: str, detail: str) -> None:
        if step in self._state:
            self._state[step] = (state, detail)
            self._render_all()

    def _render_all(self) -> None:
        f = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"[self._frame % 10]
        for k, label in STEP_LABELS.items():
            st, detail = self._state[k]
            mark = {"run": (f, "$primary"), "ok": ("✓", "$success"), "warn": ("!", "$warning"),
                    "fail": ("✗", "$error")}.get(st, ("○", "dim"))
            parts: list = [mark, " ", (label, "dim") if st == "pending" else label]
            if detail:
                parts.append(("  " + clean(detail), "dim"))
            self.query_one(f"#s-{k}", Static).update(Content.assemble(*parts))
        if not self._done:
            self.query_one("#elapsed", Static).update(
                f"Elapsed {time.monotonic() - self._t0:0.1f}s")

    def _scan_kwargs(self) -> dict:
        return {"source_os": self.app.source_os, "target_os": self.app.target_os,
                "config": self.app.config}

    async def _run(self) -> None:
        from ..inventory import scan
        app = self.app
        try:
            inv = await scan(app.conn, self._report, **self._scan_kwargs())
        except Exception as e:  # noqa: BLE001
            self._done = True
            self._tick.stop()
            for k, (st, d) in self._state.items():
                if st == "run":
                    self._state[k] = ("fail", d)
            self._render_all()
            err = self.query_one("#error", Static)
            err.update(Content(clean(f"Scan failed: {type(e).__name__}: {e}")))
            err.display = True
            self.add_class("-failed")
            self.query_one("#back", Button).focus()
            return
        self._done = True
        self._tick.stop()
        app.inv = inv
        app.prepare_selection()
        # Defaults: whatever the inventory pre-selected.
        app.chosen_items = [i for i in inv.items if i.selected]
        app.chosen_pkgs = [p for p in inv.pkgs if p.selected]
        self.query_one("#elapsed", Static).update(
            f"Done in {time.monotonic() - self._t0:0.1f}s")
        from .select import SelectScreen
        app.switch_screen(SelectScreen())

    @on(Button.Pressed, "#back")
    def action_back(self) -> None:
        app = self.app
        if not self._done or self.has_class("-failed"):
            self.workers.cancel_all()
            self._tick.stop()
            self.app.run_worker(app.conn.close(), exclusive=False)
            app.switch_screen(ConnectScreen())

