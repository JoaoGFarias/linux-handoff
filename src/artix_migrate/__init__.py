import argparse
import os
import signal
import sys


def _staging(v: str) -> str:
    v = os.path.expanduser(v)
    head = v.split("/", 1)[0]
    if ":" in head:
        raise argparse.ArgumentTypeError("must be a local path (a 'host:dir' form would be read by rsync as remote)")
    return os.path.abspath(v)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="artix-migrate", description="Migrate an Artix laptop to this machine over SSH")
    ap.add_argument("--demo", action="store_true", help="treat THIS machine as the old laptop (no SSH), for trying the UI")
    ap.add_argument("--staging", default="~/old-laptop", type=_staging, help="staging directory for copied files")
    ap.add_argument("--dry-run", action="store_true", help="run rsync with -n: show what would be copied, change nothing")
    ap.add_argument("--fresh", action="store_true", help="ignore (do not load) any saved selection; new choices are still saved")
    ap.add_argument("--selection", default=None, metavar="PATH", help="use this selection file instead of ~/.config/artix-migrate/selection.json")
    ap.add_argument("--resume", action="store_true", help="after the scan, skip selecting and go straight to the review with the saved selection")
    ap.add_argument("--forget", action="store_true", help="delete the saved selection and exit")
    return ap


def install_signal_handlers() -> None:
    """SIGTERM/SIGHUP skip atexit: tear down the ControlMaster and temp dir ourselves."""
    def handler(signum, _frame):
        from .conn import _cleanup_all
        try:
            _cleanup_all()
        finally:
            sys.exit(128 + signum)
    for s in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(s, handler)


def main() -> None:
    args = build_parser().parse_args()
    sel_path = os.path.abspath(os.path.expanduser(args.selection)) if args.selection else None
    if args.forget:
        from .selection import clear_selection
        print("Saved selection deleted." if clear_selection(sel_path) else "No saved selection.")
        return
    # Hardening: don't let the environment turn on Textual's dev console / devtools.
    os.environ.pop("TEXTUAL", None)
    os.environ.pop("TEXTUAL_DEVTOOLS_HOST", None)
    install_signal_handlers()
    from .app import MigrateApp
    app = MigrateApp(demo=args.demo, staging=args.staging)
    app.dry_run = args.dry_run
    app.selection_path, app.fresh, app.resume = sel_path, args.fresh, args.resume
    app.run()
