"""Round 2 items 3-9 for conn/sanitize/inventory/__init__."""
import os
import select
import signal
import subprocess
import sys
import tempfile
import textwrap
import time

import pytest

import artix_migrate as A
from artix_migrate import conn as C
from artix_migrate import inventory as I
from artix_migrate.conn import Conn, ConnError
from artix_migrate.sanitize import clean, safe_host, safe_name, safe_pkg
from .test_conn import FAKE_KEYGEN, FAKE_KEYSCAN, env, keytools, script  # noqa: F401


# ---- item 8 ---------------------------------------------------------------
def test_secure_modes_flag():
    c = Conn(host="h", user="u")
    kw = dict(excludes=[], ignore_existing=False, is_dir=True)
    a = c.rsync_argv("/x", "/d", **kw)
    assert "--chmod=ugo-s" in a and not any("Dgo-rwx" in x for x in a)
    b = c.rsync_argv("/x", "/d", secure_modes=True, **kw)
    assert "--chmod=ugo-s,Dgo-rwx,Fgo-rwx" in b and "--chmod=ugo-s" not in b


# ---- item 4 ---------------------------------------------------------------
def test_ssh_base_ignores_user_config_and_pins_known_hosts(env):
    c = Conn(host="h", user="u")
    b = c._ssh_base()
    assert b[b.index("-F") + 1] == "/dev/null"
    assert f"UserKnownHostsFile={C.known_hosts_path()}" in b
    assert "ProxyCommand=none" in b and "ProxyJump=none" in b
    assert C.known_hosts_path() == os.path.join(str(env.home), ".ssh", "known_hosts")


async def test_hostkey_changed_raises(keytools):
    os.makedirs(keytools.home / ".ssh")
    (keytools.home / ".ssh" / "known_hosts").write_text("example.org ssh-ed25519 AAAAOLDKEY\n")
    kg = keytools.bin / "ssh-keygen"
    script(kg, FAKE_KEYGEN.replace('echo found; exit 0',
                                   'grep -F -- "$2" "$4"; exit 0'))
    with pytest.raises(ConnError, match="CHANGED"):
        await Conn(host="example.org").hostkey_status()


async def test_hostkey_same_key_known(keytools):
    os.makedirs(keytools.home / ".ssh")
    (keytools.home / ".ssh" / "known_hosts").write_text("example.org ssh-ed25519 AAAAed\n")
    script(keytools.bin / "ssh-keygen", FAKE_KEYGEN.replace('echo found; exit 0',
                                                            'grep -F -- "$2" "$4"; exit 0'))
    fp, known = await Conn(host="example.org").hostkey_status()
    assert known is True


# ---- item 3 ---------------------------------------------------------------
@pytest.fixture
def shortdir(monkeypatch):
    import shutil
    d = tempfile.mkdtemp(prefix="x", dir="/tmp")
    yield d
    shutil.rmtree(d, ignore_errors=True)


