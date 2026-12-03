"""Transfer + Done screens."""
from __future__ import annotations

import asyncio
import os
import pty
import re
import shutil
import stat
import sys
import subprocess
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone

from rich.text import Text
from textual import work
from textual.app import ComposeResult, ScreenStackError
from textual.binding import Binding
from textual.content import Content
from textual.markup import escape as markup_escape
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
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


def harden_argv(argv, be) -> list[str]:
    """Never remove installed packages on the user's behalf.

    pacman: ``--noconfirm`` answers every prompt with its default; the conflict-removal prompt
    ("Remove X? [y/N]") defaults to N, so a conflict makes the command fail instead of removing
    something. yay: never ``--noconfirm`` (it would skip PKGBUILD review), but build-file prompts
    are pre-answered so they do not block; its conflict-removal prompts also default to N, and
    paru is left fully interactive (same N default). Other backends keep what the backend defines."""
    a = list(argv)
    if "--" not in a:
        return a
    i = a.index("--")
    if be.id == "pacman" and a[0] != "yay" and a[0] != "paru" and "--noconfirm" not in a:
        a[i:i] = ["--noconfirm"]
    elif a[0] == "yay" and "--answerclean" not in a:
        a[i:i] = ["--answerclean", "None", "--answerdiff", "None", "--answeredit", "None"]
    return a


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
    cmds = [harden_argv(c, be) for c in be.install_argv(repo)] if repo else []
    skipped: list[str] = []
    if foreign:
        if helper:
            cmds.append(harden_argv([helper, "-S", "--needed", "--", *foreign], be))
        else:
            skipped = foreign
    return cmds, repo, foreign, skipped, dropped


def build_install_cmds(pkgs, have_helper=False, target: OSProfile | None = None) -> list[list[str]]:
    """argv lists (no shell). ``have_helper``: False, True (first foreign helper of the backend)
    or the helper's name. Foreign packages need a helper, else they are skipped."""
    return plan_install(pkgs, have_helper, target)[0]


# ---------------------------------------------------------------- install run + report
LOG_CAP = 8 * 1024 * 1024          # bytes written to the per-run log
PARSE_TAIL = 256 * 1024            # bytes of output (the tail) we parse for failures
_ANSI_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]|\x1b[@-Z\\-_]|\x1b.")
_CTL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_N = r"['\"`]?([^\s'\"`:,()\[\]]+)"
# (regex, group) lines naming a package that could not be found/built/installed
_NAMED_RES = [re.compile(x, re.I) for x in (
    r"target not found:\s*" + _N,                    # pacman, yay, paru
    r"unable to locate package\s+" + _N,             # apt
    r"no match for argument:\s*" + _N,               # dnf
    r"package\s+'([^']+)'\s+not found",              # zypper, xbps
    r"failed to build\s+" + _N,                      # yay / paru
    r"error making:\s*['\"`]?([^\s'\"`:,()\[\]]+?)(?:-exit\b|\s|$)",   # yay: "error making: NAME-exit status 4"
    r"packages? failed to build:\s*" + _N,           # paru
    r"unable to select packages:\s+" + _N,           # apk (same line)
    r"^\s+" + _N + r"\s+\(no such package\)",        # apk (following lines)
)]
_NOT_FOUND_RE = re.compile(r"target not found:\s*" + _N, re.I)
_PROBLEM_LINE_RE = re.compile(
    r"are in conflict|breaks dependency|could not resolve|unable to satisfy|nothing provides|"
    r"conflicts with|failed to commit transaction|unresolvable", re.I)
_WORD_RE = re.compile(r"[A-Za-z0-9@._+-]+")
_CONFLICT_RE = re.compile(r"^\W*(\S+) and (\S+) are in conflict", re.I)
_BREAKS_RE = re.compile(r"removing (\S+) breaks dependency\s+'?([^'\s]+)'?\s+required by\s+(\S+)", re.I)
_YAY_HDR_RE = re.compile(r"failed to install the following packages", re.I)
_YAY_ITEM_RE = re.compile(r"^\s*(\S+)\s+-\s+exit status\s+\d+", re.I)
_VER_RE = re.compile(r"-(?:\d+:)?\d[^\s]*$")
REASON_CAP = 80
MAX_EXTRA_RUNS = 40


def _base_name(tok: str) -> str:
    """'pipewire-pulse-1:1.6.12-1' -> 'pipewire-pulse' (display text only)."""
    return _VER_RE.sub("", tok.strip(".,;:?'\"`()")).strip(".,;:?'\"`()")


