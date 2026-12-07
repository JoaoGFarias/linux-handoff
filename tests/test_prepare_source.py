"""prepare-source.sh against a PATH of fakes: nothing on this machine is changed.

The real-sshd behaviour is covered in containers by scripts/test_prepare_source.sh.
"""
import os
import shutil
import signal
import socket
import subprocess
import time
from pathlib import Path

import pytest

import linux_handoff
from linux_handoff import source_setup

SCRIPT = Path(linux_handoff.__file__).with_name("prepare-source.sh")
REAL = ("sh", "sed", "awk", "grep", "cat", "mkdir", "sleep", "tr", "cut", "head", "rm", "ssh-keygen")


class Box:
    def __init__(self, root: Path):
        self.root, self.bin, self.sshdir = root, root / "bin", root / "etcssh"
        self.log = root / "calls.log"
        self.bin.mkdir()
        self.sshdir.mkdir()
        self.log.write_text("")
        for t in REAL:
            os.symlink(shutil.which(t), self.bin / t)
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f",
                        str(self.sshdir / "ssh_host_ed25519_key")], check=True)
        self.fake("id", 'case "$*" in -u) echo "${FAKE_UID:-0}";; -un) echo alice;; '
                        'alice|"-u alice") echo 1000;; root) echo 0;; *) exit 1;; esac')
        self.fake("sshd", 'case " $* " in *" -t "*) exit 0;; esac\necho $$ > "$BOX/sshd.pid"; exec sleep 60')
        self.fake("rsync", "exit 0")

    def fake(self, name: str, body: str = "exit 0") -> None:
        p = self.bin / name
        p.unlink(missing_ok=True)
        p.write_text(f'#!/bin/sh\necho "{name} $*" >> "$BOX/calls.log"\n{body}\n')
        p.chmod(0o755)

    def env(self, **kw):
        return {"PATH": str(self.bin), "BOX": str(self.root), "LINUX_HANDOFF_SSH_DIR": str(self.sshdir),
                "LINUX_HANDOFF_SBIN": "", **kw}

    def calls(self, name: str) -> list[str]:
        return [ln for ln in self.log.read_text().splitlines() if ln.split(" ")[0] == name]

    def run(self, *args, answers="", **env):
        return subprocess.run(["sh", str(SCRIPT), *args], input=answers, capture_output=True, text=True,
                              env=self.env(**env), timeout=30)

    def server(self) -> str:
        found = [c for c in self.calls("sshd") if " -D " in c]
        return found[0] if found else ""


@pytest.fixture
def box(tmp_path):
    return Box(tmp_path)


def free_port() -> str:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return str(s.getsockname()[1])


