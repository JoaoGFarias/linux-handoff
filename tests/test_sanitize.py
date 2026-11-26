import pytest
from artix_migrate.sanitize import clean, inside, safe_host, safe_name, safe_pkg


@pytest.mark.parametrize("n", ["", ".", "..", "a/b", "../../.bashrc", "/etc/passwd", "a\nb", "a\tb",
                               "a\rb", "a\x00b", "a\x1bb", "a\x9bb"])
def test_safe_name_rejects(n):
    assert not safe_name(n)


@pytest.mark.parametrize("n", ["Documents", ".bashrc", "my file", "foo[", "é.txt"])
def test_safe_name_accepts(n):
    assert safe_name(n)


@pytest.mark.parametrize("n", ["--overwrite=/usr/*", "--noconfirm", "-S", "a b", "", "A;rm", "$(x)"])
def test_safe_pkg_rejects(n):
    assert not safe_pkg(n)


@pytest.mark.parametrize("n", ["git", "python-textual", "lib32-glibc", "g++", "gtk3"])
def test_safe_pkg_accepts(n):
    assert safe_pkg(n)


@pytest.mark.parametrize("h", ["-oProxyCommand=x", "a b", "", "h;x", "h\nx"])
def test_safe_host_rejects(h):
    assert not safe_host(h)


def test_clean_strips_escapes():
    s = clean("a\x1b]52;c;QUJD\x07b\x1b[2Jc\x9bd")
    assert not any(c in s for c in ("\x1b", "\x07", "\x9b"))


def test_inside_blocks_traversal_and_symlink(tmp_path):
    base = tmp_path / "base"; base.mkdir()
    (tmp_path / "out").mkdir()
    (base / "link").symlink_to(tmp_path / "out")
    assert inside(base, base / "ok" / "x")
    assert not inside(base, base / ".." / "out")
    assert not inside(base, base / "link" / "x")


@pytest.mark.parametrize("u", ["$(id)", "`id`", "a;b", "a|b", "a&b", "a b", "-x", "a@b", "a:b", "a\nb",
                               "a'b", 'a"b', "a*", "a\\b", "", "x" * 65])
def test_safe_user_rejects(u):
    from artix_migrate.sanitize import safe_user
    assert not safe_user(u)


@pytest.mark.parametrize("u", ["alice", "old_guy", "a.b-c", "user1", "_svc"])
def test_safe_user_accepts(u):
    from artix_migrate.sanitize import safe_user
    assert safe_user(u)
