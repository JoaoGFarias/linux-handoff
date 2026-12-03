# Backport to 0.1.x (0.1.2): conn.py hang fix

Problem: after a timeout or output truncation, `proc.kill(); await proc.wait()` hangs when the child
floods stdout (the StreamReader leaves the pipe paused, so the transport never sees EOF) or when
grandchildren (`bash -c "a | b"`, ssh) keep the pipe open.

Apply to `src/artix_migrate/conn.py` (see `git diff` of that file on branch multi-distro):

- Add module-level `_kill_group(proc)` (os.killpg SIGKILL, fallback `proc.kill()`) and
  `async _reap(proc)` (kill group, drain stdout up to 5 s, `wait()` up to 5 s) before `_has_ctrl`.
- `Conn.run`: pass `start_new_session=True`; on timeout call `await _reap(proc)`; when truncated
  `await _reap(proc)`, else `await proc.wait()`.
- `Conn.lines`: `start_new_session=True`; `finally: await _reap(proc)`.
- `Conn.records`: `start_new_session=True`; `finally: await _reap(proc)`.
- Keepalive Popen (`start_new_session=True`, `os.killpg` in `_stop_keepalive_sync`) is part of the same diff if absent on 0.1.x.

Same pattern was also applied (multi-distro only) to `inventory._local_argv`; not needed on 0.1.x
unless that function exists there.

Regression tests (tests/test_round2_bounds.py):
- test_run_timeout_kills_grandchildren
- test_run_truncation_with_lingering_grandchild
- test_records_oversized_with_lingering_grandchild
- test_run_timeout_while_flooding_does_not_hang
