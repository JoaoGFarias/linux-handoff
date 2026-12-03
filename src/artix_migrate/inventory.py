"""Scan the old laptop and classify what's worth moving."""
from __future__ import annotations

import asyncio
import os
import re
import shutil
from dataclasses import dataclass, field
from typing import Callable, Optional

from . import distros
from .conn import Conn, _reap
from .distros import BACKENDS, Config, OSProfile, detect_profile, resolve_profiles
from .sanitize import clean, safe_name

MAX_LIST = 20000
MAX_ITEMS = 50000
MAX_SERVICES_CHARS = 64 * 1024
MAX_NAME = 255

GROUPS = ("folders", "dotfiles", "config", "appdata", "secrets")

# Backwards-compatible aliases: the real data lives in distros.py (per OS profile).
REINSTALL = distros.DEFAULT_REINSTALL
SECRETS = {".ssh", ".gnupg", ".password-store"}
SKIP_TOP = {".cache", ".local", ".config", ".Trash", ".xsession-errors", ".ICEauthority",
            ".Xauthority", ".xinitrc", ".xprofile", ".bash_history", ".zsh_history"}
OMARCHY_CONFIG = distros.OMARCHY_CONFIG  # alias, see above
# Browser / app caches that bloat but aren't worth the transfer.
EXCLUDES = ["node_modules", ".venv", "venv", "__pycache__", "*.pyc", "target/debug",
            "target/release", ".next", ".cache", "*.tmp", ".Trash*"]

ARTIX_RE = distros.BACKENDS["pacman"].system_re  # alias; per-profile rules via OSProfile.is_system


@dataclass
class Item:
    group: str
    name: str
    path: str            # absolute path on the old laptop
    is_dir: bool
    size_kb: int = 0
    selected: bool = True
    note: str = ""

    @property
    def key(self) -> str:
        return f"{self.group}:{self.name}"


@dataclass
class Pkg:
    name: str
    kind: str            # repo | aur
    selected: bool = True
    note: str = ""       # why it is not selected by default (e.g. "conflicts with installed vi")


@dataclass
class Repo:
    path: str
    dirty: int
    unpushed: int
    remotes: int
    stashes: int

    @property
    def risky(self) -> bool:
        return self.dirty > 0 or self.unpushed > 0 or self.remotes == 0 or self.stashes > 0


@dataclass
class Inventory:
    home: str = ""
    hostname: str = ""
    distro: str = ""
    kernel: str = ""
    init: str = ""
    source: OSProfile = field(default_factory=lambda: distros.get_profile("generic"))
    target: OSProfile = field(default_factory=lambda: distros.get_profile("generic"))
    pkg_note: str = ""       # why packages are not (fully) migrated / cross-distro warning
    items: list[Item] = field(default_factory=list)
    pkgs: list[Pkg] = field(default_factory=list)
    pkgs_installed: int = 0
    pkgs_skipped: list[str] = field(default_factory=list)
    explicit_raw: list[str] = field(default_factory=list)
    foreign_raw: list[str] = field(default_factory=list)
    services: str = ""
    repos: list[Repo] = field(default_factory=list)

    def by_group(self, g: str) -> list[Item]:
        return sorted((i for i in self.items if i.group == g), key=lambda i: -i.size_kb)


Report = Callable[[str, str, str], None]  # step, state(run|ok|warn), detail


def human(kb: int) -> str:
    n = float(kb) * 1024
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return "?"


async def _local(cmd: str) -> str:
    p = await asyncio.create_subprocess_exec("bash", "-c", cmd, stdout=asyncio.subprocess.PIPE,
                                             stderr=asyncio.subprocess.DEVNULL)
    out, _ = await p.communicate()
    return out.decode(errors="replace")


# ---------------------------------------------------------------- conflict detection (pacman)
CONFLICT_CHUNK = 200            # names per `pacman -Si`
CONFLICT_MAX_CHUNKS = 100       # hard cap on pacman -Si calls
CONFLICT_TIMEOUT = 30.0         # seconds per call
CONFLICT_MAX_BYTES = 8 * 1024 * 1024   # per call output cap
CONFLICT_TOTAL_BYTES = 32 * 1024 * 1024
CONFLICT_NOTE_MAX = 80
CONFLICT_UNAVAILABLE = "conflict check unavailable"


