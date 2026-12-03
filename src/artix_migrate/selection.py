"""Remember what the user ticked so a re-run can restore it.

The file is under the user's control but treated as hostile on load: size-capped, type-checked,
every key re-validated, unknown things ignored, never raises. The password is never stored.
"""
from __future__ import annotations

import json
import os
import re
import stat
import tempfile
from dataclasses import dataclass, field

from .sanitize import safe_host, safe_name, safe_pkg, safe_user

VERSION = 1
MAX_BYTES = 1024 * 1024
MAX_ENTRIES = 100_000
MODES = ("smart", "staging", "inplace")
_OS_ID_RE = re.compile(r"[a-z0-9_-]{1,32}")
_GROUPS = ("folders", "dotfiles", "config", "appdata", "secrets")


@dataclass
class Selection:
    hostname: str = ""
    items: set[str] = field(default_factory=set)        # selected item keys
    pkgs: set[str] = field(default_factory=set)         # selected package names
    seen_items: set[str] = field(default_factory=set)   # every item key present at save time
    seen_pkgs: set[str] = field(default_factory=set)
    mode: str = "smart"
    host: str = ""
    user: str = ""
    port: int = 22
    source_os: str = ""     # optional (older files lack them); informational only
    target_os: str = ""


@dataclass
class Applied:
    items: int      # items ticked after applying
    pkgs: int       # packages ticked after applying
    new_count: int  # items on the old laptop the file did not know about (kept at defaults)


def default_path() -> str:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "artix-migrate", "selection.json")


def _item_key_ok(k) -> bool:
    if not isinstance(k, str) or len(k) > 300:
        return False
    group, sep, name = k.partition(":")
    return (bool(sep) and group in _GROUPS and safe_name(name) and len(name) <= 255
            and not name.startswith("-"))


def _pkg_ok(n) -> bool:
    return isinstance(n, str) and safe_pkg(n)


def _os_ok(v) -> bool:
    return isinstance(v, str) and bool(_OS_ID_RE.fullmatch(v))


def save_selection(inv, mode: str = "smart", host: str = "", user: str = "", port: int = 22,
                   path: str | None = None, source_os: str = "", target_os: str = "") -> str:
    """Write the selection atomically (0700 dir, 0600 file); returns the path. Raises OSError."""
    path = path or default_path()
    d = os.path.dirname(path)
    os.makedirs(d, mode=0o700, exist_ok=True)
    if os.path.basename(d) == "artix-migrate" and not os.path.islink(d):
        os.chmod(d, 0o700)
    data = {
        "version": VERSION,
        "hostname": inv.hostname,
        "mode": mode if mode in MODES else "smart",
        "items": sorted(i.key for i in inv.items if i.selected),
        "seen_items": sorted(i.key for i in inv.items),
        "pkgs": sorted(p.name for p in inv.pkgs if p.selected),
        "seen_pkgs": sorted(p.name for p in inv.pkgs),
        "host": host, "user": user, "port": port,
    }
    if _os_ok(source_os):
        data["source_os"] = source_os
    if _os_ok(target_os):
        data["target_os"] = target_os
    raw = json.dumps(data, indent=1).encode()
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".selection.", suffix=".tmp")   # O_EXCL, 0600
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)      # replaces a symlink at `path` itself; never follows it
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


def _strs(v, ok) -> set[str]:
    if not isinstance(v, list):
        return set()
    return {x for x in v[:MAX_ENTRIES] if ok(x)}


def load_selection(path: str | None = None) -> Selection | None:
    """Never raises. None when missing, unreadable, oversized, or not a valid version-1 file."""
    path = path or default_path()
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                return None
            raw = f.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            return None
        d = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError, MemoryError):
        return None
    if not isinstance(d, dict) or type(d.get("version")) is not int or d["version"] != VERSION:
        return None
    host_name = d.get("hostname")
    if not isinstance(host_name, str):
        return None
    items = _strs(d.get("items"), _item_key_ok)
    pkgs = _strs(d.get("pkgs"), _pkg_ok)
    sel = Selection(
        hostname=host_name, items=items, pkgs=pkgs,
        seen_items=_strs(d.get("seen_items"), _item_key_ok) | items,
        seen_pkgs=_strs(d.get("seen_pkgs"), _pkg_ok) | pkgs,
        mode=d.get("mode") if d.get("mode") in MODES else "smart")
    h, u, p = d.get("host"), d.get("user"), d.get("port")
    if isinstance(h, str) and safe_host(h):
        sel.host = h
    if isinstance(u, str) and safe_user(u):
        sel.user = u
    if type(p) is int and 0 < p < 65536:
        sel.port = p
    if _os_ok(d.get("source_os")):
        sel.source_os = d["source_os"]
    if _os_ok(d.get("target_os")):
        sel.target_os = d["target_os"]
    return sel


def snapshot_defaults(inv) -> dict:
    return {"items": {i.key: i.selected for i in inv.items},
            "pkgs": {p.name: p.selected for p in inv.pkgs}}


def reset_to_defaults(inv, defaults: dict) -> None:
    for i in inv.items:
        i.selected = defaults["items"].get(i.key, i.selected)
    for p in inv.pkgs:
        p.selected = defaults["pkgs"].get(p.name, p.selected)


def apply_selection(inv, sel: Selection | None) -> Applied | None:
    """Apply a saved selection to a fresh scan. None (and no change) if it is for another host."""
    if sel is None or not inv.hostname or sel.hostname != inv.hostname:
        return None
    new = 0
    for i in inv.items:
        if i.key in sel.seen_items:
            i.selected = i.key in sel.items
        else:
            new += 1
    for p in inv.pkgs:
        if p.note:
            continue   # a conflict with an installed package wins over a stale saved tick
        if p.name in sel.seen_pkgs:
            p.selected = p.name in sel.pkgs
    return Applied(sum(i.selected for i in inv.items), sum(p.selected for p in inv.pkgs), new)


def clear_selection(path: str | None = None) -> bool:
    try:
        os.unlink(path or default_path())
        return True
    except OSError:
        return False
