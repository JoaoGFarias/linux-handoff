"""The suite must never touch the real user's files: every home-derived path is inside a temp dir."""
import os

from artix_migrate import conn, selection, theme
from artix_migrate.app import MigrateApp


def test_every_home_derived_path_is_redirected(_isolated_home):
    home = str(_isolated_home)
    assert os.path.expanduser("~") == home
    assert selection.default_path().startswith(home)
    assert conn.known_hosts_path().startswith(home)
    assert theme.PATH.startswith(home)
    app = MigrateApp(demo=True)
    assert app.dest_home == home and app.staging.startswith(home)
    from artix_migrate import distros
    for v in ("XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
        assert os.environ[v].startswith(home)
