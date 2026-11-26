"""Everything that comes from the OLD laptop (or the LAN) is untrusted. Validate/clean it here."""
from __future__ import annotations

import os
import re

# C0/C1 controls plus bidi overrides/isolates/marks and Unicode line separators.
_CTRL = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\u200e\u200f\u061c\u2028\u2029]")
PKG_RE = re.compile(r"[a-z0-9@][a-z0-9@._+-]*")
USER_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}")
HOST_RE = re.compile(r"[A-Za-z0-9_.-]+|\[[0-9A-Fa-f:.]+\]")


def clean(s: str) -> str:
    """Strip control chars (ESC/OSC/CSI injection, newlines) from text we will display or log."""
    return _CTRL.sub("?", s)


def safe_name(n: str) -> bool:
    """A single path component with no separators, traversal or control characters."""
    return (bool(n) and n not in (".", "..") and "/" not in n
            and not _CTRL.search(n) and not any(c in n for c in "\n\r\t"))


def safe_pkg(n: str) -> bool:
    return len(n) <= 255 and bool(PKG_RE.fullmatch(n))


def safe_user(u: str) -> bool:
    """Conservative POSIX-style login name; never anything a shell or ssh would treat specially."""
    return bool(USER_RE.fullmatch(u))


def safe_host(h: str) -> bool:
    return bool(h) and not h.startswith("-") and bool(HOST_RE.fullmatch(h))


def inside(base: str, p: str) -> bool:
    base, p = os.path.realpath(base), os.path.realpath(p)
    return p == base or p.startswith(base + os.sep)