async def _local_argv(argv: list[str], timeout: float = CONFLICT_TIMEOUT,
                      max_bytes: int = CONFLICT_MAX_BYTES) -> Optional[tuple[int, str]]:
    """Run ``argv`` locally (no shell, LC_ALL=C). -> None when the binary is missing,
    ``(rc, stdout)`` otherwise; rc 124 on timeout. Output is truncated to ``max_bytes``."""
    if not argv or shutil.which(argv[0]) is None:
        return None
    env = dict(os.environ, LC_ALL="C", LANG="C")
    try:
        p = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            stdin=asyncio.subprocess.DEVNULL, env=env, start_new_session=True)
    except OSError:
        return None
    buf = bytearray()

    async def pump() -> None:
        assert p.stdout is not None
        while True:
            chunk = await p.stdout.read(65536)
            if not chunk:
                return
            if len(buf) < max_bytes:
                buf.extend(chunk[:max_bytes - len(buf)])

    try:
        await asyncio.wait_for(pump(), timeout)
        rc = await asyncio.wait_for(p.wait(), 5)
    except (asyncio.TimeoutError, Exception):  # noqa: BLE001 - best effort, never fatal
        try:
            await _reap(p)   # kill group, drain the paused pipe, then wait (a flooding child hangs p.wait())
        except Exception:  # noqa: BLE001
            pass
        return 124, bytes(buf).decode(errors="replace")
    return rc, bytes(buf).decode(errors="replace")


def _dep_name(entry: str) -> str:
    """'foo>=1.2' / 'libx.so=1-64' -> 'foo' / 'libx.so'."""
    return re.split(r"[<>=:]", entry, maxsplit=1)[0]


def parse_pacman_info(out: str, valid: Callable[[str], bool],
                      limit: int = MAX_LIST) -> dict[str, tuple[set[str], set[str]]]:
    """Parse ``pacman -Si/-Qi`` text -> {name: (provides, conflicts)}. Only blocks whose ``Name`` is
    a valid package name are kept; all values are version-stripped and validated (hostile output
    can only produce bogus *entries*, which the caller intersects with trusted sets)."""
    res: dict[str, tuple[set[str], set[str]]] = {}
    for block in re.split(r"\n\s*\n", out.replace("\r", "")):
        name, prov, conf, cur = "", set(), set(), ""
        for ln in block.split("\n"):
            if ln[:1] in (" ", "\t") and cur:
                val = ln
            elif " : " in ln:
                key, val = ln.split(" : ", 1)
                cur = key.strip()
            elif ln.rstrip().endswith(" :") and not ln[:1].isspace():
                cur, val = ln.rstrip()[:-2].strip(), ""
            else:
                continue
            if cur == "Name":
                name = val.strip()
            elif cur in ("Provides", "Conflicts With"):
                tgt = prov if cur == "Provides" else conf
                for e in val.split():
                    d = _dep_name(e)
                    if d and d != "None" and valid(d) and len(tgt) < 4096:
                        tgt.add(d)
        if name and valid(name) and name not in res and len(res) < limit:
            res[name] = (prov, conf)
    return res


def find_conflicts(requested: dict[str, tuple[set[str], set[str]]],
                   installed: dict[str, tuple[set[str], set[str]]]) -> dict[str, str]:
    """-> {requested name: installed package it conflicts with}. Pure; only keys of ``requested``
    are ever returned; installed packages that are themselves requested are exempt."""
    provided: dict[str, str] = {}
    for iname, (iprov, _) in installed.items():
        provided.setdefault(iname, iname)
        for v in iprov:
            provided.setdefault(v, iname)
    out: dict[str, str] = {}
    for name, (prov, conf) in requested.items():
        hit = ""
        for c in sorted(conf):
            owner = provided.get(c, "")
            if owner and owner != name and owner not in requested:
                hit = owner
                break
        if not hit:
            mine = {name} | prov
            for iname in sorted(installed):
                if iname not in requested and iname != name and installed[iname][1] & mine:
                    hit = iname
                    break
        if hit:
            out[name] = hit
    return out


async def detect_conflicts(pkgs: list[Pkg], valid: Callable[[str], bool]) -> Optional[bool]:
    """Unselect repo packages that conflict with the installed set (pacman only; mutates ``pkgs``).
    -> True checked, False tried but failed (caller notes it), None pacman missing (silent)."""
    names = list(dict.fromkeys(p.name for p in pkgs if p.kind == "repo" and valid(p.name)))
    if not names:
        return None
    total = 0
    reqinfo: dict[str, tuple[set[str], set[str]]] = {}
    r = await _local_argv(["pacman", "-Qi"])
    if r is None:
        return None
    if r[0] != 0:
        return False
    total += len(r[1])
    installed = parse_pacman_info(r[1], valid)
    for i in range(0, min(len(names), CONFLICT_CHUNK * CONFLICT_MAX_CHUNKS), CONFLICT_CHUNK):
        r = await _local_argv(["pacman", "-Si", "--", *names[i:i + CONFLICT_CHUNK]])
        if r is None:
            return None
        total += len(r[1])
        if r[0] != 0 or total > CONFLICT_TOTAL_BYTES:
            return False
        reqinfo.update(parse_pacman_info(r[1], valid))
    want = set(names)
    reqinfo = {n: v for n, v in reqinfo.items() if n in want}   # fake blocks never count
    reqall = {n: reqinfo.get(n, (set(), set())) for n in names}
    for n, owner in find_conflicts(reqall, installed).items():
        for p in pkgs:
            if p.name == n and p.kind == "repo":
                p.selected = False
                p.note = clean(f"conflicts with installed {owner}")[:CONFLICT_NOTE_MAX]
    return True


