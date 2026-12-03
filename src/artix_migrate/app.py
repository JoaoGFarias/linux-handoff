from __future__ import annotations

import os

from textual.app import App

from . import selection
from .conn import Conn
from .inventory import Inventory, Item, Pkg
from .distros import Config
from .theme import build_theme


class MigrateApp(App):
    """Shared state lives on the app. Flow (each screen replaces the previous with switch_screen):
    ConnectScreen -> ScanScreen -> SelectScreen -> (ReviewModal) -> TransferScreen -> DoneScreen
    """
    TITLE = "artix-migrate"
    CSS = """
    Screen { background: $background; }
    """

    def __init__(self, demo: bool = False, staging: str = "~/old-laptop"):
        super().__init__()
        self.demo = demo
        self.staging = os.path.expanduser(staging)
        self.dest_home = os.path.expanduser("~")   # where "in place" files land (overridable for tests)
        self.conn: Conn = Conn(local=demo)
        self.inv: Inventory = Inventory()
        self.chosen_items: list[Item] = []
        self.chosen_pkgs: list[Pkg] = []
        # OS selection (CLI > config > auto-detect is resolved inside inventory.scan).
        self.source_os: str | None = None   # profile id, "auto", or None = not given
        self.target_os: str | None = None
        self.config: Config = Config()
        self.mode: str = "smart"   # smart | staging | inplace
        self.transferred: list[tuple[Item, str]] = []   # (item, "ok" | "failed" | "skipped")
        # Saved-selection support (set from the CLI in main()).
        self.selection_path: str | None = None   # None = default location
        self.fresh = False                        # ignore (but still overwrite) the saved selection
        self.resume = False                       # skip Select, open Review with the saved selection
        self.default_selection: dict | None = None   # scan defaults, for the `r` reset
        self.restored: selection.Applied | None = None
        self.sel_notice = ""                      # plain text shown in the Select banner

    # ---- saved selection ---------------------------------------------------
    def saved_selection(self) -> selection.Selection | None:
        return None if self.fresh else selection.load_selection(self.selection_path)

    def prepare_selection(self) -> None:
        """After a scan: remember the defaults, then apply the saved selection if it matches."""
        self.default_selection = selection.snapshot_defaults(self.inv)
        self.restored, self.sel_notice = None, ""
        sel = self.saved_selection()
        if sel is not None:
            self.restored = selection.apply_selection(self.inv, sel)
            if self.restored is not None and sel.mode in selection.MODES:
                self.mode = sel.mode
        if self.resume and self.restored is None:
            self.resume = False
            self.sel_notice = ("--resume: no saved selection for this laptop, so choose again "
                               "(it will be saved when you continue).")

    def save_current_selection(self) -> None:
        c = self.conn
        host, user, port = ("", "", 22) if self.demo else (
            getattr(c, "host", ""), getattr(c, "user", ""), getattr(c, "port", 22))
        try:
            src, tgt = getattr(self.inv, "source", None), getattr(self.inv, "target", None)
            selection.save_selection(self.inv, self.mode, host, user, port, self.selection_path,
                                     source_os=getattr(src, "id", ""), target_os=getattr(tgt, "id", ""))
        except OSError:
            pass   # a convenience feature: never block the migration on it

    def on_mount(self) -> None:
        self.register_theme(build_theme())
        self.theme = "omarchy"
        from .screens.connect import ConnectScreen
        self.push_screen(ConnectScreen())

    async def on_unmount(self) -> None:
        await self.conn.close()