def _matches_req(tok: str, name: str) -> bool:
    t = tok.strip(".,;:?'\"`()")
    return t == name or re.match(re.escape(name) + r"-(?:\d+:)?\d", t) is not None


def clean_output(raw: bytes | str) -> str:
    """Installer output made safe to parse: ANSI/OSC stripped, CR progress redraws become newlines,
    NUL and other control bytes dropped."""
    s = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
    s = _ANSI_RE.sub("", s).replace("\r\n", "\n").replace("\r", "\n")
    return _CTL_RE.sub("", s)


def argv_names(argv) -> list[str]:
    a = list(argv)
    return a[a.index("--") + 1:] if "--" in a else []


def parse_failed_names(output: str, requested) -> tuple[list[str], list[str]]:
    """-> (failed, not_found), both only names we asked for (parsed text is never trusted beyond
    that intersection), in request order."""
    req = list(dict.fromkeys(requested))
    rs = set(req)
    text = clean_output(output)
    hit: set[str] = set()
    nf: set[str] = set()
    in_yay = False
    for line in text.split("\n"):
        for rx in _NAMED_RES:
            for m in rx.finditer(line):
                if m.group(1) in rs:
                    hit.add(m.group(1))
        for m in _NOT_FOUND_RE.finditer(line):
            if m.group(1) in rs:
                nf.add(m.group(1))
        if in_yay:
            m = _YAY_ITEM_RE.match(line)
            if m and m.group(1) in rs:
                hit.add(m.group(1))
            elif line.strip() and not m:
                in_yay = False
        if _YAY_HDR_RE.search(line):
            in_yay = True
        m = _CONFLICT_RE.match(line)
        if m:
            for n in req:
                if _matches_req(m.group(1), n) or _matches_req(m.group(2), n):
                    hit.add(n)
        if "unable to select packages" in line.lower():
            hit.update(w for w in _WORD_RE.findall(line) if w in rs)
        if _PROBLEM_LINE_RE.search(line):
            hit.update(w for w in _WORD_RE.findall(line) if w in rs)
    hit |= nf
    return [n for n in req if n in hit], [n for n in req if n in nf]


def failure_reasons(output: str, names) -> dict[str, str]:
    """Short, cleaned, length-capped reason per requested name, from the log text near that name."""
    text = clean_output(output)
    lines = text.split("\n")
    out: dict[str, str] = {}
    names = list(dict.fromkeys(names))
    for line in lines:
        m = _CONFLICT_RE.match(line)
        if m:
            a, b = m.group(1), m.group(2)
            for n in names:
                if _matches_req(a, n):
                    out.setdefault(n, "conflicts with " + _base_name(b))
                elif _matches_req(b, n):
                    out.setdefault(n, "conflicts with " + _base_name(a))
        m = _BREAKS_RE.search(line)
        if m:
            x, y = _base_name(m.group(1)), _base_name(m.group(3))
            for n in names:
                if n == y:
                    out.setdefault(n, "conflicts with " + x)
                elif n == x:
                    out.setdefault(n, "conflicts with " + y)
    for n in names:
        if n in out:
            continue
        pat = re.compile(r"(?<![A-Za-z0-9@._+-])" + re.escape(n) + r"(?![A-Za-z0-9@._+-])")
        found = ""
        for line in lines:
            if not pat.search(line):
                continue
            low = line.lower()
            if "target not found" in low or "unable to locate" in low or "no match for" in low \
                    or "not found" in low or "no such package" in low:
                found = "target not found"
            elif "error making" in low or "failed to build" in low or "exit status" in low:
                found = "failed to build"
            elif _PROBLEM_LINE_RE.search(line):
                found = clean(line.strip())[:REASON_CAP]
            if found:
                break
        out[n] = found or "see log"
    return {k: clean(v)[:REASON_CAP] for k, v in out.items()}


def state_dir() -> str:
    base = os.environ.get("XDG_STATE_HOME", "")
    if not base or not os.path.isabs(base):
        base = os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, "artix-migrate")


def open_log() -> tuple[int, str]:
    """New 0600 log file in a 0700 state dir; never follows symlinks, never reuses a file."""
    d = state_dir()
    parent = os.path.dirname(d)
    os.makedirs(parent, mode=0o700, exist_ok=True)
    try:
        os.mkdir(d, 0o700)
    except FileExistsError:
        pass
    st = os.lstat(d)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise OSError(f"unsafe log directory: {clean(d)}")
    os.chmod(d, 0o700)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    for i in range(100):
        path = os.path.join(d, f"install-{stamp}" + (f"-{i}" if i else "") + ".log")
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            continue
        os.fchmod(fd, 0o600)
        return fd, path
    raise OSError("cannot create a unique log file")