SIZE_SCRIPT = r'''
emit() { # tag dir
  cd "$2" 2>/dev/null || return
  for f in * .[!.]* ..?*; do
    [ -e "$f" ] || continue
    [ -L "$f" ] && continue
    kb=$(du -skx -- "$f" 2>/dev/null | cut -f1)
    if [ -d "$f" ]; then t=d; else t=f; fi
    printf '%s\t%s\t%s\t%s\0' "$1" "${kb:-0}" "$t" "$f"
  done
}
emit T "$HOME"; emit C "$HOME/.config"; emit A "$HOME/.local/share"
'''

GIT_SCRIPT = r'''
find "$HOME" -maxdepth 5 -type d -name .git -not -path '*/node_modules/*' -not -path "$HOME/.cache/*" \
  -not -path "$HOME/.local/*" -not -path "$HOME/.cargo/*" -not -path "$HOME/.npm/*" 2>/dev/null |
while read -r g; do r=${g%/.git}
  d=$(git -C "$r" status --porcelain 2>/dev/null | wc -l)
  u=$(git -C "$r" log --branches --not --remotes --oneline 2>/dev/null | wc -l)
  n=$(git -C "$r" remote 2>/dev/null | wc -l)
  s=$(git -C "$r" stash list 2>/dev/null | wc -l)
  printf '%s\t%s\t%s\t%s\t%s\n' "$r" "$d" "$u" "$n" "$s"
done
'''

SERVICES_SCRIPT = r'''
echo "## openrc"; rc-update show 2>/dev/null | awk '{print $1}'
echo "## runit"; ls /etc/runit/runsvdir/current /var/service 2>/dev/null
echo "## s6/66"; 66-enable -h >/dev/null 2>&1 && 66-inservice -l 2>/dev/null
echo "## dinit"; ls /etc/dinit.d/boot.d 2>/dev/null
echo "## systemd"; systemctl list-unit-files --state=enabled --no-legend 2>/dev/null | awk '{print $1}'
'''


def parse_repo_line(line: str) -> Repo | None:
    """Defensive parse of 'path<TAB>dirty<TAB>unpushed<TAB>remotes<TAB>stashes'."""
    p = line.split("\t")
    if len(p) != 5 or not p[0]:
        return None
    if not all(x.isascii() and x.isdigit() and len(x) <= 12 for x in p[1:]):
        return None
    nums = [int(x) for x in p[1:]]
    return Repo(clean(p[0]), *nums)


def classify_packages(explicit: list[str], foreign: list[str], repo_set: set[str],
                      have: set[str], source: Optional[OSProfile] = None,
                      target: Optional[OSProfile] = None, *,
                      allow_foreign: Optional[bool] = None) -> tuple[list[Pkg], int, list[str]]:
    """-> (pkgs to install, already-installed count, skipped names). Names come from the
    untrusted laptop: anything that is not a valid TARGET package name is skipped, never passed on.
    A name that either profile calls system-level is skipped. ``source``/``target`` default to the
    pacman rules (the historic behaviour). Foreign (AUR-style) packages need ``allow_foreign``
    (default: the target backend has foreign helpers)."""
    tb = target.backend if target is not None and target.backend else BACKENDS["pacman"]
    if allow_foreign is None:
        allow_foreign = bool(tb.foreign_helpers)

    def is_system(n: str) -> bool:
        return (source.is_system(n) if source is not None else False) or \
               (target.is_system(n) if target is not None else False) or \
               (source is None and target is None and tb.is_system(n))

    pkgs: list[Pkg] = []
    skipped: list[str] = []
    installed = 0
    fset = set(foreign)
    for name in explicit:
        if not tb.valid_name(name):
            if len(skipped) < MAX_LIST:
                skipped.append(clean(name)[:MAX_NAME])
            continue
        if len(pkgs) >= MAX_LIST:
            break
        if name in have:
            installed += 1
        elif is_system(name):
            if len(skipped) < MAX_LIST:
                skipped.append(name)
        elif name in fset:
            if allow_foreign:
                pkgs.append(Pkg(name, "aur", selected=False))
            elif len(skipped) < MAX_LIST:
                skipped.append(f"{name} (foreign: target has no AUR-style helper)")
        elif name in repo_set:
            pkgs.append(Pkg(name, "repo"))
        elif len(skipped) < MAX_LIST:
            skipped.append(name)
    return pkgs, installed, skipped