def start(box, *args, answers="y\n", **env):
    """Run until the fake sshd is up, then return the live process."""
    p = subprocess.Popen(["sh", str(SCRIPT), *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True, env=box.env(**env), start_new_session=True)
    p.stdin.write(answers)
    p.stdin.close()
    p.stdin = None
    end = time.time() + 15
    while not (box.root / "sshd.pid").exists():
        assert p.poll() is None, p.stdout.read()
        assert time.time() < end, "sshd never started"
        time.sleep(0.05)
    time.sleep(1.3)  # past the "did it stay up" check
    return p


def alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def stop(p, sig=signal.SIGINT) -> str:
    os.killpg(p.pid, sig)
    return p.communicate(timeout=20)[0]


# ---------------------------------------------------------------- the temporary server
def test_server_is_restricted_and_uses_no_config_file(box):
    port = free_port()
    p = start(box, "--port", port, "--user", "alice")
    out = stop(p)
    srv = box.server()
    for opt in ("-f /dev/null", f"Port={port}", "AllowUsers=alice ", "PermitRootLogin=no",
                "PermitEmptyPasswords=no", "AllowTcpForwarding=no", "AllowAgentForwarding=no",
                "X11Forwarding=no", "PermitTunnel=no", "MaxAuthTries=3", "PidFile=none",
                f"HostKey={box.sshdir}/ssh_host_ed25519_key"):
        assert opt in srv + " ", opt
    assert "alice" in out and "(ED25519)" in out and "SHA256:" in out
    assert "Temporary SSH server stopped" in out


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_every_signal_stops_the_server(box, sig):
    p = start(box, "--port", free_port(), "--user", "alice")
    pid = int((box.root / "sshd.pid").read_text())
    assert alive(pid)
    stop(p, sig)
    assert not alive(pid)


def test_from_limits_the_login_to_that_address(box):
    stop(start(box, "--port", free_port(), "--user", "alice", "--from", "192.168.1.30"))
    assert "AllowUsers=alice@192.168.1.30" in box.server()


@pytest.mark.parametrize("answers", ["", "n\n", "\n"])
def test_nothing_starts_without_a_yes(box, answers):
    r = box.run("--port", free_port(), "--user", "alice", answers=answers)
    assert r.returncode != 0 and not box.server()


def test_sshd_that_dies_is_reported(box):
    box.fake("sshd", 'case " $* " in *" -t "*) exit 0;; esac\necho boom >&2; exit 255')
    r = box.run("--port", free_port(), "--user", "alice", answers="y\n")
    assert r.returncode != 0 and "boom" in r.stderr and "did not start" in r.stderr


# ---------------------------------------------------------------- already running / check
def test_existing_server_is_left_alone_and_needs_no_root(box):
    box.fake("sudo", "exit 99")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        r = box.run("--port", str(s.getsockname()[1]), FAKE_UID="1000")
    assert r.returncode == 0, r.stderr
    assert "already listening" in r.stdout and "SHA256:" in r.stdout
    assert not box.server() and not box.calls("sudo")


def test_check_changes_nothing(box):
    (box.bin / "rsync").unlink()
    box.fake("pacman")
    box.fake("sudo", "exit 99")
    r = box.run("--check", "--port", free_port(), FAKE_UID="1000")
    assert r.returncode == 0 and "rsync: missing" in r.stdout
    assert not box.calls("pacman") and not box.calls("sudo") and not box.server()


# ---------------------------------------------------------------- privileges and input
def test_non_root_reruns_itself_with_sudo_for_the_same_user(box):
    box.fake("sudo", "exit 0")
    port = free_port()
    r = box.run("--port", port, "--from", "10.0.0.2", FAKE_UID="1000")
    assert r.returncode == 0
    (call,) = box.calls("sudo")
    assert str(SCRIPT) in call and f"--port {port}" in call and "--user alice" in call and "--from 10.0.0.2" in call


def test_refuses_to_be_piped_into_sh(box):
    box.fake("sudo")
    r = subprocess.run(["sh", "-s", "--", "--port", free_port()], input=SCRIPT.read_text(),
                       capture_output=True, text=True, env=box.env(FAKE_UID="1000"), timeout=30)
    assert r.returncode != 0 and "save" in r.stderr.lower() and not box.calls("sudo")


@pytest.mark.parametrize("args,env", [
    ((), {}),                                  # root with no idea which user
    (("--user", "root"), {}),
    (("--user", "nobody-here"), {}),
    (("--user", "a b"), {}),
    (("--user", "alice", "--from", "1.2.3.4,*"), {}),
    (("--user", "alice", "--from", "*"), {}),
    (("--user", "alice", "--port", "0"), {}),
    (("--user", "alice", "--port", "22;id"), {}),
    (("--user", "alice", "--bogus"), {}),
])
def test_bad_input_is_refused(box, args, env):
    r = box.run(*args, answers="y\ny\ny\n", **env)
    assert r.returncode == 2, r.stdout + r.stderr
    assert not box.server()


def test_sudo_user_is_picked_up(box):
    p = start(box, "--port", free_port(), SUDO_USER="alice")
    stop(p)
    assert "AllowUsers=alice " in box.server() + " "


# ---------------------------------------------------------------- missing pieces
PMS = {
    "pacman": "pacman -S --needed openssh rsync",
    "apt-get": "apt-get install openssh-server rsync",
    "dnf": "dnf install openssh-server rsync",
    "zypper": "zypper install openssh rsync",
    "apk": "apk add openssh rsync",
    "xbps-install": "xbps-install -S openssh rsync",
}


@pytest.mark.parametrize("pm", PMS)
def test_missing_packages_are_installed_only_after_a_yes(box, pm):
    (box.bin / "rsync").unlink()
    box.fake(pm, 'printf "#!/bin/sh\\n" > "$BOX/bin/rsync"; "$CHMOD" +x "$BOX/bin/rsync"')
    no = box.run("--port", free_port(), "--user", "alice", answers="n\n", CHMOD=shutil.which("chmod"))
    assert no.returncode != 0 and not box.calls(pm) and PMS[pm] in no.stdout
    p = start(box, "--port", free_port(), "--user", "alice", answers="y\ny\n", CHMOD=shutil.which("chmod"))
    stop(p)
    assert box.calls(pm) == [PMS[pm]]


def test_apt_autostarted_service_is_disabled_when_we_installed_it(box):
    (box.bin / "sshd").unlink()
    box.fake("apt-get", 'printf \'#!/bin/sh\\ncase " $* " in *" -t "*) exit 0;; esac\\n'
                        'echo "sshd $*" >> "$BOX/calls.log"\\necho $$ > "$BOX/sshd.pid"; exec sleep 60\\n\' '
                        '> "$BOX/bin/sshd"; "$CHMOD" +x "$BOX/bin/sshd"')
    box.fake("systemctl")
    p = start(box, "--port", free_port(), "--user", "alice", answers="y\ny\n", CHMOD=shutil.which("chmod"))
    stop(p)
    assert any("disable --now ssh.service" in c for c in box.calls("systemctl"))


def test_missing_host_key_is_created_only_after_a_yes(box):
    key = box.sshdir / "ssh_host_ed25519_key"
    key.unlink()
    Path(f"{key}.pub").unlink()
    assert box.run("--port", free_port(), "--user", "alice", answers="n\n").returncode != 0
    assert not key.exists()
    stop(start(box, "--port", free_port(), "--user", "alice", answers="y\ny\n"))
    assert key.exists()


# ---------------------------------------------------------------- firewall
def test_ufw_rule_is_added_and_removed(box):
    box.fake("ufw", 'case "$1" in status) echo "Status: active";; *) echo "Rule added";; esac')
    port = free_port()
    stop(start(box, "--port", port, "--user", "alice", "--from", "10.0.0.2", answers="y\ny\n"))
    rule = f"from 10.0.0.2 to any port {port} proto tcp"
    assert box.calls("ufw")[1:] == [f"ufw allow {rule}", f"ufw delete allow {rule}"]


def test_ufw_rule_that_already_existed_is_not_deleted(box):
    box.fake("ufw", 'case "$1" in status) echo "Status: active";; *) echo "Skipping adding existing rule";; esac')
    stop(start(box, "--port", free_port(), "--user", "alice", answers="y\ny\n"))
    assert not any("delete" in c for c in box.calls("ufw"))


def test_firewalld_port_is_runtime_only_and_removed(box):
    box.fake("firewall-cmd", 'case "$1" in --query-*) exit 1;; esac')
    port = free_port()
    stop(start(box, "--port", port, "--user", "alice", answers="y\ny\n"))
    calls = box.calls("firewall-cmd")
    assert f"firewall-cmd --add-port={port}/tcp" in calls and f"firewall-cmd --remove-port={port}/tcp" in calls
    assert not any("--permanent" in c for c in calls)


# ---------------------------------------------------------------- the subcommand
def test_subcommand_runs_the_bundled_script(monkeypatch):
    seen = []
    monkeypatch.setattr(source_setup.os, "execv", lambda p, a: seen.append((p, a)))
    monkeypatch.setattr("sys.argv", ["linux-handoff", "prepare-source", "--port", "2222",
                                     "--from", "10.0.0.2", "--check", "--user", "alice"])
    linux_handoff.main()
    assert seen == [("/bin/sh", ["sh", str(SCRIPT), "--via-command", "--port", "2222", "--from", "10.0.0.2",
                                 "--user", "alice", "--check"])]


def test_write_makes_a_copy_and_never_overwrites(tmp_path, capsys):
    out = tmp_path / "p.sh"
    source_setup.run(["--write", str(out)])
    assert out.read_bytes() == SCRIPT.read_bytes() and os.access(out, os.X_OK)
    out.write_text("mine")
    with pytest.raises(SystemExit) as e:
        source_setup.run(["--write", str(out)])
    assert e.value.code and out.read_text() == "mine"


def test_help_mentions_the_subcommand():
    assert "prepare-source" in linux_handoff.build_parser().format_help()


# ---------------------------------------------------------------- declining the install
def test_missing_dependencies_are_offered_before_asking_for_root(box):
    (box.bin / "rsync").unlink()
    box.fake("pacman")
    box.fake("sudo")
    r = box.run("--port", free_port(), answers="n\n", FAKE_UID="1000")
    assert r.returncode != 0 and "Missing: rsync" in r.stdout
    assert not box.calls("sudo") and not box.calls("pacman")


def test_consent_is_carried_through_sudo_so_it_is_asked_once(box):
    (box.bin / "rsync").unlink()
    box.fake("pacman")
    box.fake("sudo")
    box.run("--port", free_port(), "--via-command", answers="y\n", FAKE_UID="1000")
    (call,) = box.calls("sudo")
    assert " --install" in call and " --via-command" in call


def test_declining_from_the_subcommand_points_to_the_script(box):
    (box.bin / "rsync").unlink()
    box.fake("pacman")
    r = box.run("--port", free_port(), "--user", "alice", "--via-command", answers="n\n")
    out = r.stdout + r.stderr
    assert "linux-handoff prepare-source --write prepare-source.sh" in out
    assert "still needs" in out  # honest: the script cannot copy without them either


def test_declining_from_the_script_does_not_mention_the_subcommand(box):
    (box.bin / "rsync").unlink()
    box.fake("pacman")
    r = box.run("--port", free_port(), "--user", "alice", answers="n\n")
    assert "--write" not in r.stdout + r.stderr and "by hand" in r.stdout


def test_running_server_without_rsync_installs_only_rsync_and_keeps_the_server(box):
    (box.bin / "rsync").unlink()
    (box.bin / "sshd").unlink()  # e.g. a different SSH server such as dropbear
    box.fake("apt-get", 'printf "#!/bin/sh\\n" > "$BOX/bin/rsync"; "$CHMOD" +x "$BOX/bin/rsync"')
    box.fake("systemctl")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        box.fake("ssh-keyscan", f'echo "127.0.0.1 $(cat {box.sshdir}/ssh_host_ed25519_key.pub)"')
        r = box.run("--port", str(s.getsockname()[1]), "--user", "alice", answers="y\n",
                    CHMOD=shutil.which("chmod"))
    assert r.returncode == 0, r.stdout + r.stderr
    assert box.calls("apt-get") == ["apt-get install rsync"]
    assert not box.calls("systemctl")  # never touch the service that was already there
    assert "already listening" in r.stdout and "SHA256:" in r.stdout


@pytest.mark.parametrize("args", [(), ("--user", "root"), ("--user", "nobody-here")])
def test_bad_user_is_refused_even_when_a_server_is_already_running(box, args):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        r = box.run("--port", str(s.getsockname()[1]), *args)
    assert r.returncode == 2, r.stdout + r.stderr
    assert "password" not in r.stdout