_ENV_DROP = frozenset({"VIRTUAL_ENV", "VIRTUAL_ENV_PROMPT", "PYTHONHOME", "PYTHONPATH", "PYTHONSAFEPATH",
                       "PYTHONEXECUTABLE", "__PYVENV_LAUNCHER__", "PYTHONPLATLIBDIR"})


def _norm(p: str) -> str:
    return os.path.normpath(p)


def installer_env(environ=None, prefix: str | None = None, base_prefix: str | None = None,
                  executable: str | None = None) -> dict[str, str]:
    """Environment for installer subprocesses: our own virtualenv must not leak into makepkg/pip/
    python builds. Drops VIRTUAL_ENV*, UV_*, PYTHON{HOME,PATH,SAFEPATH,...} and conda vars that
    point at our interpreter, and removes our venv's bin dir (and any ``.venv/bin``) from PATH,
    keeping the other entries in order. Everything else (TERM, LANG, HOME, DISPLAY, WAYLAND_*,
    SUDO_*, XDG_* ...) is kept."""
    env = dict(os.environ if environ is None else environ)
    prefix = sys.prefix if prefix is None else prefix
    base_prefix = sys.base_prefix if base_prefix is None else base_prefix
    executable = sys.executable if executable is None else executable
    in_venv = _norm(prefix) != _norm(base_prefix)
    bad: set[str] = set()
    if in_venv:
        bad.add(_norm(os.path.join(prefix, "bin")))
    if env.get("VIRTUAL_ENV"):
        bad.add(_norm(os.path.join(env["VIRTUAL_ENV"], "bin")))
    exe_dir = _norm(os.path.dirname(executable)) if executable else ""
    if exe_dir and (os.path.exists(os.path.join(os.path.dirname(exe_dir), "pyvenv.cfg"))
                    or (in_venv and exe_dir.startswith(_norm(prefix) + os.sep))):
        bad.add(exe_dir)
    conda_ours = bool(env.get("CONDA_PREFIX")) and _norm(env["CONDA_PREFIX"]) in (_norm(prefix), _norm(base_prefix))
    if conda_ours:
        bad.add(_norm(os.path.join(env["CONDA_PREFIX"], "bin")))
    for k in list(env):
        if k in _ENV_DROP or k.startswith("UV_") or (conda_ours and k.startswith("CONDA_")):
            del env[k]
    if "PATH" in env:
        keep = []
        for d in env["PATH"].split(os.pathsep):
            n = _norm(d) if d else ""
            if d and (n in bad or os.path.basename(os.path.dirname(n)) == ".venv" and os.path.basename(n) == "bin"):
                continue
            keep.append(d)
        env["PATH"] = os.pathsep.join(keep)
    return env


def _run_tee(argv, log_fd: int | None) -> tuple[int, bytes]:
    """Run argv on a real pty (live output, sudo/helper prompts keep working) and tee the combined
    output to log_fd (capped). -> (exit code, tail of output)."""
    tail: deque[bytes] = deque()
    tail_len = 0
    written = 0

    def master_read(fd: int) -> bytes:
        nonlocal tail_len, written
        data = os.read(fd, 4096)
        if data:
            if log_fd is not None and written < LOG_CAP:
                chunk = data[:LOG_CAP - written]
                try:
                    os.write(log_fd, chunk)
                except OSError:
                    pass
                written += len(chunk)
                if written >= LOG_CAP:
                    try:
                        os.write(log_fd, b"\n[log truncated at 8 MB]\n")
                    except OSError:
                        pass
            tail.append(data)
            tail_len += len(data)
            while tail_len - len(tail[0]) >= PARSE_TAIL:
                tail_len -= len(tail.popleft())
        return data

    child_env = installer_env()
    exe = shutil.which(argv[0], path=child_env.get("PATH")) if argv else None
    if exe is None:   # never fork for a missing binary: a failed exec must not leave a Python copy
        return 127, b""
    # exec through sh so an exec failure (not executable, bad interpreter) exits 127 in the child
    # instead of raising inside the forked copy of this process, which pty.spawn would let run on
    argv = ["/bin/sh", "-c", 'exec "$0" "$@"', exe, *argv[1:]]
    saved = dict(os.environ)
    try:
        # pty.spawn() execs with the process environment: swap in the sanitized one for the fork
        os.environ.clear()
        os.environ.update(child_env)
        try:
            status = pty.spawn(list(argv), master_read)
        finally:
            os.environ.clear()
            os.environ.update(saved)
        rc = os.waitstatus_to_exitcode(status)
    except OSError:
        rc = 127
    return (rc if rc >= 0 else 128 - rc), b"".join(tail)[-PARSE_TAIL:]


