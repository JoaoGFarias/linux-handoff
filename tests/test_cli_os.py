"""CLI: --source-os / --target-os / --config / --list-os."""
import sys

import pytest

import artix_migrate as A
from artix_migrate import distros


def _run_main(monkeypatch, argv, tmp_path, config_text=None):
    seen = {}

    class FakeApp:
        def __init__(self, **kw):
            seen["init"] = kw

        def run(self):
            seen.update(source_os=self.source_os, target_os=self.target_os, config=self.config)
    import artix_migrate.app as appmod
    monkeypatch.setattr(appmod, "MigrateApp", FakeApp)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    if config_text is not None:
        p = tmp_path / "c.toml"
        p.write_text(config_text)
        argv = [*argv, "--config", str(p)]
    monkeypatch.setattr(sys, "argv", ["artix-migrate", *argv])
    A.main()
    return seen


def test_parser_defaults():
    a = A.build_parser().parse_args([])
    assert a.source_os is None and a.target_os is None and a.config is None and a.list_os is False


def test_parser_new_flags():
    a = A.build_parser().parse_args(["--source-os", "debian", "--target-os", "auto",
                                     "--config", "/x.toml", "--list-os"])
    assert (a.source_os, a.target_os, a.config, a.list_os) == ("debian", "auto", "/x.toml", True)


def test_main_passes_cli_values(monkeypatch, tmp_path):
    s = _run_main(monkeypatch, ["--source-os", "debian", "--target-os", "fedora"], tmp_path)
    assert (s["source_os"], s["target_os"]) == ("debian", "fedora")
    assert isinstance(s["config"], distros.Config)


def test_main_unset_is_none_and_auto_kept(monkeypatch, tmp_path):
    s = _run_main(monkeypatch, [], tmp_path)
    assert (s["source_os"], s["target_os"]) == (None, None)
    s = _run_main(monkeypatch, ["--target-os", "auto"], tmp_path)
    assert (s["source_os"], s["target_os"]) == (None, "auto")


def test_config_values_reach_app_but_cli_stays_separate(monkeypatch, tmp_path):
    s = _run_main(monkeypatch, ["--target-os", "void"], tmp_path,
                  '[source]\nos = "alpine"\n[target]\nos = "fedora"\n')
    assert s["config"].source_os == "alpine" and s["config"].target_os == "fedora"
    assert (s["source_os"], s["target_os"]) == (None, "void")


def test_custom_profile_id_accepted(monkeypatch, tmp_path):
    cfg = '[[profile]]\nid = "mydistro"\nname = "My Distro"\nbackend = "apt"\n'
    s = _run_main(monkeypatch, ["--source-os", "mydistro"], tmp_path, cfg)
    assert s["source_os"] == "mydistro"


@pytest.mark.parametrize("flag", ["--source-os", "--target-os"])
def test_invalid_id_exit2_lists_valid(monkeypatch, tmp_path, capsys, flag):
    with pytest.raises(SystemExit) as e:
        _run_main(monkeypatch, [flag, "nope"], tmp_path)
    assert e.value.code == 2
    err = capsys.readouterr().err
    assert "nope" in err and "debian" in err and "auto" in err and "Traceback" not in err


def test_custom_id_invalid_without_config(monkeypatch, tmp_path):
    with pytest.raises(SystemExit) as e:
        _run_main(monkeypatch, ["--source-os", "mydistro"], tmp_path)
    assert e.value.code == 2


def test_config_error_clean_exit2(monkeypatch, tmp_path, capsys):
    with pytest.raises(SystemExit) as e:
        _run_main(monkeypatch, [], tmp_path, "this is = not [valid toml")
    assert e.value.code == 2
    err = capsys.readouterr().err
    assert "c.toml" in err and "Traceback" not in err and len(err.strip().splitlines()) == 1


def test_missing_explicit_config_is_fine(monkeypatch, tmp_path):
    s = _run_main(monkeypatch, ["--config", str(tmp_path / "absent.toml")], tmp_path)
    assert s["config"] == distros.Config()


def test_list_os(monkeypatch, tmp_path, capsys):
    class Boom:
        def __init__(self, **kw):
            raise AssertionError("no TUI for --list-os")
    import artix_migrate.app as appmod
    monkeypatch.setattr(appmod, "MigrateApp", Boom)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    p = tmp_path / "c.toml"
    p.write_text('[[profile]]\nid = "mydistro"\nname = "My Distro"\nbackend = "xbps"\n')
    monkeypatch.setattr(sys, "argv", ["artix-migrate", "--list-os", "--config", str(p)])
    A.main()      # returns normally => exit 0
    out = capsys.readouterr().out
    for prof in distros.list_profiles():
        assert prof.id in out and prof.name in out
    assert "pacman" in out and "apt" in out and "files only" in out.lower()
    assert "mydistro" in out and "My Distro" in out


def test_list_os_config_error(monkeypatch, tmp_path, capsys):
    p = tmp_path / "c.toml"
    p.write_text("[[[")
    monkeypatch.setattr(sys, "argv", ["artix-migrate", "--list-os", "--config", str(p)])
    with pytest.raises(SystemExit) as e:
        A.main()
    assert e.value.code == 2


def test_help_mentions_flags(capsys):
    with pytest.raises(SystemExit):
        A.build_parser().parse_args(["--help"])
    out = capsys.readouterr().out
    for f in ("--source-os", "--target-os", "--config", "--list-os"):
        assert f in out
    assert "Artix laptop" not in out
