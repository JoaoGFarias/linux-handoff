import os
import sys

import linux_handoff as A


def test_parser_dry_run():
    p = A.build_parser()
    assert p.parse_args([]).dry_run is False
    assert p.parse_args(["--dry-run"]).dry_run is True


def test_main_sets_dry_run_and_scrubs_env(monkeypatch):
    seen = {}

    class FakeApp:
        def __init__(self, **kw):
            seen["kw"] = kw
        def run(self):
            seen["env"] = (os.environ.get("TEXTUAL"), os.environ.get("TEXTUAL_DEVTOOLS_HOST"))
            seen["dry"] = self.dry_run
    import linux_handoff.app as appmod
    monkeypatch.setattr(appmod, "MigrateApp", FakeApp)
    monkeypatch.setenv("TEXTUAL", "devtools")
    monkeypatch.setenv("TEXTUAL_DEVTOOLS_HOST", "evil")
    monkeypatch.setattr(sys, "argv", ["linux-handoff", "--dry-run"])
    A.main()
    assert seen["env"] == (None, None) and seen["dry"] is True


def test_parser_selection_flags():
    p = A.build_parser()
    a = p.parse_args([])
    assert (a.fresh, a.resume, a.forget, a.selection) == (False, False, False, None)
    a = p.parse_args(["--fresh", "--resume", "--selection", "/tmp/x.json"])
    assert a.fresh and a.resume and a.selection == "/tmp/x.json"


def test_main_sets_selection_attrs(monkeypatch, tmp_path):
    seen = {}

    class FakeApp:
        def __init__(self, **kw):
            pass
        def run(self):
            seen.update(path=self.selection_path, fresh=self.fresh, resume=self.resume, dry=self.dry_run)
    import linux_handoff.app as appmod
    monkeypatch.setattr(appmod, "MigrateApp", FakeApp)
    monkeypatch.setattr(sys, "argv", ["linux-handoff", "--fresh", "--resume", "--selection", "rel.json"])
    monkeypatch.chdir(tmp_path)
    A.main()
    assert seen == {"path": str(tmp_path / "rel.json"), "fresh": True, "resume": True, "dry": False}


def test_forget_deletes_and_exits_without_app(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    p = tmp_path / "xdg" / "linux-handoff" / "selection.json"
    p.parent.mkdir(parents=True)
    p.write_text("{}")

    class Boom:
        def __init__(self, **kw):
            raise AssertionError("app must not start")
    import linux_handoff.app as appmod
    monkeypatch.setattr(appmod, "MigrateApp", Boom)
    monkeypatch.setattr(sys, "argv", ["linux-handoff", "--forget"])
    A.main()
    assert not p.exists()