# ---------------------------------------------------------------- OS / init detection
_INIT_COMM = {"systemd": "systemd", "openrc-init": "openrc", "runit": "runit", "runit-init": "runit",
              "s6-svscan": "s6", "s6-linux-init": "s6", "dinit": "dinit"}
_INIT_TOKENS = ("openrc", "runit", "s6", "dinit", "66")
OSREL_CMD = "cat /etc/os-release 2>/dev/null || cat /usr/lib/os-release 2>/dev/null"
_ALL_BINARIES = tuple(dict.fromkeys(b for be in BACKENDS.values() for b in be.binaries))
BINARIES_CMD = "command -v " + " ".join(_ALL_BINARIES) + " 2>/dev/null"
INIT_PROBE_CMD = (
    "[ -d /etc/runit ] || [ -d /run/runit ] && echo runit; "
    "ls -d /etc/s6* /run/s6* 2>/dev/null | head -n1 | grep -q . && echo s6; "
    "[ -d /etc/dinit.d ] && echo dinit; [ -d /etc/66 ] && echo 66; true")


def parse_binaries(out: str) -> set[str]:
    """`command -v` output -> known package-manager binary names (basenames, whitelisted)."""
    names = {ln.strip().rsplit("/", 1)[-1] for ln in out.splitlines()[:64]}
    return names & set(_ALL_BINARIES)


def _local_os_release() -> str:
    for p in ("/etc/os-release", "/usr/lib/os-release"):
        try:
            with open(p, "rb") as f:
                return f.read(distros.MAX_OSREL_BYTES).decode(errors="replace")
        except OSError:
            continue
    return ""


def _local_cmds() -> set[str]:
    return {b for b in _ALL_BINARIES if shutil.which(b)}


def _local_omarchy() -> bool:
    home = os.path.expanduser("~")
    return any(os.path.exists(p) for p in (
        os.path.join(home, ".config", "omarchy"), "/usr/share/omarchy",
        os.path.join(home, ".local", "share", "omarchy")))


async def _detect_init(conn: Conn, comm: str) -> str:
    comm = comm.strip()
    if comm in _INIT_COMM:
        return _INIT_COMM[comm]
    if (await conn.run("command -v rc-service"))[0] == 0:
        return "openrc"
    _, probe = await conn.run(INIT_PROBE_CMD)
    toks = [t.strip() for t in probe.splitlines()[:8]]
    for t in _INIT_TOKENS:
        if t in toks:
            return t
    return comm or "unknown"


# `hostname` is not installed on minimal Arch/Fedora/openSUSE; `uname -n` is always there. An empty
# hostname would silently disable restoring the saved selection (it is matched by hostname).
SYSTEM_CMD = ('printf "%s\\n" "$HOME" "$(hostname 2>/dev/null || uname -n)" "$(uname -o 2>/dev/null)" '
              '"$(uname -r)" "$(ps -p1 -o comm=)"')


