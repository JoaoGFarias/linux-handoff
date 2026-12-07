"""SSH plumbing: one multiplexed connection, reused by every command and rsync.

The password (if any) is only used once to open an SSH ControlMaster. It reaches
SSH_ASKPASS through a 0600 file inside a 0700 temp dir that is deleted right after
connect (never argv, never an env var the daemonized ssh would inherit); everything
after that rides on the control socket, so no further prompts.

Host keys are checked strictly: the UI calls `hostkey_status()` / `trust_hostkey()`.

`Conn(local=True)` is a demo mode that treats this machine as the "old laptop".
"""
from __future__ import annotations

import asyncio
import atexit
import base64
import hashlib
import hmac
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import tempfile
from dataclasses import dataclass, field
from typing import AsyncIterator

from .sanitize import clean, safe_host, safe_user


class ConnError(Exception):
    pass


class ConnLost(ConnError):
    """The multiplexed SSH master is gone (idle timeout, network drop, remote reboot)."""


def escape_rsync_remote_path(p: str) -> str:
    """Remote rsync expands * ? [ even with -s; backslash-escape them (and the backslash)."""
    return re.sub(r"([\\*?\[])", r"\\\1", p)


MAX_RUN_BYTES = 8 * 1024 * 1024
MAX_RECORD_BYTES = 64 * 1024
RC_TRUNCATED = 125
_LIVE: set["Conn"] = set()
_KEY_PREF = ("ssh-ed25519", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521", "ssh-rsa")


def _kill_group(proc) -> None:
    """SIGKILL the child's whole process group (it was started with start_new_session).

    Killing only the direct child (`bash -c "a | b"`, or ssh) leaves grandchildren alive holding the
    stdout pipe; asyncio's proc.wait() then never returns (it waits for the pipes to close), so a
    hostile/huge output would hang the app. Safe to call after the child exited."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass


async def _reap(proc) -> None:
    """Kill the child's group, drain what is left on its stdout, then wait.

    Needed because after we stop reading, asyncio's StreamReader leaves the pipe *paused* once its
    buffer is full; the transport then never sees EOF and proc.wait() hangs forever even though the
    child is dead (flooding output + timeout/truncation). Draining unpauses it."""
    _kill_group(proc)
    if proc.stdout is not None:
        try:
            async def drain():
                while await proc.stdout.read(65536):
                    pass
            await asyncio.wait_for(drain(), 5)
        except Exception:  # noqa: BLE001 - best effort; wait() below is still bounded
            pass
    try:
        await asyncio.wait_for(proc.wait(), 5)
    except asyncio.TimeoutError:
        pass


def _has_ctrl(s: str) -> bool:
    return any(ord(c) < 32 or ord(c) == 127 or 0x80 <= ord(c) <= 0x9f for c in s)


def known_hosts_path() -> str:
    """The known_hosts file used by hostkey_status/trust_hostkey AND every ssh/rsync we spawn."""
    return os.path.join(os.path.expanduser("~"), ".ssh", "known_hosts")


_SOCK_BUDGET = 100 - len("/cm") - 17  # sun_path is 108; ssh appends .XXXXXXXXXXXXXXXX while binding


def make_conn_tmpdir() -> str:
    """0700 temp dir for the control socket / askpass: $XDG_RUNTIME_DIR when usable, else the
    default temp dir; a short /tmp/am-* base if the socket path would be too long."""
    base = os.environ.get("XDG_RUNTIME_DIR")
    if base and not (os.path.isdir(base) and os.access(base, os.W_OK | os.X_OK)):
        base = None
    if base and len(base) + len("/linux-handoff-XXXXXXXX") > _SOCK_BUDGET:
        base = None
    d = ""
    try:
        d = tempfile.mkdtemp(prefix="linux-handoff-", dir=base)
    except OSError:
        pass
    if not d or len(d) > _SOCK_BUDGET:
        if d:
            os.rmdir(d)
        d = tempfile.mkdtemp(prefix="am-", dir="/tmp")
    return d


@dataclass(eq=False)
class Conn:
    host: str = ""
    user: str = ""
    port: int = 22
    password: str = field(default="", repr=False)
    local: bool = False
    extra_ssh_opts: list[str] = field(default_factory=list)
    _dir: str = field(default="", init=False)
    _hostkey: str = field(default="", init=False, repr=False)
    _keepalive: "subprocess.Popen | None" = field(default=None, init=False, repr=False)

    # Master lingers this many seconds after its last client exits. The app holds a keep-alive
    # client for as long as it runs, so this only matters after the app dies.
    CONTROL_PERSIST = 60

    # ---- validation ------------------------------------------------------
    def _validate(self) -> None:
        if self.local:
            return
        o = self.extra_ssh_opts
        if not isinstance(o, list) or not all(isinstance(a, str) and a and not _has_ctrl(a) for a in o):
            raise ConnError("invalid extra ssh options")
        if not safe_host(self.host):
            raise ConnError("invalid host name")
        u = self.user
        if u and not safe_user(u):
            raise ConnError("invalid user name")
        if not isinstance(self.port, int) or not 0 < self.port < 65536:
            raise ConnError("invalid port")

    # ---- lifecycle -------------------------------------------------------
    @property
    def sock(self) -> str:
        return os.path.join(self._dir, "cm")

    def _ssh_base(self) -> list[str]:
        return [
            "ssh", "-F", "/dev/null", "-p", str(self.port),
            "-o", f"UserKnownHostsFile={known_hosts_path()}",
            "-o", "ProxyCommand=none", "-o", "ProxyJump=none",
            "-o", f"ControlPath={self.sock}",
            "-o", "StrictHostKeyChecking=yes",
            "-o", "ForwardAgent=no", "-o", "ForwardX11=no", "-o", "ClearAllForwardings=yes",
            "-o", "ServerAliveInterval=15",
            *self.extra_ssh_opts,
        ]

    @property
    def target(self) -> str:
        return f"{self.user}@{self.host}" if self.user else self.host

    async def connect(self) -> None:
        if self.local:
            return
        self._validate()
        self._dir = make_conn_tmpdir()
        try:
            await self._connect()
        except BaseException:
            self._wipe()
            self.password = ""
            raise

    async def _connect(self) -> None:
        os.chmod(self._dir, 0o700)
        env = dict(os.environ)
        env.pop("MIGRATE_PW", None)
        cmd = self._ssh_base() + [
            "-o", "ControlMaster=yes", "-o", f"ControlPersist={int(self.CONTROL_PERSIST)}s",
            "-o", "ConnectTimeout=8", "-N", "-f",
        ]
        if self.password:
            secret = os.path.join(self._dir, "pw")
            fd = os.open(secret, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(self.password + "\n")
            askpass = os.path.join(self._dir, "askpass.sh")
            fd = os.open(askpass, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o700)
            with os.fdopen(fd, "w") as f:
                f.write(f"#!/bin/sh\ncat {shlex.quote(secret)}\n")
            os.chmod(askpass, stat.S_IRWXU)
            env.update(SSH_ASKPASS=askpass, SSH_ASKPASS_REQUIRE="force",
                       DISPLAY=env.get("DISPLAY", ":0"))
            cmd += ["-o", "BatchMode=no", "-o", "NumberOfPasswordPrompts=1",
                    "-o", "PreferredAuthentications=password,keyboard-interactive"]
        else:
            cmd += ["-o", "BatchMode=yes"]
        cmd += ["--", self.target]
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env)
        _, err = await proc.communicate()
        had_password = bool(self.password)
        self.password = ""
        for n in ("pw", "askpass.sh"):
            try:
                os.unlink(os.path.join(self._dir, n))
            except OSError:
                pass
        if proc.returncode != 0:
            msg = err.decode(errors="replace").strip().splitlines()
            last = clean(msg[-1]) if msg else "connection failed"
            if "Permission denied" in last and not had_password:
                last += "  (no key accepted. Enter the password)"
            raise ConnError(last)
        _LIVE.add(self)
        self._start_keepalive()

    # ---- keep-alive / liveness / reconnect --------------------------------
    def _start_keepalive(self) -> None:
        """One long-lived client on the master so it never idles out while the app runs.
        Its stdin is a pipe we hold: if we die (even SIGKILL) the remote `cat` sees EOF and exits."""
        self._stop_keepalive_sync()
        try:
            self._keepalive = subprocess.Popen(
                self._ssh_base() + ["-o", "BatchMode=yes", "--", self.target, "cat"],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True)
        except OSError:
            self._keepalive = None

    def _stop_keepalive_sync(self) -> None:
        p, self._keepalive = self._keepalive, None
        if p is None:
            return
        try:
            if p.stdin:
                p.stdin.close()
        except OSError:
            pass
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            p.wait(timeout=5)
        except Exception:
            pass

    async def is_alive(self) -> bool:
        if self.local:
            return True
        if not self._dir:
            return False
        try:
            p = await asyncio.create_subprocess_exec(
                *self._ssh_base(), "-O", "check", "--", self.target,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        except OSError:
            return False
        try:
            return await asyncio.wait_for(p.wait(), 5) == 0
        except asyncio.TimeoutError:
            p.kill()
            await p.wait()
            return False

    async def ensure_alive(self) -> None:
        if not await self.is_alive():
            raise ConnLost("connection to the old laptop was lost")

    async def reconnect(self, password: str = "") -> None:
        """Re-open the master (host key already trusted; strict checking stays on)."""
        if self.local:
            return
        self._validate()
        self._stop_keepalive_sync()
        if not self._dir:
            self._dir = make_conn_tmpdir()
        else:
            try:
                os.unlink(self.sock)     # stale socket would make ssh skip becoming the master
            except OSError:
                pass
        self.password = password
        try:
            await self._connect()
        except BaseException:
            self.password = ""
            raise

    def _wipe(self) -> None:
        if self._dir:
            shutil.rmtree(self._dir, ignore_errors=True)
        self._dir = ""
        _LIVE.discard(self)

    def _close_sync(self) -> None:
        if self.local or not self._dir:
            return
        self._stop_keepalive_sync()
        try:
            subprocess.run(self._ssh_base() + ["-O", "exit", "--", self.target],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=5)
        except Exception:
            pass
        self._wipe()

    async def close(self) -> None:
        if self.local or not self._dir:
            return
        self._stop_keepalive_sync()
        proc = await asyncio.create_subprocess_exec(
            *self._ssh_base(), "-O", "exit", "--", self.target,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        await proc.wait()
        self._wipe()

    # ---- host key (strict checking; the UI asks the user, then trusts) ----
    @property
    def _known_name(self) -> str:
        return self.host if self.port == 22 else f"[{self.host}]:{self.port}"

    async def _exec(self, *argv: str, stdin: bytes | None = None, timeout: float = 15) -> tuple[int, str]:
        try:
            p = await asyncio.create_subprocess_exec(
                *argv, stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            out, _ = await asyncio.wait_for(p.communicate(stdin), timeout)
        except FileNotFoundError:
            raise ConnError(f"{argv[0]} not found")
        except asyncio.TimeoutError:
            p.kill()
            raise ConnError("timed out")
        return p.returncode or 0, out.decode(errors="replace")

    async def hostkey_status(self) -> tuple[str, bool]:
        """(fingerprint like 'SHA256:... (ED25519)', already in known_hosts)."""
        self._validate()
        rc, out = await self._exec("ssh-keyscan", "-p", str(self.port), "-T", "5", self.host)
        keys = []
        for ln in out.splitlines():
            f = ln.split()
            if len(f) >= 3 and not ln.startswith("#") and not _has_ctrl(ln):
                keys.append(f)
        if not keys:
            raise ConnError("no host key received (host unreachable or not running SSH?)")
        keys.sort(key=lambda f: _KEY_PREF.index(f[1]) if f[1] in _KEY_PREF else len(_KEY_PREF))
        k = keys[0]
        self._hostkey = f"{k[1]} {k[2]}"
        rc, kg = await self._exec("ssh-keygen", "-lf", "-", stdin=(" ".join(k[:3]) + "\n").encode())
        t = kg.split()
        if rc != 0 or len(t) < 2:
            raise ConnError("could not fingerprint host key")
        fp = clean(f"{t[1]} {t[-1]}")
        rc, found = await self._exec("ssh-keygen", "-F", self._known_name, "-f", known_hosts_path())
        if rc != 0:
            return fp, False
        scanned = {(f[1], f[2]) for f in keys}
        stypes = {t for t, _ in scanned}
        known = []
        for ln in found.splitlines():
            f = ln.split()
            if f and not ln.startswith("#") and len(f) >= 3:
                known.append((f[-2], f[-1]))
        if known and not (set(known) & scanned) and any(t in stypes for t, _ in known):
            raise ConnError("host key CHANGED since you last trusted it (possible MITM). "
                            "Refusing to connect; check with the owner of the machine.")
        return fp, True

    async def trust_hostkey(self) -> None:
        """Append the key shown by hostkey_status() to ~/.ssh/known_hosts (hashed)."""
        self._validate()
        if not self._hostkey:
            await self.hostkey_status()
        salt = os.urandom(20)
        mac = hmac.new(salt, self._known_name.encode(), hashlib.sha1).digest()
        line = f"|1|{base64.b64encode(salt).decode()}|{base64.b64encode(mac).decode()} {self._hostkey}\n"
        path = known_hosts_path()
        d = os.path.dirname(path)
        if not os.path.isdir(d):
            os.makedirs(d, mode=0o700)
            os.chmod(d, 0o700)
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "r+") as f:
            if os.path.getsize(path):
                f.seek(os.path.getsize(path) - 1)
                if f.read(1) != "\n":
                    f.write("\n")
            f.write(line)

    # ---- commands --------------------------------------------------------
    def _argv(self, cmd: str) -> list[str]:
        if self.local:
            return ["bash", "-c", cmd]
        self._validate()
        return self._ssh_base() + ["-o", "BatchMode=yes", "--", self.target, cmd]

    async def run(self, cmd: str, timeout: float = 120) -> tuple[int, str]:
        """Run cmd; stdout is capped at MAX_RUN_BYTES (rc RC_TRUNCATED, output truncated)."""
        proc = await asyncio.create_subprocess_exec(
            *self._argv(cmd), stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True)
        assert proc.stdout
        chunks: list[bytes] = []
        total = 0

        async def pump() -> bool:
            nonlocal total
            while chunk := await proc.stdout.read(65536):
                room = MAX_RUN_BYTES - total
                chunks.append(chunk[:room])
                total += len(chunks[-1])
                if len(chunk) > room:
                    return True
            return False

        try:
            truncated = await asyncio.wait_for(pump(), timeout)
        except asyncio.TimeoutError:
            await _reap(proc)
            return 124, ""
        if truncated:
            await _reap(proc)
        else:
            await proc.wait()
        out = b"".join(chunks).decode(errors="replace")
        return (RC_TRUNCATED if truncated else (proc.returncode or 0)), out

    async def lines(self, cmd: str) -> AsyncIterator[str]:
        proc = await asyncio.create_subprocess_exec(
            *self._argv(cmd), stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True)
        assert proc.stdout
        try:
            async for raw in proc.stdout:
                yield raw.decode(errors="replace").rstrip("\n")
        finally:
            await _reap(proc)

    async def records(self, cmd: str) -> AsyncIterator[str]:
        """NUL-delimited records (a trailing unterminated fragment is dropped)."""
        proc = await asyncio.create_subprocess_exec(
            *self._argv(cmd), stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True)
        assert proc.stdout
        buf = bytearray()
        try:
            while chunk := await proc.stdout.read(65536):
                if b"\0" not in chunk:
                    buf += chunk
                else:
                    parts = chunk.split(b"\0")
                    parts[0] = bytes(buf) + parts[0]
                    buf = bytearray(parts.pop())
                    for rec in parts:
                        if len(rec) > MAX_RECORD_BYTES:
                            return
                        yield rec.decode(errors="replace")
                if len(buf) > MAX_RECORD_BYTES:
                    return  # no legitimate name is this long: hostile/garbled stream, stop reading
        finally:
            await _reap(proc)

    # ---- rsync -----------------------------------------------------------
    def rsync_argv(self, remote_path: str, dest: str, *, excludes: list[str],
                   ignore_existing: bool, is_dir: bool, dry_run: bool = False,
                   secure_modes: bool = False) -> list[str]:
        if _has_ctrl(remote_path):
            raise ConnError("refusing path with control characters")
        argv = ["rsync", "-aHAXs", "--partial", "--no-inc-recursive", "--safe-links",
                "--no-specials", "--no-devices",
                "--chmod=ugo-s,Dgo-rwx,Fgo-rwx" if secure_modes else "--chmod=ugo-s",
                "--info=progress2,name1", "--out-format=%n"]
        if dry_run:
            argv.append("-n")
        if ignore_existing:
            argv.append("--ignore-existing")
        for e in excludes:
            argv += ["--exclude", e]
        if not self.local:
            self._validate()
            argv += ["-e", shlex.join(self._ssh_base() + ["-o", "BatchMode=yes"])]
            src = f"{self.target}:{escape_rsync_remote_path(remote_path)}"
        else:
            src = remote_path
        if is_dir:
            src = src.rstrip("/") + "/"
            dest = dest.rstrip("/") + "/"
        return argv + ["--", src, dest]


def check_rsync_version() -> tuple[bool, str]:
    """rsync >= 3.2.5 is required (safe handling of -s / --safe-links)."""
    try:
        out = subprocess.run(["rsync", "--version"], capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return False, "rsync not found"
    m = re.search(r"version\s+(\d+)\.(\d+)\.(\d+)", out)
    if not m:
        return False, "could not determine rsync version"
    v = tuple(map(int, m.groups()))
    txt = ".".join(map(str, v))
    if v < (3, 2, 5):
        return False, f"rsync {txt} is too old (need >= 3.2.5)"
    return True, f"rsync {txt}"


def _cleanup_all() -> None:
    for c in list(_LIVE):
        c._close_sync()


atexit.register(_cleanup_all)
_ATEXIT_REGISTERED = True


# ---- network discovery ---------------------------------------------------
def local_subnet() -> tuple[str, set[str]] | None:
    """(/24 prefix like '192.168.1.', own addresses) from the default route."""
    import subprocess
    try:
        out = subprocess.run(["ip", "-4", "-o", "addr", "show", "scope", "global"],
                             capture_output=True, text=True, timeout=3).stdout
    except Exception:
        return None
    own = set(re.findall(r"inet (\d+\.\d+\.\d+\.\d+)/", out))
    for ip in own:
        if not ip.startswith(("172.17.", "172.18.")):  # skip docker bridges
            return ip.rsplit(".", 1)[0] + ".", own
    return None


async def probe_ssh(ip: str, port: int = 22, timeout: float = 0.6) -> str | None:
    try:
        r, w = await asyncio.wait_for(asyncio.open_connection(ip, port), timeout)
    except Exception:
        return None
    banner = ""
    try:
        banner = (await asyncio.wait_for(r.readline(), 1.0)).decode(errors="replace").strip()
    except Exception:
        pass
    w.close()
    return banner or "ssh"


async def scan_network(on_found) -> int:
    sub = local_subnet()
    if not sub:
        return 0
    prefix, own = sub
    sem = asyncio.Semaphore(128)
    found = 0

    async def one(ip: str):
        nonlocal found
        async with sem:
            b = await probe_ssh(ip)
        if b:
            found += 1
            on_found(ip, "", b)  # no reverse DNS: the answer is attacker-controlled

    await asyncio.gather(*(one(f"{prefix}{i}") for i in range(1, 255) if f"{prefix}{i}" not in own))
    return found
