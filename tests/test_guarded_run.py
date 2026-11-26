"""Regression: a hung grandchild that floods stderr once ate 46 GB inside `subprocess.run(timeout=...)`
because killing the child doesn't close pipes the grandchild inherited. `run_guarded` must not do that."""
import os
import subprocess
import time

import pytest

from tests.helpers import run_guarded

def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return os.path.exists(f"/proc/{pid}") and "Z" not in open(f"/proc/{pid}/stat").read().split(")")[-1][:3]


def test_timeout_kills_whole_group_quickly_and_bounds_output(tmp_path):
    pidfile = tmp_path / "pid"
    cmd = f"sh -c 'echo $$ > {pidfile}; while :; do echo spam >&2; sleep 0.01; done' & wait"
    t0 = time.time()
    with pytest.raises(subprocess.TimeoutExpired):
        run_guarded(["sh", "-c", cmd], timeout=2)
    assert time.time() - t0 < 10                      # did not hang on the inherited pipe
    time.sleep(0.3)
    assert not _alive(int(pidfile.read_text()))       # grandchild is gone too


def test_output_is_capped(tmp_path):
    r = run_guarded(["sh", "-c", "head -c 5000000 /dev/zero | tr '\\0' x; echo done >&2"], timeout=20, max_bytes=65536)
    assert len(r.stdout) <= 65536 + 64
    assert r.returncode == 0


def test_normal_command_returns_output_and_code():
    r = run_guarded(["sh", "-c", "echo hi; echo err >&2; exit 3"], timeout=10)
    assert (r.returncode, r.stdout.strip(), r.stderr.strip()) == (3, "hi", "err")


def test_flood_terminates_bounded_and_leaves_nothing(tmp_path):
    pidfile = tmp_path / "pid"
    cmd = f"sh -c 'echo $$ > {pidfile}; while :; do echo spam-spam-spam >&2; done' & wait"
    t0 = time.time()
    try:
        r = run_guarded(["sh", "-c", cmd], timeout=3, max_bytes=65536)
        assert len(r.stderr) <= 65536 + 64
    except subprocess.TimeoutExpired:
        pass
    assert time.time() - t0 < 15
    time.sleep(0.3)
    assert not _alive(int(pidfile.read_text()))
