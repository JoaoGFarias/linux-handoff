"""Connect flow: host key verified before any password use; input validated; failures close."""
import pytest
from textual.widgets import Button, Input, Static

from linux_handoff.app import MigrateApp
from linux_handoff.conn import ConnError
from linux_handoff.screens import connect as C
from linux_handoff.screens.connect import ConnectScreen

CALLS: list = []


def make_fake(known=True, status_exc=None, connect_exc=None):
    class FakeConn:
        def __init__(self, host="", user="", port=22, password="", local=False):
            CALLS.append(("init", host, user, port))
            self.host, self.local = host, local

        async def hostkey_status(self):
            CALLS.append(("hostkey_status",))
            if status_exc:
                raise status_exc
            return "SHA256:abcdefFINGERPRINT (ED25519)", known

        async def trust_hostkey(self):
            CALLS.append(("trust",))

        async def connect(self):
            CALLS.append(("connect",))
            if connect_exc:
                raise connect_exc

        async def close(self):
            CALLS.append(("close",))
    return FakeConn


@pytest.fixture(autouse=True)
def _clear():
    CALLS.clear()


async def _fill(pilot, app, host="10.0.0.9", user="bob", port="22"):
    s = app.screen
    s.query_one("#host", Input).value = host
    s.query_one("#user", Input).value = user
    s.query_one("#port", Input).value = port
    s.query_one("#password", Input).value = "secret"
    await pilot.pause()


def names():
    return [c[0] for c in CALLS if c[0] != "init"]


async def test_unknown_host_modal_then_trust(monkeypatch):
    monkeypatch.setattr(C, "Conn", make_fake(known=False))
    app = MigrateApp(demo=False)
    async with app.run_test(size=(140, 50)) as pilot:
        await _fill(pilot, app)
        await pilot.click("#connect")
        await pilot.pause(0.3)
        assert isinstance(app.screen, C.HostKeyModal)
        assert names() == ["hostkey_status"]          # connect NOT called yet
        txt = "".join(w.visual.plain if hasattr(w.visual, "plain") else "" for w in
                      app.screen.query(Static))
        for needle in ("10.0.0.9", "22", "SHA256:abcdefFINGERPRINT",
                       "ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub"):
            assert needle in txt
        await pilot.click("#trust")
        await pilot.pause(0.5)
        assert names()[:3] == ["hostkey_status", "trust", "connect"]


async def test_cancel_never_connects(monkeypatch):
    monkeypatch.setattr(C, "Conn", make_fake(known=False))
    app = MigrateApp(demo=False)
    async with app.run_test(size=(140, 50)) as pilot:
        await _fill(pilot, app)
        await pilot.click("#connect")
        await pilot.pause(0.3)
        await pilot.click("#cancel")
        await pilot.pause(0.3)
        assert "connect" not in names() and "trust" not in names()
        assert isinstance(app.screen, ConnectScreen)


async def test_known_host_direct(monkeypatch):
    monkeypatch.setattr(C, "Conn", make_fake(known=True))
    app = MigrateApp(demo=False)
    async with app.run_test(size=(140, 50)) as pilot:
        await _fill(pilot, app)
        await pilot.click("#connect")
        await pilot.pause(0.4)
        assert names()[:2] == ["hostkey_status", "connect"]
        assert "trust" not in names()


async def test_changed_key_error_prominent_and_closes(monkeypatch):
    monkeypatch.setattr(C, "Conn", make_fake(
        status_exc=ConnError("Host key CHANGED [/x]\x1b]0;P")))
    app = MigrateApp(demo=False)
    async with app.run_test(size=(140, 50)) as pilot:
        await _fill(pilot, app)
        await pilot.click("#connect")
        await pilot.pause(0.4)
        assert "connect" not in names()
        assert "close" in names()
        err = app.screen.query_one("#error", Static)
        plain = err.visual.plain
        assert "MITM" in plain and "Host key CHANGED [/x]" in plain
        assert "\x1b" not in plain
        assert app.is_running


async def test_connect_failure_closes(monkeypatch):
    monkeypatch.setattr(C, "Conn", make_fake(known=True, connect_exc=ConnError("auth [/bad")))
    app = MigrateApp(demo=False)
    async with app.run_test(size=(140, 50)) as pilot:
        await _fill(pilot, app)
        await pilot.click("#connect")
        await pilot.pause(0.4)
        assert names() == ["hostkey_status", "connect", "close"]
        assert "auth [/bad" in app.screen.query_one("#error", Static).visual.plain


@pytest.mark.parametrize("host,user,port", [
    ("-oProxyCommand=touch /tmp/pwn", "bob", "22"),
    ("10.0.0.9", "-oProxyCommand=x", "22"),
    ("10.0.0.9", "bo b", "22"),
    ("10.0.0.9", "bo\x1bb", "22"),
    ("10.0.0.9", "$(id)", "22"),
    ("10.0.0.9", "`id`", "22"),
    ("10.0.0.9", "a;b", "22"),
    ("10.0.0.9", "bob", "70000"),
    ("10.0.0.9", "bob", "0"),
])
async def test_validation_refuses(monkeypatch, host, user, port):
    monkeypatch.setattr(C, "Conn", make_fake())
    app = MigrateApp(demo=False)
    async with app.run_test(size=(140, 50)) as pilot:
        await _fill(pilot, app, host, user, port)
        await pilot.click("#connect")
        await pilot.pause(0.3)
        assert CALLS == []
        assert app.screen.query_one("#error", Static).display