async def scan(conn: Conn, report: Report, *, source_os: Optional[str] = None,
               target_os: Optional[str] = None, config: Optional[Config] = None) -> Inventory:
    inv = Inventory()
    local_home = os.path.expanduser("~")

    report("system", "run", "")
    rc, out = await conn.run(SYSTEM_CMD)
    parts = out.split("\n") + [""] * 5
    inv.home, inv.hostname, inv.distro, inv.kernel, init = (clean(x) for x in parts[:5])
    _, osrel = await conn.run(OSREL_CMD)
    _, bins = await conn.run(BINARIES_CMD)
    info = distros.parse_os_release(osrel)
    inv.distro = info.get("PRETTY_NAME") or info.get("NAME") or inv.distro
    inv.init = await _detect_init(conn, init)
    det_src = detect_profile(osrel, parse_binaries(bins))
    det_tgt = detect_profile(_local_os_release(), _local_cmds(), omarchy=_local_omarchy())
    inv.source, inv.target = resolve_profiles(source_os, target_os, config or Config(),
                                              det_src, det_tgt)
    report("system", "ok", f"{inv.hostname} · {inv.distro} · {inv.init} "
                           f"({inv.source.name} -> {inv.target.name})")

    report("packages", "run", "")
    sb, tb = inv.source.backend, inv.target.backend
    if sb is None or tb is None:
        side = "source" if sb is None else "target"
        osn = (inv.source if sb is None else inv.target).name
        inv.pkg_note = f"files only: {side} OS ({osn}) has no supported package manager"
        report("packages", "ok", inv.pkg_note)
    else:
        async def _none() -> tuple[int, str]:
            return 0, ""
        (_, exp), (_, foreign), repo_names, installed = await asyncio.gather(
            conn.run(sb.explicit_cmd), conn.run(sb.foreign_cmd) if sb.foreign_cmd else _none(),
            _local(tb.available_cmd), _local(tb.installed_cmd))
        repo_set, have = set(repo_names.split()), set(installed.split())
        explicit, foreign = exp.split(), foreign.split()
        ok = lambda n: sb.valid_name(n) or tb.valid_name(n)  # noqa: E731 - never reaches a shell
        inv.explicit_raw = [n for n in explicit if ok(n)][:MAX_LIST]
        inv.foreign_raw = [n for n in foreign if ok(n)][:MAX_LIST]
        explicit, foreign = explicit[:4 * MAX_LIST], foreign[:4 * MAX_LIST]
        inv.pkgs, inv.pkgs_installed, inv.pkgs_skipped = classify_packages(
            explicit, foreign, repo_set, have, inv.source, inv.target)
        notes = []
        if inv.source.family != inv.target.family:
            notes.append(f"cross-distro ({inv.source.name} -> {inv.target.name}): package names were "
                         "matched literally across package managers, so many will be skipped")
        if explicit and not repo_set:
            notes.append(f"could not list {tb.label} repositories on this machine")
        if tb.id == "pacman" and inv.pkgs:
            if await detect_conflicts(inv.pkgs, tb.valid_name) is False:
                notes.append(CONFLICT_UNAVAILABLE)
        inv.pkg_note = "; ".join(notes)
        report("packages", "warn" if notes else "ok",
               f"{len(inv.explicit_raw)} explicit · {len(inv.pkgs)} to install · "
               f"{inv.pkgs_installed} already here")

    report("services", "run", "")
    _, svc = await conn.run(SERVICES_SCRIPT)
    inv.services = clean(svc[:MAX_SERVICES_CHARS])
    report("services", "ok", f"init: {inv.init}")

    report("git", "run", "")
    _, g = await conn.run(GIT_SCRIPT, timeout=90)
    for ln in g.splitlines():
        r = parse_repo_line(ln)
        if r:
            inv.repos.append(r)
    risky = sum(r.risky for r in inv.repos)
    report("git", "warn" if risky else "ok", f"{len(inv.repos)} repos · {risky} need attention")

    report("sizes", "run", "measuring folders…")
    count = 0
    async for ln in conn.records(SIZE_SCRIPT):
        p = ln.split("\t", 3)
        if len(p) != 4:
            continue
        tag, kb, typ, name = p
        if not safe_name(name) or any(c in name for c in "\n\r\t") or tag not in ("T", "C", "A"):
            continue  # hostile / malformed name from the remote: never becomes an Item
        if count >= MAX_ITEMS:
            break
        count += 1
        if count % 5 == 0:
            report("sizes", "run", f"{count} entries · {name[:30]}")
        kb = int(kb) if kb.isascii() and kb.isdigit() else 0
        if tag == "T":
            if name in SKIP_TOP:
                continue
            if name in SECRETS:
                g_, sel, note = "secrets", True, "keys & credentials"
            elif name.startswith("."):
                g_, sel, note = "dotfiles", True, ""
                if name in inv.target.reinstall:
                    sel, note = False, "reinstall instead (package manager)"
            else:
                g_, sel, note = "folders", True, ""
                if name in ("Downloads", "snap"):
                    sel, note = False, "usually disposable"
            path = f"{inv.home}/{name}"
            if g_ in ("dotfiles",) and os.path.exists(os.path.join(local_home, name)):
                sel, note = False, "already exists here"
        elif tag == "C":
            g_, path, sel, note = "config", f"{inv.home}/.config/{name}", True, ""
            if name in inv.target.managed_config:
                sel, note = False, inv.target.managed_note
            elif os.path.exists(os.path.join(local_home, ".config", name)):
                sel, note = False, "already exists here"
        else:
            g_, path, sel, note = "appdata", f"{inv.home}/.local/share/{name}", False, ""
        inv.items.append(Item(g_, name, path, typ == "d", kb, sel, note))
    report("sizes", "ok", f"{count} entries measured")
    return inv
