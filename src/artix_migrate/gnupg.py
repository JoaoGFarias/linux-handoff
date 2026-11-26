"""Post-transfer GnuPG step: re-enable keyboxd and verify that the old keys are visible.

The old common.conf is never copied (options such as keyboxd-program run other programs). Only the literal
`use-keyboxd` line is written here, without it GnuPG ignores public-keys.d/ and lists no keys.
"""
from __future__ import annotations

import os
import re
import shlex

OPTION = "use-keyboxd"
LOCKS = ["*.lock", ".#lk*"]     # name the old machine's processes; copied, they block GnuPG here
OPTION_RE = re.compile(rf"^[ \t]*{OPTION}[ \t]*\r?$", re.M)
EMPTY_KEYBOX = 32          # bytes: a pubring.kbx that holds only its header
LIST = "--batch --no-auto-check-trustdb --with-colons"


def _read(path: str) -> str:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return ""
    with os.fdopen(fd, errors="replace") as f:
        return f.read(65536)


def has_own_keyring(home: str) -> bool:
    """True when this machine already keeps public keys outside keyboxd (call BEFORE transferring).
    Switching such a keyring to keyboxd would hide those keys."""
    try:
        if OPTION_RE.search(_read(os.path.join(home, "common.conf"))):
            return False
    except OSError:
        return True
    for name in ("pubring.kbx", "pubring.gpg"):
        try:
            if os.path.getsize(os.path.join(home, name)) > EMPTY_KEYBOX:
                return True
        except OSError:
            pass
    return False


def _enable(home: str) -> None:
    path = os.path.join(home, "common.conf")
    text = _read(path)      # raises OSError for a symlink
    if OPTION_RE.search(text):
        return
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a") as f:
        f.write(("\n" if text and not text.endswith("\n") else "") + OPTION + "\n")


async def _fingerprints(conn, home: str) -> set[str] | None:
    """Primary-key fingerprints (public and secret) GnuPG lists for `home`; None if it cannot be listed."""
    found: set[str] = set()
    for what, tag in (("--list-keys", "pub"), ("--list-secret-keys", "sec")):
        rc, out = await conn.run(f"gpg --homedir {shlex.quote(home)} {LIST} {what}", timeout=60)
        if rc != 0:
            return None
        primary = False
        for line in out.splitlines():
            f = line.split(":")
            if f[0] == tag:
                primary = True
            elif f[0] == "fpr" and primary and len(f) > 9:
                found.add(f"{tag}:{f[9]}")
                primary = False
    return found


async def finish(old, new, old_home: str, new_home: str, keep_keyring: bool) -> tuple[bool, str]:
    """(ok, message). `old` and `new` are connections to the old laptop and to this machine."""
    rc, conf = await old.run(f"cat -- {shlex.quote(old_home + '/common.conf')}", timeout=30)
    if rc == 0 and OPTION_RE.search(conf) and not keep_keyring:
        try:
            _enable(new_home)
        except OSError:
            return False, f"could not write {OPTION} to common.conf (is it a symlink?)"
        # running daemons must re-read the configuration
        await new.run(f"gpgconf --homedir {shlex.quote(new_home)} --kill all", timeout=30)
    expected = await _fingerprints(old, old_home)
    if expected is None:
        return True, "not verified: could not list keys on the old laptop"
    actual = await _fingerprints(new, new_home)
    if actual is None:
        return False, "could not list keys on this machine"
    missing = {k.split(":", 1)[1] for k in expected - actual}
    if missing:
        why = " (existing keyring kept: import them manually)" if keep_keyring else ""
        return False, f"{len(missing)} key(s) from the old laptop are not visible here{why}"
    return True, f"all {len({k.split(':', 1)[1] for k in expected})} key(s) visible"
