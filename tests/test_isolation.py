"""The suite must never touch the real user's home."""
import os
import tempfile

from artix_migrate import selection, theme


def test_home_and_xdg_are_redirected():
    home = os.path.expanduser("~")
    assert os.path.realpath(home).startswith(os.path.realpath(tempfile.gettempdir()))
    for v in ("XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
        assert os.environ[v].startswith(home)
    assert theme.PATH.startswith(home)
    assert selection.default_path().startswith(home)