def installed_names(be) -> set[str] | None:
    """Names the target package manager reports installed (backend.installed_cmd, run locally and
    filtered through the backend name rule); None if it cannot be queried."""
    try:
        r = subprocess.run(["sh", "-c", be.installed_cmd], capture_output=True, text=True,
                           timeout=120, stdin=subprocess.DEVNULL, env=installer_env())
    except (OSError, subprocess.SubprocessError):
        return None
    out = getattr(r, "stdout", None)
    if getattr(r, "returncode", 1) != 0 or not isinstance(out, str) or not out.strip():
        return None
    return {n for n in out.split("\n") if be.valid_name(n)}


@dataclass
class InstallReport:
    requested: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    unknown_cmds: list[str] = field(default_factory=list)   # failed commands with no attributable names
    retried: list[str] = field(default_factory=list)        # names pacman could not find (left out of the retry)
    reasons: dict[str, str] = field(default_factory=dict)   # failed name -> short reason
    foreign_failed: list[str] = field(default_factory=list)  # failed names that came from an AUR-style helper
    log_path: str = ""

    @property
    def installed(self) -> int:
        return len(self.requested) - len(self.failed)

    @property
    def repo_failed(self) -> list[str]:
        return [n for n in self.failed if n not in self.foreign_failed]


def run_install(cmds, be, log_fd: int | None, log_path: str = "", out=print) -> InstallReport:
    """Run each argv. When one fails, names attributable from its output are set aside, and the
    rest is bisected (at most MAX_EXTRA_RUNS extra invocations in total, single names are terminal)
    so every installable package gets installed and only the truly failing ones are reported."""
    rep = InstallReport(log_path=log_path)
    extra = 0

    def go(c) -> tuple[int, str]:
        line = "$ " + " ".join(c)
        out("\n" + line)
        if log_fd is not None:
            try:
                os.write(log_fd, ("\n" + line + "\n").encode())
            except OSError:
                pass
        rc, tail = _run_tee(c, log_fd)
        return rc, clean_output(tail)

    def fail(names, text: str, foreign: bool) -> None:
        r = failure_reasons(text, names)
        for n in names:
            if n not in rep.failed:
                rep.failed.append(n)
            if rep.reasons.get(n, "see log") == "see log":
                rep.reasons[n] = r.get(n, "see log")
            if foreign and n not in rep.foreign_failed:
                rep.foreign_failed.append(n)

    for c in cmds:
        names = argv_names(c)
        if "--" not in c:
            continue
        pre = c[:c.index("--") + 1]
        foreign = c[0] in be.foreign_helpers
        rep.requested += [n for n in names if n not in rep.requested]

        def solve(chunk: list[str], text: str) -> None:
            """chunk just failed with output text; resolve every name in it."""
            nonlocal extra
            bad, nf = parse_failed_names(text, chunk)
            if bad:
                fail(bad, text, foreign)
                rep.retried += [n for n in nf if n not in rep.retried and be.id == "pacman"]
            have = installed_names(be)
            rest = [n for n in chunk if n not in bad and (have is None or n not in have)]
            if not rest:
                return
            if len(rest) == 1 and not bad:
                fail(rest, text, foreign)
                return
            if bad:
                groups = [rest]
                out(f"\nRetrying {len(rest)} package(s) without those that failed: {' '.join(bad)}")
            else:
                h = len(rest) // 2
                groups = [rest[:h], rest[h:]]
                out(f"\nRetrying {len(rest)} packages in 2 groups\u2026")
            for g in groups:
                if extra >= MAX_EXTRA_RUNS:
                    out("\nRetry limit reached; remaining packages are reported as failed.")
                    have2 = installed_names(be)
                    fail([n for n in g if have2 is None or n not in have2], "", foreign)
                    continue
                extra += 1
                rc, t = go(pre + g)
                if rc != 0:
                    solve(g, t)

        rc, text = go(c)
        if rc == 0:
            continue
        solve(list(names), text)
    return rep


