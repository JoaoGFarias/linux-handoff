import linux_handoff.theme as T


def test_alias():
    assert T.omarchy_theme is T.build_theme


def test_missing_file_falls_back(tmp_path):
    th = T.build_theme(str(tmp_path / "nope.toml"))
    assert th.name == "omarchy" and th.primary and th.background


def test_garbage_file_falls_back(tmp_path):
    p = tmp_path / "c.toml"
    p.write_bytes(b"\xff\xfe\x00 not toml [[")
    assert T.build_theme(str(p)).background == T.build_theme(str(tmp_path / "x")).background


def test_wrong_types_ignored(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text('accent = 5\nbackground = "javascript:evil"\nforeground = "#112233"\n')
    th = T.build_theme(str(p))
    assert th.foreground == "#112233"
    assert th.background == T.build_theme(str(tmp_path / "x")).background


def test_loads_when_present(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text('accent = "#aabbcc"\nbackground = "#000000"\n')
    th = T.build_theme(str(p))
    assert th.primary == "#aabbcc" and th.background == "#000000"
