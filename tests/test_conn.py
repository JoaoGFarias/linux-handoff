import asyncio
import glob
import os
import stat
import subprocess
import sys
import tempfile

import pytest

from artix_migrate import conn as C
from artix_migrate.conn import Conn, ConnError

PW = "s3cr3t-PW-xyz"

FAKE_SSH = r'''#!/bin/sh
[ -n "$FAKE_REC" ] || exit 0
{ echo "--CALL--"; printf '%s\n' "$@"; } >> "$FAKE_REC.argv"
env > "$FAKE_REC.env"
if [ -n "$SSH_ASKPASS" ]; then
  stat -c %a "$SSH_ASKPASS" > "$FAKE_REC.askmode"
  stat -c %a "$(dirname "$SSH_ASKPASS")" > "$FAKE_REC.dirmode"
  ls -A "$(dirname "$SSH_ASKPASS")" > "$FAKE_REC.ls"
  "$SSH_ASKPASS" > "$FAKE_REC.pw"
fi
if [ -n "$FAKE_SSH_EXIT" ] && [ "$FAKE_SSH_EXIT" != 0 ]; then echo "boom" >&2; exit "$FAKE_SSH_EXIT"; fi
exit 0
'''

FAKE_KEYSCAN = r'''#!/bin/sh
echo "# comment"
echo "$FAKE_SCAN_HOST ssh-rsa AAAArsa"
echo "$FAKE_SCAN_HOST ssh-ed25519 AAAAed"
'''
FAKE_KEYGEN = r'''#!/bin/sh
if [ "$1" = "-lf" ]; then
  read -r h t k
  echo "256 SHA256:FAKEFP$t $h (ED25519)"; exit 0
fi
if [ "$1" = "-F" ]; then
  [ -f "$4" ] && grep -qF -- "$2" "$4" && { echo found; exit 0; }
  exit 1
fi
exit 2
'''


def script(path, body):
    path.write_text(body)
    path.chmod(0o755)


