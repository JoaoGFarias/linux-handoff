"""A keyboxd-based ~/.gnupg must still list its keys after migration (real gpg, throwaway keys)."""
from __future__ import annotations

import shutil

import pytest

from linux_handoff.inventory import Item

from .helpers import run_guarded
from .test_transfer import drive, make_app

pytestmark = pytest.mark.skipif(not shutil.which("gpg"), reason="gpg not installed")


def gpg(home, *args):
    return run_guarded(["gpg", "--homedir", str(home), "--batch", *args], timeout=60)


def fingerprints(home):
    out = gpg(home, "--with-colons", "--list-secret-keys").stdout
    return {l.split(":")[9] for l in out.splitlines() if l.startswith("fpr:")}


@pytest.fixture
def homes(tmp_path):
    src, dst = tmp_path / "old" / ".gnupg", tmp_path / "newhome" / ".gnupg"
    src.mkdir(parents=True, mode=0o700)
    yield src, dst
    for h in (src, dst):
        if h.is_dir():
            run_guarded(["gpgconf", "--homedir", str(h), "--kill", "all"])


def make_key(home, conf):
    (home / "common.conf").write_text(conf)
    r = gpg(home, "--passphrase", "", "--quick-gen-key", "t@example.org", "ed25519", "sign", "never")
    assert r.returncode == 0, r.stderr


async def migrate(tmp_path, src):
    app = make_app(tmp_path, "smart", [Item("secrets", ".gnupg", str(src), True, 4)], src=src.parent)
    await drive(app)
    return app.transferred[0][1], (tmp_path / "stg" / "MIGRATION_NOTES.md").read_text()


async def test_keyboxd_keys_visible_and_only_safe_line_written(tmp_path, homes):
    src, dst = homes
    make_key(src, "use-keyboxd\nlog-file /nonexistent/evil.log\n")
    result, notes = await migrate(tmp_path, src)
    assert result == "ok", notes
    assert (dst / "common.conf").read_text() == "use-keyboxd\n"
    assert fingerprints(dst) == fingerprints(src) != set()
    assert "all 1 key(s) visible" in notes


async def test_existing_common_conf_settings_are_kept(tmp_path, homes):
    src, dst = homes
    make_key(src, "use-keyboxd\n")
    dst.mkdir(parents=True, mode=0o700)
    (dst / "common.conf").write_text("# mine")
    result, _ = await migrate(tmp_path, src)
    assert result == "ok"
    assert (dst / "common.conf").read_text() == "# mine\nuse-keyboxd\n"


async def test_no_keyboxd_on_old_machine_writes_nothing(tmp_path, homes):
    src, dst = homes
    make_key(src, "")
    result, _ = await migrate(tmp_path, src)
    assert result == "ok"
    assert not (dst / "common.conf").exists()


async def test_existing_local_keyring_is_not_switched_away_and_mismatch_fails(tmp_path, homes):
    src, dst = homes
    make_key(src, "use-keyboxd\n")
    dst.mkdir(parents=True, mode=0o700)
    make_key(dst, "")
    mine = fingerprints(dst)
    (dst / "common.conf").unlink()
    result, notes = await migrate(tmp_path, src)
    assert result == "failed"
    assert not (dst / "common.conf").exists()
    assert mine <= fingerprints(dst)
    assert "not visible" in notes


async def test_symlinked_common_conf_is_never_written_through(tmp_path, homes):
    src, dst = homes
    make_key(src, "use-keyboxd\n")
    dst.mkdir(parents=True, mode=0o700)
    victim = tmp_path / "victim"
    victim.write_text("keep")
    (dst / "common.conf").symlink_to(victim)
    result, _ = await migrate(tmp_path, src)
    assert result == "failed"
    assert victim.read_text() == "keep"


@pytest.mark.parametrize("mode", ["smart", "staging"])
async def test_lock_files_are_not_copied(tmp_path, homes, mode):
    src, _ = homes
    (src / "public-keys.d").mkdir()
    for n in ("public-keys.d/pubring.db.lock", "public-keys.d/.#lk0x1.oldhost.1", "pubring.kbx.lock"):
        (src / n).write_text("1\n")
    app = make_app(tmp_path, mode, [Item("secrets", ".gnupg", str(src), True, 4)], src=src.parent)
    await drive(app)
    root = tmp_path / ("newhome" if mode == "smart" else "stg")
    assert not list(root.rglob("*.lock")) and not list(root.rglob(".#lk*"))
