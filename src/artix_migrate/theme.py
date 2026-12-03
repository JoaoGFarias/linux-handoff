"""Build a Textual theme from the live Omarchy palette when present, else a built-in dark one.

Purely cosmetic: the app works the same on any distro; a missing, unreadable or garbage
colors.toml just means the default palette.
"""
import os
import re
import tomllib

from textual.theme import Theme

PATH = os.path.expanduser("~/.local/state/omarchy/current/theme/colors.toml")
_HEX = re.compile(r"#[0-9a-fA-F]{6}")


def build_theme(path: str | None = None) -> Theme:
    try:
        with open(path or PATH, "rb") as f:
            c = tomllib.load(f)
    except Exception:  # noqa: BLE001 - cosmetic: any problem means "use the defaults"
        c = {}
    if not isinstance(c, dict):
        c = {}

    def g(key: str, default: str) -> str:
        v = c.get(key)
        return v if isinstance(v, str) and _HEX.fullmatch(v) else default

    return Theme(
        name="omarchy",
        primary=g("accent", "#e68e0d"),
        secondary=g("bright_blue", "#f59e0b"),
        accent=g("accent", "#e68e0d"),
        foreground=g("foreground", "#bebebe"),
        background=g("background", "#121212"),
        surface=g("lighter_background", "#1e1e1e"),
        panel=g("selection", "#2a2a2a"),
        success="#8ec07c",
        warning="#e6b450",
        error=g("red", "#D35F5F"),
        dark=c.get("mode", "dark") != "light",
        variables={"muted": g("light_foreground", "#8a8a8d"), "faint": g("dark_foreground", "#555555")},
    )


omarchy_theme = build_theme   # backwards-compatible name