def test_tmpdir_prefers_xdg_runtime_dir(shortdir, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", shortdir)
    d = C.make_conn_tmpdir()
    assert os.path.dirname(d) == shortdir and oct(os.stat(d).st_mode & 0o777) == "0o700"


def test_tmpdir_falls_back_when_xdg_unwritable(shortdir, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", shortdir + "/nonexistent")
    monkeypatch.setattr(tempfile, "tempdir", shortdir)
    d = C.make_conn_tmpdir()
    assert os.path.dirname(d) == shortdir


def test_tmpdir_long_path_uses_short_base(tmp_path, monkeypatch):
    long = tmp_path / ("x" * 100)
    long.mkdir()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(long))
    monkeypatch.setattr(tempfile, "tempdir", str(long))
    d = C.make_conn_tmpdir()
    try:
        assert len(os.path.join(d, "cm")) + 17 <= 104
        assert d.startswith("/tmp/am-")
    finally:
        os.rmdir(d)


SIG_SCRIPT = textwrap.dedent("""
    import os, sys, time
    import artix_migrate as A
    from artix_migrate import conn as C
    c = C.Conn(host="h")
    c._dir = C.make_conn_tmpdir()
    open(os.path.join(c._dir, "pw"), "w").write("secret")
    C._LIVE.add(c)
    A.install_signal_handlers()
    print(c._dir, flush=True)
    time.sleep(30)
""")


@pytest.mark.parametrize("sig,code", [(signal.SIGTERM, 143), (signal.SIGHUP, 129)])
def test_signal_cleans_tempdir(tmp_path, sig, code):
    env_ = dict(os.environ, XDG_RUNTIME_DIR=str(tmp_path), PYTHONPATH=os.pathsep.join(sys.path))
    env_["PATH"] = str(tmp_path) + os.pathsep + env_["PATH"]
    p = subprocess.Popen([sys.executable, "-c", SIG_SCRIPT], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                         stdin=subprocess.DEVNULL, env=env_, text=True, start_new_session=True)
    try:
        ready, _, _ = select.select([p.stdout], [], [], 15)     # never block forever on readline()
        assert ready, "child did not report its temp dir within 15s"
        d = p.stdout.readline().strip()
        assert os.path.isdir(d)
        p.send_signal(sig)
        assert p.wait(10) == code
        assert not os.path.exists(d)
    finally:
        try:
            os.killpg(p.pid, signal.SIGKILL)       # never leave the child (or its children) behind
        except (ProcessLookupError, PermissionError):
            pass
        p.wait()
        p.stdout.close()


# ---- item 5 ---------------------------------------------------------------
@pytest.mark.parametrize("n", ["git\n", "..", ".x", "+x", "_x", "a b", ""])
def test_pkg_rejects_more(n):
    assert not safe_pkg(n)


@pytest.mark.parametrize("n", ["@x", "0ad", "g++", "lib32-a.b"])
def test_pkg_accepts_more(n):
    assert safe_pkg(n)


@pytest.mark.parametrize("h", ["h\n", "a:b", "a:22", "[::1", "::1]", "[a]b", "[]", "x[::1]"])
def test_host_rejects_more(h):
    assert not safe_host(h)


@pytest.mark.parametrize("h", ["[::1]", "[fe80::1]", "example.org", "10.0.0.1"])
def test_host_accepts_more(h):
    assert safe_host(h)


async def test_user_with_colon_rejected():
    with pytest.raises(ConnError):
        Conn(host="h", user="a:b")._validate()


def test_parse_repo_line_strict_ints():
    assert I.parse_repo_line("/r\t1\t2\t3\t4") is not None
    for bad in ("1_0", " +1", "+1", "١", "²", "1 "):
        assert I.parse_repo_line(f"/r\t{bad}\t0\t0\t0") is None, bad


# ---- item 6 ---------------------------------------------------------------
BIDI = [chr(c) for c in (*range(0x202A, 0x202F), *range(0x2066, 0x206A), 0x200E, 0x200F, 0x061C, 0x2028, 0x2029)]


@pytest.mark.parametrize("ch", BIDI)
def test_bidi_cleaned_and_rejected(ch):
    assert ch not in clean(f"a{ch}b")
    assert not safe_name(f"a{ch}b")


# ---- item 9 ---------------------------------------------------------------
def test_staging_absolute(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    p = A.build_parser()
    assert p.parse_args([]).staging == str(tmp_path / "old-laptop")
    assert p.parse_args(["--staging", "rel/x"]).staging == str(tmp_path / "rel" / "x")


@pytest.mark.parametrize("v", ["host:dir", "user@host:/x", "h:"])
def test_staging_rejects_remote_like(v):
    with pytest.raises(SystemExit):
        A.build_parser().parse_args(["--staging", v])


def test_staging_colon_after_slash_ok(tmp_path):
    assert A.build_parser().parse_args(["--staging", f"{tmp_path}/a:b"]).staging.endswith("/a:b")
