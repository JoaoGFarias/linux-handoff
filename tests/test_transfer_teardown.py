"""Quitting / tearing down the app mid-transfer must not raise, leak rsync children or half-write notes."""
from __future__ import annotations

import os
import time
import uuid

import pytest

from artix_migrate.inventory import Item
from artix_migrate.screens import transfer as T
from artix_migrate.screens.transfer import TransferScreen

from .test_transfer import FakeConn, make_app


def procs_with(marker: str) -> list[int]:
    out = []
    for p in os.listdir("/proc"):
        if p.isdigit() and int(p) != os.getpid():
            try:
                with open(f"/proc/{p}/cmdline", "rb") as f:
                    if marker.encode() in f.read():
                        out.append(int(p))
            except OSError:
                pass
    return out


def slow_conn():
    # a sleep with a unique duration: findable (and any orphan too) in /proc
    marker = f"1{uuid.uuid4().int % 10**9}.5"
    return FakeConn(["sleep", marker]), marker


def items():
    return [Item("config", n, f"/o/{n}", True) for n in ("a", "b", "c")]


async def wait_running(app, pilot, marker, screen):
    for _ in range(100):
        await pilot.pause(0.05)
        if procs_with(marker) and screen._proc is not None:
            return
    raise AssertionError(f"rsync stand-in never started {procs_with(marker)} {screen._proc} {app.transferred}")


async def gone(marker, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if not procs_with(marker):
            return True
        await __import__("asyncio").sleep(0.05)
    return False


def workers_failed(app) -> list:
    return [w for w in app.workers if w.state.name == "ERROR"]


async def test_pop_screen_mid_transfer(tmp_path):
    conn, marker = slow_conn()
    app = make_app(tmp_path, "staging", items(), conn)
    async with app.run_test(size=(120, 40)) as pilot:
        scr = TransferScreen()
        await app.push_screen(scr)
        await wait_running(app, pilot, marker, scr)
        await app.pop_screen()
        await pilot.pause(0.3)
        assert await gone(marker), "rsync child leaked after the screen was removed"
        assert not workers_failed(app)
        assert len(conn.calls) == 1, "worker kept starting items after teardown"
    assert not procs_with(marker)


async def test_escape_cancel_mid_transfer_still_finishes_cleanly(tmp_path):
    conn, marker = slow_conn()
    app = make_app(tmp_path, "staging", items(), conn)
    async with app.run_test(size=(120, 40)) as pilot:
        scr = TransferScreen()
        await app.push_screen(scr)
        await wait_running(app, pilot, marker, scr)
        await pilot.press("escape")
        for _ in range(100):
            await pilot.pause(0.1)
            if isinstance(app.screen, T.DoneScreen):
                break
        assert isinstance(app.screen, T.DoneScreen)
        assert await gone(marker)
        res = [r for _, r in app.transferred]
        assert res == ["skipped"] * 3
        notes = (tmp_path / "stg" / "MIGRATION_NOTES.md").read_text()
        assert "## Resume" in notes and notes.endswith("\n")


async def test_app_exit_mid_transfer(tmp_path):
    conn, marker = slow_conn()
    app = make_app(tmp_path, "staging", items(), conn)
    errors = []
    async with app.run_test(size=(120, 40)) as pilot:
        scr = TransferScreen()
        await app.push_screen(scr)
        await wait_running(app, pilot, marker, scr)
        await pilot.press("ctrl+q")
        await pilot.pause(0.3)
    assert await gone(marker), "rsync child leaked after app exit"
    assert not workers_failed(app)
    assert app._exception is None, app._exception
    # notes are either absent or complete, never truncated
    p = tmp_path / "stg" / "MIGRATION_NOTES.md"
    if p.exists():
        assert "## Resume" in p.read_text()


async def test_ui_helpers_tolerate_missing_widgets(tmp_path):
    app = make_app(tmp_path, "staging", [], FakeConn())
    async with app.run_test(size=(120, 40)) as pilot:
        scr = TransferScreen()
        await app.push_screen(scr)
        await pilot.pause(0.2)
        await app.pop_screen()
        await pilot.pause(0.1)
        # screen is detached: none of these may raise
        scr._set_status(0, "✓", "success")
        scr._log("late message")
        scr._tick()


async def test_reconnect_modal_dismissed_while_busy(tmp_path):
    class SlowConn:
        local = False

        async def reconnect(self, pw):
            import asyncio
            await asyncio.sleep(0.5)

    app = make_app(tmp_path, "staging", [], FakeConn())
    async with app.run_test(size=(120, 40)) as pilot:
        modal = T.ReconnectModal(SlowConn())
        await app.push_screen(modal)
        await pilot.pause(0.1)
        modal.query_one("#pw").value = "x"
        await pilot.click("#reconnect")
        await pilot.pause(0.1)
        await app.pop_screen()          # torn down while reconnect() is in flight
        await pilot.pause(0.8)
        assert not workers_failed(app)
