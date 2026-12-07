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
    ap = argparse.ArgumentParser(
        prog="linux-handoff",
        description="Migrate an old Linux laptop (home dir + package list) to this machine over SSH",
        epilog="On the OLD laptop, 'linux-handoff prepare-source' sets up the SSH server to copy from "
               "(see 'linux-handoff prepare-source --help').")
    ap.add_argument("--demo", action="store_true", help="treat THIS machine as the old laptop (no SSH), for trying the UI")
    ap.add_argument("--staging", default="~/old-laptop", type=_staging, help="staging directory for copied files")
    ap.add_argument("--dry-run", action="store_true", help="run rsync with -n: show what would be copied, change nothing")
    ap.add_argument("--fresh", action="store_true", help="ignore (do not load) any saved selection; new choices are still saved")
    ap.add_argument("--selection", default=None, metavar="PATH", help="use this selection file instead of ~/.config/linux-handoff/selection.json")
    ap.add_argument("--resume", action="store_true", help="after the scan, skip selecting and go straight to the review with the saved selection")
    ap.add_argument("--forget", action="store_true", help="delete the saved selection and exit")
    ap.add_argument("--source-os", default=None, metavar="ID",
                    help="OS of the OLD laptop: a profile id (see --list-os) or 'auto' to detect (default: config file, else auto)")
    ap.add_argument("--target-os", default=None, metavar="ID",
                    help="OS of THIS machine: a profile id (see --list-os) or 'auto' to detect (default: config file, else auto)")
    ap.add_argument("--config", default=None, metavar="PATH",
                    help="config file with OS defaults and custom profiles (default: ~/.config/linux-handoff/config.toml)")
    ap.add_argument("--list-os", action="store_true", help="list the supported OS profile ids and exit")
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


def _list_os(profiles) -> None:
    w = max(len(p.id) for p in profiles)
    for p in profiles:
        pm = p.backend.label if p.backend else "none (files only)"
        print(f"{p.id:<{w}}  {p.name}  [{pm}]")


def main() -> None:
    if sys.argv[1:2] == ["prepare-source"]:
        from .source_setup import run
        run(sys.argv[2:])
        return
    parser = build_parser()
    args = parser.parse_args()
    sel_path = os.path.abspath(os.path.expanduser(args.selection)) if args.selection else None
    if args.forget:
        from .selection import clear_selection
        print("Saved selection deleted." if clear_selection(sel_path) else "No saved selection.")
        return
    from . import distros
    try:
        config = distros.load_config(args.config)
    except distros.ConfigError as e:
        from .sanitize import clean
        print(f"linux-handoff: error: {clean(' '.join(str(e).split()))}", file=sys.stderr)
        sys.exit(2)
    profiles = distros.list_profiles(config.profiles)
    if args.list_os:
        _list_os(profiles)
        return
    valid = ["auto", *(p.id for p in profiles)]
    for flag, val in (("--source-os", args.source_os), ("--target-os", args.target_os)):
        if val is not None and val not in valid:
            from .sanitize import clean
            parser.error(f"argument {flag}: invalid OS id {clean(val)[:40]!r} (valid: {', '.join(valid)})")
    # Hardening: don't let the environment turn on Textual's dev console / devtools.
    os.environ.pop("TEXTUAL", None)
    os.environ.pop("TEXTUAL_DEVTOOLS_HOST", None)
    install_signal_handlers()
    from .app import MigrateApp
    app = MigrateApp(demo=args.demo, staging=args.staging)
    app.dry_run = args.dry_run
    app.source_os, app.target_os, app.config = args.source_os, args.target_os, config
    app.selection_path, app.fresh, app.resume = sel_path, args.fresh, args.resume
    app.run()
