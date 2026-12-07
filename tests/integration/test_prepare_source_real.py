"""prepare-source.sh with a REAL sshd, used through the tool's own connection code.

Creates a user and starts a server, so it only runs as root in a throwaway container:
LINUX_HANDOFF_PREPARE=1 (set by the distro-matrix workflow and scripts/run_unit_in_container.sh).
"""
import os
import pty
import pwd
import select
import shutil
import signal
import socket
import subprocess
import time
from pathlib import Path

import pytest

import linux_handoff
from linux_handoff.conn import Conn, ConnError

pytestmark = pytest.mark.skipif(
    os.environ.get("LINUX_HANDOFF_PREPARE") != "1" or os.geteuid() != 0,
    reason="needs a throwaway container: root and LINUX_HANDOFF_PREPARE=1")

SCRIPT = Path(linux_handoff.__file__).with_name("prepare-source.sh")
USER, PASSWORD, PORT = "handofftest", "Corr3ct-horse-battery", 2222


def listening() -> bool:
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", PORT)) == 0


def our_processes() -> list[str]:
    """Live processes of the test user. Zombies are already dead; containers may have no init to reap them."""
    uid = str(pwd.getpwnam(USER).pw_uid)
    found = []
    for d in Path("/proc").iterdir():
        try:
            if not d.name.isdigit():
                continue
            status = (d / "status").read_text()
            if f"\nUid:\t{uid}\t" in status and "\nState:\tZ" not in status:
                found.append(status.split("\n", 1)[0] + " " + (d / "cmdline").read_bytes().replace(b"\0", b" ").decode())
        except OSError:
            pass
    return found


def locked(name: str) -> bool:
    for line in Path("/etc/shadow").read_text().splitlines():
        field = line.split(":")
        if field[0] == name:
            return field[1].startswith(("!", "*")) or not field[1]
    return True


def set_password(name: str) -> None:
    """Some images (Void) have a chpasswd that exits 0 and stores nothing; check, then hash directly."""
    line = f"{name}:{PASSWORD}\n"
    subprocess.run(["chpasswd"], input=line, text=True, check=True)
    if locked(name):
        subprocess.run(["chpasswd", "-c", "SHA512"], input=line, text=True, check=True)
    assert not locked(name), f"could not set a password for {name} in this image"


@pytest.fixture(scope="module")
def user():
    try:
        pwd.getpwnam(USER)
    except KeyError:
        if shutil.which("useradd"):
            subprocess.run(["useradd", "-m", "-s", "/bin/sh", USER], check=True)
        else:
            subprocess.run(["adduser", "-D", "-s", "/bin/sh", USER], check=True)
    set_password(USER)
    home = Path(pwd.getpwnam(USER).pw_dir)
    (home / "hello.txt").write_text("from the old laptop\n")
    shutil.chown(home / "hello.txt", USER)
    return home


@pytest.fixture
def server(user, tmp_path):
    log = tmp_path / "server.log"
    with open(log, "w") as out:
        p = subprocess.Popen(["sh", str(SCRIPT), "--user", USER, "--port", str(PORT)], stdin=subprocess.PIPE,
                             stdout=out, stderr=subprocess.STDOUT, text=True, start_new_session=True)
        p.stdin.write("y\ny\ny\n")
        p.stdin.close()
        end = time.time() + 30
        while "Press Ctrl-C" not in log.read_text():
            assert p.poll() is None and time.time() < end, log.read_text()
            time.sleep(0.2)
        yield p, log
        if p.poll() is None:
            os.killpg(p.pid, signal.SIGTERM)
            p.wait(timeout=20)


async def connect(user: str, password: str) -> tuple[Conn, str]:
    conn = Conn("127.0.0.1", user, PORT, password)
    fingerprint, _known = await conn.hostkey_status()
    await conn.trust_hostkey()
    await conn.connect()
    return conn, fingerprint


async def test_login_copy_and_clean_stop(server, tmp_path):
    p, log = server
    conn, fingerprint = await connect(USER, PASSWORD)
    try:
        assert fingerprint in log.read_text(), "the script and the tool must show the same fingerprint"
        rc, out = await conn.run("cat hello.txt")
        assert (rc, out.strip()) == (0, "from the old laptop"), log.read_text()
        dest = tmp_path / "copied"
        argv = conn.rsync_argv(f"/home/{USER}/hello.txt", str(dest), excludes=[], ignore_existing=False, is_dir=False)
        r = subprocess.run(argv, capture_output=True, text=True, timeout=60)
        assert r.returncode == 0 and dest.read_text() == "from the old laptop\n", r.stderr
        # stopping must end the open session too, not just the listener
        os.killpg(p.pid, signal.SIGINT)
        p.wait(timeout=20)
        time.sleep(1)
        assert not listening()
        assert not our_processes()
        assert "Temporary SSH server stopped" in log.read_text()
    finally:
        await conn.close()


@pytest.mark.parametrize("user_name,password", [(USER, "wrong"), ("root", PASSWORD)])
async def test_bad_logins_are_refused(server, user_name, password):
    if user_name == "root":
        set_password("root")
    with pytest.raises(ConnError):
        await connect(user_name, password)


@pytest.mark.skipif(not shutil.which("sudo"), reason="sudo not installed")
def test_normal_user_goes_through_sudo_and_ctrl_c_stops_everything(user, tmp_path):
    """What a person does: run it as themselves in a terminal, then press Ctrl-C."""
    rule = Path("/etc/sudoers.d/handofftest")
    rule.write_text(f"{USER} ALL=(ALL) NOPASSWD: ALL\n")
    rule.chmod(0o440)
    script = user / "prepare-source.sh"
    shutil.copy(SCRIPT, script)
    shutil.chown(script, USER)
    who = pwd.getpwnam(USER)
    pid, fd = pty.fork()
    if pid == 0:
        os.initgroups(USER, who.pw_gid)
        os.setgid(who.pw_gid)
        os.setuid(who.pw_uid)
        os.chdir(who.pw_dir)
        os.execvp("sh", ["sh", str(script), "--port", str(PORT)])
    seen = b""

    def read_until(needle: bytes) -> None:
        nonlocal seen
        end = time.time() + 40
        while needle not in seen:
            assert time.time() < end, seen.decode(errors="replace")
            if select.select([fd], [], [], 0.5)[0]:
                try:
                    chunk = os.read(fd, 4096)
                except OSError:
                    chunk = b""
                assert chunk, seen.decode(errors="replace")
                seen += chunk

    try:
        read_until(b"Start the temporary SSH server?")
        os.write(fd, b"y\n")
        read_until(b"Press Ctrl-C")
        assert listening()
        assert f"user:     {USER}".encode() in seen
        os.write(fd, b"\x03")
        read_until(b"Temporary SSH server stopped")
        time.sleep(2)
        assert not listening()
    finally:
        os.close(fd)
        os.waitpid(pid, 0)
        rule.unlink()
