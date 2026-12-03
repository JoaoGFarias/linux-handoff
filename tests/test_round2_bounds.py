"""Item 2: untrusted output must be bounded in memory and time."""
import time
import tracemalloc

from artix_migrate import conn as C
from artix_migrate import inventory as I
from artix_migrate.conn import Conn
from artix_migrate.sanitize import safe_pkg

from .test_inventory import home  # noqa: F401


async def test_run_output_capped():
    c = Conn(local=True)
    tracemalloc.start()
    t = time.monotonic()
    rc, out = await c.run("head -c 200000000 /dev/zero | tr '\\0' a", timeout=30)
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert len(out) <= C.MAX_RUN_BYTES
    assert rc == C.RC_TRUNCATED
    assert peak < 4 * C.MAX_RUN_BYTES and time.monotonic() - t < 15


async def test_run_normal_unaffected():
    assert await Conn(local=True).run("printf hi") == (0, "hi")
    rc, _ = await Conn(local=True).run("sleep 5", timeout=0.3)
    assert rc == 124


async def test_records_aborts_on_oversized_record():
    c = Conn(local=True)
    t = time.monotonic()
    got = [r async for r in c.records("printf 'ok\\0'; head -c 100000000 /dev/zero | tr '\\0' a")]
    assert got == ["ok"] and time.monotonic() - t < 15


async def test_records_linear_many_small():
    c = Conn(local=True)
    t = time.monotonic()
    n = 0
    async for _ in c.records("head -c 6000000 /dev/zero"):
        n += 1
    assert n == 6000000 and time.monotonic() - t < 20


class Fake(Conn):
    def __init__(self, exp="", foreign="", svc="", recs=()):
        super().__init__(local=True)
        self.exp, self.foreign, self.svc, self.recs = exp, foreign, svc, recs

    async def run(self, cmd, timeout=120):
        if "-Qqe" in cmd:
            return 0, self.exp
        if "-Qqm" in cmd:
            return 0, self.foreign
        if cmd.startswith("printf"):
            return 0, "/home/u\nh\nArtix\n6\nopenrc\n"
        if cmd == "command -v rc-service":
            return 0, ""
        if cmd == I.OSREL_CMD:
            return 0, "ID=arch\n"
        if cmd == I.BINARIES_CMD:
            return 0, "pacman\n"
        if cmd is I.SERVICES_SCRIPT:
            return 0, self.svc
        return 0, ""

    async def records(self, cmd):
        for r in self.recs:
            yield r


async def test_pkg_lists_capped(home):  # noqa: F811
    big = "\n".join(f"p{i}" for i in range(100000)) + "\n" + "\n".join(f"--bad{i}" for i in range(100000))
    inv = await I.scan(Fake(exp=big, foreign=big), lambda *a: None)
    assert len(inv.explicit_raw) <= I.MAX_LIST and len(inv.foreign_raw) <= I.MAX_LIST
    assert len(inv.pkgs_skipped) <= I.MAX_LIST and len(inv.pkgs) <= I.MAX_LIST


async def test_pkg_name_length_capped(home):  # noqa: F811
    assert not safe_pkg("a" * 300) and safe_pkg("a" * 100)
    inv = await I.scan(Fake(exp="a" * 5000 + "\nvim\n"), lambda *a: None)
    assert all(len(n) <= 255 for n in inv.explicit_raw + inv.pkgs_skipped)


async def test_services_truncated(home):  # noqa: F811
    inv = await I.scan(Fake(svc="x" * 5_000_000), lambda *a: None)
    assert len(inv.services) <= I.MAX_SERVICES_CHARS


async def test_items_capped_scan_completes(home):  # noqa: F811
    recs = (f"T\t1\tf\tfile{i}" for i in range(80000))
    inv = await I.scan(Fake(recs=recs), lambda *a: None)
    assert len(inv.items) == I.MAX_ITEMS


async def test_kb_superscript_digit_does_not_crash(home):  # noqa: F811
    inv = await I.scan(Fake(recs=["T\t²\tf\tx"]), lambda *a: None)
    assert [i.size_kb for i in inv.items] == [0]


# Regression: killing only the direct child left grandchildren holding the stdout pipe, and
# asyncio's proc.wait() then never returned (hang on hostile/huge output or on timeout).
async def test_run_timeout_kills_grandchildren():
    t = time.monotonic()
    rc, out = await Conn(local=True).run("sleep 60 & sleep 60", timeout=0.5)
    assert rc == 124 and time.monotonic() - t < 10


async def test_run_truncation_with_lingering_grandchild():
    t = time.monotonic()
    rc, _ = await Conn(local=True).run("sleep 60 & head -c 20000000 /dev/zero", timeout=30)
    assert rc == C.RC_TRUNCATED and time.monotonic() - t < 10


async def test_records_oversized_with_lingering_grandchild():
    t = time.monotonic()
    got = [r async for r in Conn(local=True).records("sleep 60 & printf 'ok\\0'; head -c 5000000 /dev/zero | tr '\\0' a")]
    assert got == ["ok"] and time.monotonic() - t < 10


async def test_run_timeout_while_flooding_does_not_hang(monkeypatch):
    # a paused (buffer-full) pipe never reports EOF to asyncio: reaping must drain it
    monkeypatch.setattr(C, "MAX_RUN_BYTES", 1 << 40)
    t = time.monotonic()
    rc, _ = await Conn(local=True).run("yes", timeout=0.5)
    assert rc == 124 and time.monotonic() - t < 10