@pytest.fixture
def env(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    tmpd = tmp_path / "tmp"
    tmpd.mkdir()
    script(bindir / "ssh", FAKE_SSH)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("FAKE_REC", str(tmp_path / "rec"))
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.setattr(tempfile, "tempdir", str(tmpd))
    return type("E", (), dict(bin=bindir, home=home, tmp=tmpd, rec=str(tmp_path / "rec")))


def rec_argv(env):
    return open(env.rec + ".argv").read().splitlines()


# ---- F2 / F11 argv -------------------------------------------------------
def test_ssh_argv_strict_hostkey_and_no_forwarding():
    c = Conn(host="h", user="u")
    flat = c._ssh_base() + c._argv("true") + c.rsync_argv("/x", "/d", excludes=[], ignore_existing=False, is_dir=False)
    assert not any("accept-new" in a for a in flat)
    assert "StrictHostKeyChecking=yes" in c._ssh_base()
    for o in ("ForwardAgent=no", "ForwardX11=no", "ClearAllForwardings=yes"):
        assert o in c._ssh_base()


def test_double_dash_before_target():
    c = Conn(host="h", user="u")
    a = c._argv("true")
    assert a[a.index("u@h") - 1] == "--"


@pytest.mark.parametrize("host,user", [
    ("-oProxyCommand=touch /tmp/pwn", "u"), ("h", "-oProxyCommand=x"),
    ("h", "a b"), ("h", "a\nb"), ("h x", "u"), ("", "u")])
async def test_hostile_host_user_rejected(env, host, user):
    c = Conn(host=host, user=user)
    with pytest.raises(ConnError):
        await c.connect()
    assert not os.path.exists(env.rec + ".argv")  # ssh never launched
    assert os.listdir(env.tmp) == []


# ---- F6 password ---------------------------------------------------------
def test_password_not_in_repr():
    c = Conn(host="h", user="u", password=PW)
    assert PW not in repr(c) and PW not in str(c)


async def test_password_delivery(env):
    c = Conn(host="h", user="u", password=PW)
    await c.connect()
    argv = "\n".join(rec_argv(env))
    envdump = open(env.rec + ".env").read()
    assert PW not in argv
    assert PW not in envdump                      # not inherited by (daemonized) ssh
    assert "MIGRATE_PW" not in envdump
    assert open(env.rec + ".pw").read().strip() == PW   # askpass did deliver it
    assert open(env.rec + ".dirmode").read().strip() == "700"
    assert open(env.rec + ".askmode").read().strip() == "700"
    assert "ControlPersist=60s" in argv
    # secret gone after connect, password blanked
    assert c.password == ""
    for root, _, files in os.walk(c._dir):
        for f in files:
            assert PW not in open(os.path.join(root, f), errors="replace").read()
    await c.close()


# ---- F10 leak ------------------------------------------------------------
async def test_connect_failure_cleans_tempdir(env, monkeypatch):
    monkeypatch.setenv("FAKE_SSH_EXIT", "255")
    c = Conn(host="h", user="u", password=PW)
    with pytest.raises(ConnError):
        await c.connect()
    assert glob.glob(os.path.join(env.tmp, "artix-migrate-*")) == []
    assert c._dir == ""
    assert c.password == ""


async def test_atexit_cleanup_runs_ssh_exit(env):
    c = Conn(host="h", user="u")
    await c.connect()
    d = c._dir
    assert os.path.isdir(d)
    C._cleanup_all()
    assert not os.path.exists(d)
    assert "exit" in rec_argv(env)


def test_atexit_registered():
    import atexit
    # unregister returns None either way; check by running registered callbacks list via _exithandlers absent in 3.13
    assert callable(C._cleanup_all) and C._ATEXIT_REGISTERED


# ---- F2 host key ---------------------------------------------------------
@pytest.fixture
def keytools(env, monkeypatch):
    script(env.bin / "ssh-keyscan", FAKE_KEYSCAN)
    script(env.bin / "ssh-keygen", FAKE_KEYGEN)
    monkeypatch.setenv("FAKE_SCAN_HOST", "example.org")
    return env


async def test_hostkey_status_unknown(keytools):
    c = Conn(host="example.org", user="u")
    fp, known = await c.hostkey_status()
    assert "SHA256:" in fp and "(ED25519)" in fp
    assert known is False


async def test_hostkey_status_known(keytools):
    os.makedirs(keytools.home / ".ssh")
    (keytools.home / ".ssh" / "known_hosts").write_text("example.org ssh-ed25519 AAAAed\n")
    fp, known = await Conn(host="example.org").hostkey_status()
    assert known is True


async def test_hostkey_unreachable(env):
    script(env.bin / "ssh-keyscan", "#!/bin/sh\nexit 1\n")
    script(env.bin / "ssh-keygen", FAKE_KEYGEN)
    with pytest.raises(ConnError):
        await Conn(host="example.org").hostkey_status()


async def test_hostkey_rejects_hostile_host(keytools):
    with pytest.raises(ConnError):
        await Conn(host="-oProxyCommand=x").hostkey_status()


async def test_trust_hostkey_writes_0600(keytools):
    c = Conn(host="example.org", user="u")
    await c.hostkey_status()
    await c.trust_hostkey()
    kh = keytools.home / ".ssh" / "known_hosts"
    assert stat.S_IMODE(kh.stat().st_mode) == 0o600
    assert stat.S_IMODE(kh.parent.stat().st_mode) == 0o700
    text = kh.read_text()
    assert text.startswith("|1|") and "example.org" not in text   # hashed
    assert "ssh-ed25519 AAAAed" in text and "AAAArsa" not in text


# ---- F8 rsync ------------------------------------------------------------
def test_rsync_safety_flags():
    c = Conn(host="h", user="u")
    a = c.rsync_argv("/home/u/x", "/dst", excludes=[], ignore_existing=False, is_dir=True)
    for f in ("--safe-links", "--no-specials", "--no-devices", "--chmod=ugo-s"):
        assert f in a
    assert a[-3] == "--" and "-n" not in a
    d = c.rsync_argv("/home/u/x", "/dst", excludes=[], ignore_existing=False, is_dir=False, dry_run=True)
    assert "-n" in d


@pytest.mark.parametrize("bad", ["/a\nb", "/a\x1b[31m", "/a\x00b", "/a\x7f"])
def test_rsync_rejects_control_chars(bad):
    with pytest.raises(ConnError):
        Conn(host="h").rsync_argv(bad, "/d", excludes=[], ignore_existing=False, is_dir=False)


def test_rsync_leading_dash_src_after_double_dash():
    a = Conn(local=True).rsync_argv("-rf", "/d", excludes=[], ignore_existing=False, is_dir=False)
    assert a[a.index("--") + 1:] == ["-rf", "/d"]


@pytest.mark.parametrize("ver,ok", [("3.2.3", False), ("3.2.5", True), ("3.4.1", True), ("2.6.9", False)])
def test_check_rsync_version(env, monkeypatch, ver, ok):
    script(env.bin / "rsync", '#!/bin/sh\necho "rsync  version $FAKE_RSYNC_VER  protocol version 31"\n')
    monkeypatch.setenv("FAKE_RSYNC_VER", ver)
    got, text = C.check_rsync_version()
    assert got is ok and ver in text


def test_check_rsync_missing(env, monkeypatch):
    monkeypatch.setenv("PATH", str(env.bin))
    got, text = C.check_rsync_version()
    assert got is False and text


# ---- F1 records ----------------------------------------------------------
async def test_records_split_on_nul():
    out = [r async for r in Conn(local=True).records(r"printf 'a\nb\0c\td\0partial'")]
    assert out == ["a\nb", "c\td"]


# ---- F9 reverse DNS ------------------------------------------------------
async def test_scan_network_no_reverse_dns(monkeypatch):
    import socket
    calls = []
    monkeypatch.setattr(socket, "gethostbyaddr", lambda ip: calls.append(ip) or ("evil\x1b]0;x", [], []))
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: calls.append(a) or [])
    monkeypatch.setattr(C, "local_subnet", lambda: ("10.9.9.", {"10.9.9.1"}))

    async def fake_probe(ip, *a, **k):
        return "SSH-2.0-x" if ip == "10.9.9.5" else None
    monkeypatch.setattr(C, "probe_ssh", fake_probe)
    got = []
    n = await C.scan_network(lambda ip, name, b: got.append((ip, name, b)))
    assert n == 1 and got == [("10.9.9.5", "", "SSH-2.0-x")]
    assert calls == []


