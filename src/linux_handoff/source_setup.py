"""``linux-handoff prepare-source``: run on the OLD laptop.

All the work is in prepare-source.sh, so people without Python can run that file directly and the
two ways in cannot drift apart.
"""
import argparse
import os
import sys
from pathlib import Path

SCRIPT = Path(__file__).with_name("prepare-source.sh")


def run(argv: list[str]) -> None:
    ap = argparse.ArgumentParser(
        prog="linux-handoff prepare-source",
        description="Run on the OLD laptop: start a temporary SSH server to copy from (Ctrl-C ends it).")
    ap.add_argument("--from", dest="from_", metavar="ADDRESS", help="only accept logins from the new laptop's address")
    ap.add_argument("--port", metavar="N", help="port for the temporary SSH server (default 22)")
    ap.add_argument("--user", metavar="NAME", help="account the new laptop logs in to (default: you)")
    ap.add_argument("--check", action="store_true", help="only report what is there; change nothing")
    ap.add_argument("--write", metavar="PATH",
                    help="save the shell script to PATH, for an old laptop without Python, then exit")
    args = ap.parse_args(argv)
    if args.write:
        try:
            with open(args.write, "xb") as f:
                f.write(SCRIPT.read_bytes())
                os.fchmod(f.fileno(), 0o755)
        except OSError as e:
            sys.exit(f"linux-handoff: cannot write the script: {e.strerror}")
        print(f"Saved. Copy it to the old laptop and run:  sh {os.path.basename(args.write)}")
        return
    cmd = ["sh", str(SCRIPT), "--via-command"]
    for flag, value in (("--port", args.port), ("--from", args.from_), ("--user", args.user)):
        if value is not None:
            cmd += [flag, value]
    if args.check:
        cmd.append("--check")
    os.execv("/bin/sh", cmd)
