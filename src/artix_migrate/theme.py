"""Build a Textual theme from the live Omarchy palette so the TUI matches the desktop."""
import os
import tomllib

from textual.theme import Theme

PATH = os.path.expanduser("~/.local/state/omarchy/current/theme/colors.toml")


def omarchy_theme() -> Theme:
    try:
        with open(PATH, "rb") as f:
            c = tomllib.load(f)
    except Exception:
        c = {}
    g = c.get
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
        dark=g("mode", "dark") != "light",
        variables={"muted": g("light_foreground", "#8a8a8d"), "faint": g("dark_foreground", "#555555")},
    )
