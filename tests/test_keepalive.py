"""Keep-alive / liveness / reconnect against a real, bounded sshd on 127.0.0.1 (key auth)."""
from __future__ import annotations

import asyncio
import getpass
import os
import shutil
import signal
import socket
import subprocess
import tempfile
import time

import pytest

from linux_handoff import conn as C
from linux_handoff.conn import Conn, ConnError, ConnLost

from .helpers import run_guarded

SCRATCH = "/tmp/claude-1000/-home-joao-Work/39a9904e-0624-42f5-bd26-29f4ce9ceb43/scratchpad/fixKA"
pytestmark = pytest.mark.skipif(not os.path.exists("/usr/bin/sshd"), reason="needs sshd")


def alive_pid(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:   # zombie counts as gone
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


async def wait_gone(pid: int, secs: float = 8) -> bool:
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if not alive_pid(pid):
            return True
        await asyncio.sleep(0.1)
    return not alive_pid(pid)


@pytest.fixture
def sshd(monkeypatch):
    os.makedirs(SCRATCH, exist_ok=True)
    d = tempfile.mkdtemp(prefix="k-", dir=SCRATCH)
    home = os.path.join(d, "home")
    os.makedirs(os.path.join(home, ".ssh"))
    for n in ("hostkey", "userkey"):
        assert run_guarded(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", f"{d}/{n}"]).returncode == 0
    shutil.copy(f"{d}/userkey.pub", f"{d}/authorized_keys")
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    cfg = f"{d}/sshd_config"
    with open(cfg, "w") as f:
        f.write(f"Port {port}\nListenAddress 127.0.0.1\nHostKey {d}/hostkey\nPidFile {d}/pid\n"
                f"AuthorizedKeysFile {d}/authorized_keys\nStrictModes no\nUsePAM no\n"
                "PasswordAuthentication no\nPubkeyAuthentication yes\n")
    pub = open(f"{d}/hostkey.pub").read().split()
    with open(os.path.join(home, ".ssh", "known_hosts"), "w") as f:
        f.write(f"[127.0.0.1]:{port} {pub[0]} {pub[1]}\n")
    monkeypatch.setenv("HOME", home)
    log = open(f"{d}/sshd.log", "wb")
    p = subprocess.Popen(["timeout", "120", "/usr/bin/sshd", "-D", "-e", "-f", cfg],
                         stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    try:
        for _ in range(50):
            try:
                socket.create_connection(("127.0.0.1", port), 0.2).close()
                break
            except OSError:
                time.sleep(0.1)
        else:
            pytest.skip("sshd did not start: " + open(f"{d}/sshd.log").read()[-300:])
        yield type("S", (), dict(port=port, key=f"{d}/userkey", dir=d))
    finally:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        p.wait()
        log.close()
        shutil.rmtree(d, ignore_errors=True)


def mk(s, **kw):
    return Conn(host="127.0.0.1", user=getpass.getuser(), port=s.port,
                extra_ssh_opts=["-i", s.key, "-o", "IdentitiesOnly=yes"], **kw)


def master_pid(c) -> int:
    r = run_guarded(c._ssh_base() + ["-O", "check", "--", c.target], timeout=10)
    return int((r.stdout + r.stderr).split("pid=")[1].split(")")[0])


async def test_keepalive_prevents_master_idle_timeout(sshd, monkeypatch):
    monkeypatch.setattr(Conn, "CONTROL_PERSIST", 2)
    c = mk(sshd)
    await c.connect()
    try:
        mpid = master_pid(c)
        ka = c._keepalive.pid
        assert alive_pid(ka)
        await asyncio.sleep(5)           # > 2x ControlPersist with no other client
        assert await c.is_alive()
        rc, out = await c.run("echo hi")
        assert (rc, out.strip()) == (0, "hi")
    finally:
        await c.close()
    assert await wait_gone(ka) and await wait_gone(mpid)
    assert c not in C._LIVE


async def test_master_dies_without_keepalive_control(sshd, monkeypatch):
    """Control experiment: proves the test above is meaningful (idle master does vanish)."""
    monkeypatch.setattr(Conn, "CONTROL_PERSIST", 2)
    c = mk(sshd)
    await c.connect()
    try:
        c._stop_keepalive_sync()
        await asyncio.sleep(5)
        assert not await c.is_alive()
    finally:
        await c.close()


async def test_keepalive_dies_with_app_sigkill(sshd, monkeypatch):
    """Hard-killed app: keep-alive client must not linger forever (its stdin pipe closes)."""
    c = mk(sshd)
    await c.connect()
    try:
        ka = c._keepalive.pid
        os.kill(os.getpid(), 0)
        c._keepalive.stdin.close()   # what the kernel does to our pipe end on SIGKILL
        assert await wait_gone(ka)
    finally:
        await c.close()


async def test_is_alive_false_after_master_exit_and_ensure_alive_raises(sshd):
    c = mk(sshd)
    await c.connect()
    try:
        assert await c.is_alive()
        await c.ensure_alive()
        run_guarded(c._ssh_base() + ["-O", "exit", "--", c.target], timeout=10)
        assert not await c.is_alive()
        with pytest.raises(ConnLost):
            await c.ensure_alive()
        assert issubclass(ConnLost, ConnError)
    finally:
        await c.close()


async def test_reconnect_after_master_killed(sshd):
    c = mk(sshd)
    await c.connect()
    try:
        old_ka = c._keepalive.pid
        run_guarded(c._ssh_base() + ["-O", "exit", "--", c.target], timeout=10)
        assert not await c.is_alive()
        c.password = ""
        await c.reconnect()
        assert c.password == ""
        assert await c.is_alive()
        rc, out = await c.run("echo again")
        assert (rc, out.strip()) == (0, "again")
        assert c._keepalive.pid != old_ka and alive_pid(c._keepalive.pid)
        assert "StrictHostKeyChecking=yes" in c._ssh_base()
    finally:
        await c.close()


async def test_reconnect_failure_raises_and_blanks_password(sshd):
    c = mk(sshd)
    await c.connect()
    try:
        run_guarded(c._ssh_base() + ["-O", "exit", "--", c.target], timeout=10)
        c.extra_ssh_opts = ["-i", "/nonexistent", "-o", "IdentitiesOnly=yes"]
        with pytest.raises(ConnError):
            await c.reconnect("wrong")
        assert c.password == ""
    finally:
        await c.close()


async def test_local_conn_is_always_alive():
    c = Conn(local=True)
    assert await c.is_alive()
    await c.ensure_alive()
    await c.reconnect("x")   # no-op


async def test_cleanup_all_kills_keepalive(sshd):
    c = mk(sshd)
    await c.connect()
    ka, mp = c._keepalive.pid, master_pid(c)
    C._cleanup_all()
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline and (alive_pid(ka) or alive_pid(mp)):
        await asyncio.sleep(0.1)
    assert not alive_pid(ka) and not alive_pid(mp)


@pytest.mark.parametrize("bad", [["-i\nx"], [5], "notalist"])
async def test_extra_ssh_opts_validated(bad):
    with pytest.raises(ConnError):
        await Conn(host="h", user="u", extra_ssh_opts=bad).connect()