@pytest.mark.parametrize("user", ["$(id)", "`id`", "a;b", "a|b", "a'b"])
async def test_shell_metachar_user_rejected_by_conn(user):
    c = Conn(host="127.0.0.1", user=user, port=22)
    with pytest.raises(ConnError):
        c._validate()


# ---- liveness / keep-alive argv (fake ssh) --------------------------------
async def test_is_alive_uses_O_check_and_reflects_exit_code(env, monkeypatch):
    c = Conn(host="h", user="u")
    await c.connect()
    try:
        assert await c.is_alive()
        await c.ensure_alive()
        assert "check" in rec_argv(env)[-6:]
        monkeypatch.setenv("FAKE_SSH_EXIT", "255")
        assert not await c.is_alive()
        with pytest.raises(C.ConnLost):
            await c.ensure_alive()
    finally:
        await c.close()


async def test_is_alive_false_when_never_connected(env):
    assert not await Conn(host="h", user="u").is_alive()


async def test_control_persist_constant_and_extra_opts_before_target(env, monkeypatch):
    monkeypatch.setattr(Conn, "CONTROL_PERSIST", 7)
    c = Conn(host="h", user="u", extra_ssh_opts=["-i", "/k", "-o", "IdentitiesOnly=yes"])
    await c.connect()
    argv = rec_argv(env)
    assert "ControlPersist=7s" in argv
    assert "-i" in argv and argv.index("-i") < argv.index("--")
    assert "-i" in c._argv("true")
    r = c.rsync_argv("/x", "/d", excludes=[], ignore_existing=False, is_dir=False)
    assert "-i /k" in r[r.index("-e") + 1]
    await c.close()


async def test_keepalive_client_started_on_master_and_stopped_on_close(env):
    c = Conn(host="h", user="u")
    await c.connect()
    ka = None
    for _ in range(100):
        calls = [x.splitlines() for x in "\n".join(rec_argv(env)).split("--CALL--") if x.strip()]
        # the keep-alive client is the call ending in `cat`; other calls (e.g. a liveness check) may interleave
        ka = next((x for x in calls[1:] if x and x[-1] == "cat"), None)
        if ka:
            break
        await asyncio.sleep(0.05)
    assert ka, calls
    assert ka[-1] == "cat" and "BatchMode=yes" in ka and "ControlMaster=yes" not in ka
    assert "ControlPersist=60s" in calls[0]
    await c.close()
    assert c._keepalive is None
