"""Scan the old laptop and classify what's worth moving."""
from __future__ import annotations

import asyncio
import os
import re
from dataclasses import dataclass, field
from typing import Callable

from .conn import Conn
from .sanitize import clean, safe_name, safe_pkg

MAX_LIST = 20000
MAX_ITEMS = 50000
MAX_SERVICES_CHARS = 64 * 1024
MAX_NAME = 255

GROUPS = ("folders", "dotfiles", "config", "appdata", "secrets")

# Things that are better reinstalled than copied (toolchains, caches).
REINSTALL = {".cargo", ".rustup", ".nvm", ".npm", ".pyenv", ".gradle", ".m2", ".bun",
             ".deno", ".rbenv", ".gem", ".sdkman", ".yarn", ".pnpm-store", ".java",
             ".nuget", ".dotnet", ".conda", ".virtualenvs", ".wine"}
SECRETS = {".ssh", ".gnupg", ".password-store"}
SKIP_TOP = {".cache", ".local", ".config", ".Trash", ".xsession-errors", ".ICEauthority",
            ".Xauthority", ".xinitrc", ".xprofile", ".bash_history", ".zsh_history"}
OMARCHY_CONFIG = {"hypr", "omarchy", "uwsm", "waybar", "walker", "mako", "swayosd", "elephant",
                  "alacritty", "kitty", "ghostty", "foot", "btop", "fastfetch", "lazygit",
                  "systemd", "environment.d", "xdg-desktop-portal", "chromium", "brave",
                  "gtk-3.0", "gtk-4.0", "fontconfig", "Typora", "imv", "mpv", "starship.toml"}
# Browser / app caches that bloat but aren't worth the transfer.
EXCLUDES = ["node_modules", ".venv", "venv", "__pycache__", "*.pyc", "target/debug",
            "target/release", ".next", ".cache", "*.tmp", ".Trash*"]

ARTIX_RE = re.compile(r"(-(openrc|runit|s6|dinit|suite66)$)|^(artix-|elogind|openrc$|runit$|s6|dinit$|66$|"
                      r"linux(-lts|-zen|-hardened)?(-headers)?$|linux-firmware|base$|base-devel$|grub$|"
                      r"efibootmgr$|os-prober$|(intel|amd)-ucode$|networkmanager$|connman$)")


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
                      have: set[str]) -> tuple[list[Pkg], int, list[str]]:
    """-> (pkgs to install, already-installed count, skipped names). Names come from the
    untrusted laptop: anything that is not a plain package name is skipped, never passed on."""
    pkgs: list[Pkg] = []
    skipped: list[str] = []
    installed = 0
    fset = set(foreign)
    for name in explicit:
        if not safe_pkg(name):
            if len(skipped) < MAX_LIST:
                skipped.append(clean(name)[:MAX_NAME])
            continue
        if len(pkgs) >= MAX_LIST:
            break
        if name in have:
            installed += 1
        elif ARTIX_RE.search(name):
            if len(skipped) < MAX_LIST:
                skipped.append(name)
        elif name in fset:
            pkgs.append(Pkg(name, "aur", selected=False))
        elif name in repo_set:
            pkgs.append(Pkg(name, "repo"))
        elif len(skipped) < MAX_LIST:
            skipped.append(name)
    return pkgs, installed, skipped


async def scan(conn: Conn, report: Report) -> Inventory:
    inv = Inventory()
    local_home = os.path.expanduser("~")

    report("system", "run", "")
    rc, out = await conn.run(
        'printf "%s\\n" "$HOME" "$(hostname)" "$(. /etc/os-release; echo $PRETTY_NAME)" '
        '"$(uname -r)" "$(ps -p1 -o comm=)"')
    parts = out.split("\n") + [""] * 5
    inv.home, inv.hostname, inv.distro, inv.kernel, init = (clean(x) for x in parts[:5])
    inv.init = "systemd" if init.strip() == "systemd" else (
        "openrc" if (await conn.run("command -v rc-service"))[0] == 0 else init.strip() or "unknown")
    report("system", "ok", f"{inv.hostname} · {inv.distro} · {inv.init}")

    # Package lists + local comparison, concurrently.
    report("packages", "run", "")
    (_, exp), (_, foreign), repo_names, installed = await asyncio.gather(
        conn.run("pacman -Qqe"), conn.run("pacman -Qqm"),
        _local("pacman -Slq"), _local("pacman -Qq"))
    repo_set, have = set(repo_names.split()), set(installed.split())
    explicit, foreign = exp.split(), foreign.split()
    inv.explicit_raw = [n for n in explicit if safe_pkg(n)][:MAX_LIST]
    inv.foreign_raw = [n for n in foreign if safe_pkg(n)][:MAX_LIST]
    explicit, foreign = explicit[:4 * MAX_LIST], foreign[:4 * MAX_LIST]
    inv.pkgs, inv.pkgs_installed, inv.pkgs_skipped = classify_packages(explicit, foreign, repo_set, have)
    report("packages", "ok", f"{len(inv.explicit_raw)} explicit · {len(inv.pkgs)} to install · "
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
                if name in REINSTALL:
                    sel, note = False, "reinstall instead (mise/pacman)"
            else:
                g_, sel, note = "folders", True, ""
                if name in ("Downloads", "snap"):
                    sel, note = False, "usually disposable"
            path = f"{inv.home}/{name}"
            if g_ in ("dotfiles",) and os.path.exists(os.path.join(local_home, name)):
                sel, note = False, "already exists here"
        elif tag == "C":
            g_, path, sel, note = "config", f"{inv.home}/.config/{name}", True, ""
            if name in OMARCHY_CONFIG:
                sel, note = False, "managed by Omarchy"
            elif os.path.exists(os.path.join(local_home, ".config", name)):
                sel, note = False, "already exists here"
        else:
            g_, path, sel, note = "appdata", f"{inv.home}/.local/share/{name}", False, ""
        inv.items.append(Item(g_, name, path, typ == "d", kb, sel, note))
    report("sizes", "ok", f"{count} entries measured")
    return inv