def _failed_with_reasons(rep: InstallReport, names) -> str:
    return ", ".join(f"{n} ({rep.reasons.get(n, 'see log')})" for n in names)


def describe_report(rep: InstallReport) -> str:
    n = len(rep.requested)
    parts = [f"Installed {rep.installed} of {n} packages."]
    rf = rep.repo_failed
    if rf:
        parts.append(f"Failed ({len(rf)}): " + _failed_with_reasons(rep, rf) + ".")
    if rep.foreign_failed:
        parts.append("AUR build failed: " + ", ".join(rep.foreign_failed) + " - see log.")
    if rep.unknown_cmds:
        parts.append("Failed, unknown which: " + ", ".join(rep.unknown_cmds))
    if rep.log_path and (rep.failed or rep.unknown_cmds):
        parts.append("\u2014 details in " + rep.log_path)
    return clean(" ".join(parts))


def append_install_notes(app, rep: InstallReport, extra=()) -> None:
    path = os.path.join(app.staging, "MIGRATION_NOTES.md")
    L = ["", "## Package install result", "",
         f"Installed {rep.installed} of {len(rep.requested)} packages."]
    rf = rep.repo_failed
    if rf:
        L += ["", f"Failed ({len(rf)}):", "", *fenced(clean(f"{n}  ({rep.reasons.get(n, 'see log')})") for n in rf)]
    if rep.foreign_failed:
        L += ["", "AUR build failed (see the log for the build output):", "",
              *fenced(clean(f"{n}  ({rep.reasons.get(n, 'see log')})") for n in rep.foreign_failed)]
    if rep.unknown_cmds:
        L += ["", "Failed, unknown which packages: " + ", ".join(clean(c) for c in rep.unknown_cmds)]
    if rep.retried:
        L += ["", "Not found, left out of an automatic retry:", "", *fenced(map(clean, rep.retried))]
    L += [f"- {clean(e)}" for e in extra]
    if rep.log_path:
        L += ["", f"Log: `{clean(rep.log_path)}`"]
    os.makedirs(app.staging, mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "a") as f:
        f.write("\n".join(L) + "\n")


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
        try:
            inp = self.query_one("#pw", Input)
            pw, inp.value = inp.value, ""
            err = self.query_one("#err", Static)
            err.update(Content("Reconnecting…"))
        except NoMatches:   # torn down (app quit) before we started
            self._busy = False
            return
        try:
            await self._conn.reconnect(pw)
        except Exception as e:
            self._busy = False
            if self.is_attached:
                err.update(Content("Failed: " + clean(str(e) or type(e).__name__)))
                inp.focus()
            return
        finally:
            pw = ""
        if self.is_attached:
            try:
                self.dismiss(True)
            except (NoMatches, ScreenStackError):
                pass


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

    def _ui(self, fn, *a, **k):
        """Run a UI update; if the screen/app is being torn down (user quit mid-transfer) stop the transfer
        cooperatively instead of letting NoMatches/ScreenStackError kill the worker with a traceback."""
        if not self.is_attached:
            self._abort()
            return None
        try:
            return fn(*a, **k)
        except (NoMatches, ScreenStackError):
            self._abort()
            return None

    def _w(self, selector, kind=Static):
        """Widget lookup that returns None (and stops the transfer) when it is gone."""
        return self._ui(self.query_one, selector, kind)

    def _abort(self) -> None:
        """Stop starting new items and terminate the running rsync/ssh child."""
        self._cancel = True
        proc = self._proc
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass

    def _set_status(self, idx: int, glyph: str, color: str = "") -> None:
        def go():
            th = self.app.current_theme
            col = getattr(th, color, None) if color else None
            self.query_one(DataTable).update_cell(self.items[idx].key, "st", Text(glyph, style=col or "dim"))
        self._ui(go)

    def _log(self, msg: str, color: str = "") -> None:
        def go():
            col = getattr(self.app.current_theme, color, None) if color else None
            self.query_one(RichLog).write(Text(clean(msg), style=col or ""))
        self._ui(go)

    def action_cancel(self) -> None:
        self._abort()

    def on_unmount(self) -> None:
        self._abort()

    def _write_notes_quietly(self) -> None:
        try:
            self.write_notes()
        except OSError as e:
            self._log(f"Could not write notes: {e}", "error")

    # ---- core ----
    @work(exclusive=True)
    async def run_transfer(self) -> None:
        app = self.app
        app.transferred = []
        try:
            await self._run_items()
        except asyncio.CancelledError:
            # screen removed / app exiting mid-transfer: record what is left so --resume and the notes stay valid
            self._cancel = True
            seen = {id(i) for i, _ in app.transferred}
            app.transferred.extend((i, "skipped") for i in self.items if id(i) not in seen)
            if not self._dry:
                self._write_notes_quietly()
            raise

    async def _run_items(self) -> None:
        app = self.app
        done_bytes = 0
        bar = self._w(ProgressBar.__name__, ProgressBar)
        if bar is None:
            return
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
            self._ui(lambda: self.query_one("#now", Static).update(mk("Now: [b]$n[/]", n=item.name)))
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
            except asyncio.CancelledError:
                if not self._dry:   # leave the half-copied tree with safe modes before unwinding
                    try:
                        lock_down(dest) if staged else tighten_secret_dir(app, item, dest)
                    except OSError:
                        pass
                raise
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
                self._ui(bar.update, progress=min(done_bytes, self.total))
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
                self._ui(bar.update, progress=min(done_bytes, self.total))
        self._running_row = None
        self._ui(lambda: self.query_one("#now", Static).update(
            Content("Now: finished" if not self._cancel else "Now: cancelled")))
        if not self._dry:
            self._write_notes_quietly()
        if not self.is_attached:
            return
        await asyncio.sleep(0.8)
        if not self.is_attached:
            return
        try:
            app.switch_screen(DoneScreen())
        except (NoMatches, ScreenStackError):
            pass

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
        if not self.is_attached:
            return False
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
        speed, eta, now = self._w("#speed"), self._w("#eta"), self._w("#now")
        if self._cancel or None in (speed, eta, now):
            return 125, "cancelled"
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
        try:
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
                            self._ui(bar.update, progress=min(done_bytes + min(cur, size), self.total))
                            self._ui(speed.update, mk("Speed: [b]$s[/]  [dim]$p%[/]", s=m.group(3), p=m.group(2)))
                            self._ui(eta.update, mk("ETA: [b]$e[/]", e=m.group(4)))
                    else:
                        self._ui(now.update, mk("Now: [b]$n[/]", n=ln.strip()[-90:]))
            await proc.wait()
            await err_task
        finally:
            # also runs on worker cancellation: never leave rsync/ssh behind
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await asyncio.shield(proc.wait())
            if not err_task.done():
                err_task.cancel()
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
        final = os.path.join(app.staging, "MIGRATION_NOTES.md")
        tmp = final + ".tmp"   # written whole, then renamed: a kill mid-write never leaves truncated notes
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write("\n".join(L) + "\n")
            os.replace(tmp, final)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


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
        rep = InstallReport()
        log_fd, log_path = None, ""
        try:
            log_fd, log_path = open_log()
        except OSError:
            pass
        try:
            with self.app.suspend():
                rep = run_install(cmds, be, log_fd, log_path)
                if skipped:
                    names = "/".join(be.foreign_helpers) or "helper"
                    print(f"\n{names} not found; skipping packages not in the {be.label} repositories: "
                          + " ".join(skipped))
                    failed.append(f"{be.foreign_helpers[0] if be.foreign_helpers else 'helper'} (missing)")
                    rep.requested += [n for n in skipped if n not in rep.requested]
                    rep.failed += [n for n in skipped if n not in rep.failed]
                    for n in skipped:
                        rep.reasons.setdefault(n, "no AUR helper found" if be.foreign_helpers
                                               else f"not in the {be.label} repositories")
                if rep.failed or rep.unknown_cmds:
                    print("\n" + describe_report(rep))
                try:
                    input("\nPress Enter to return… ")
                except EOFError:
                    pass
        finally:
            if log_fd is not None:
                os.close(log_fd)
        try:
            append_install_notes(self.app, rep, [f"{f}: skipped packages not in the {be.label} repositories"
                                                 for f in failed])
        except OSError:
            pass
        if rep.failed or rep.unknown_cmds or failed:
            msg = describe_report(rep) + ("" if not failed else " " + ", ".join(failed))
            r.update(mk("[$error]$m[/]", m=msg))
        elif be.foreign_helpers:
            r.update(mk(f"[$success]✓ Installed {len(repo)} repo and {len(foreign)} foreign package(s)[/]"))
        else:
            r.update(mk(f"[$success]✓ Installed {len(repo)} package(s) with {be.label}[/]"))
