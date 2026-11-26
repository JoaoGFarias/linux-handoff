"""Test helpers. `run_guarded` is a hang-proof replacement for `subprocess.run(capture_output=True, timeout=...)`.

Why: `subprocess.run(timeout=)` kills only the direct child. A grandchild that inherited its stdout/stderr pipes
keeps them open, so the follow-up `communicate()` blocks forever while Python buffers whatever the grandchild
writes. Once that ate 46 GB of RAM. Here the child runs in its own session (so the whole process group can be
killed), output goes to size-limited temp files (never to unbounded in-memory pipes), and only the first
`max_bytes` are returned.
"""
from __future__ import annotations

import os
import resource
import signal
import subprocess
import tempfile

FILE_LIMIT = 64 * 1024 * 1024   # hard per-file write limit for the child (SIGXFSZ beyond this)


def run_guarded(argv, *, timeout: float = 30, max_bytes: int = 1 << 20, env=None, cwd=None):
    def _limits():
        resource.setrlimit(resource.RLIMIT_FSIZE, (FILE_LIMIT, FILE_LIMIT))

    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=err, env=env, cwd=cwd,
                             start_new_session=True, preexec_fn=_limits)
        try:
            try:
                p.wait(timeout)
            except subprocess.TimeoutExpired:
                raise subprocess.TimeoutExpired(argv, timeout) from None
        finally:
            try:                       # always take down the whole group, even after a normal exit
                os.killpg(p.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            p.wait()

        def _read(f):
            f.seek(0)
            return f.read(max_bytes).decode(errors="replace")

        return subprocess.CompletedProcess(argv, p.returncode, _read(out), _read(err))
