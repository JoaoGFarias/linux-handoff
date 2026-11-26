from textual.widgets import Static

STEPS = ("Connect", "Scan", "Choose", "Transfer", "Finish")


class StepBar(Static):
    """Wizard breadcrumb: ● done / current  ○ upcoming. `StepBar(2)` = on 'Scan' (0-based)."""
    DEFAULT_CSS = """
    StepBar { height: 3; content-align: center middle; text-align: center; background: $surface;
              color: $text-muted; border-bottom: tall $panel; }
    """

    def __init__(self, current: int, **kw):
        parts = []
        for i, name in enumerate(STEPS):
            if i < current:
                parts.append(f"[$success]✓ {name}[/]")
            elif i == current:
                parts.append(f"[b $primary]● {name}[/]")
            else:
                parts.append(f"[dim]○ {name}[/]")
        super().__init__("  [dim]──[/]  ".join(parts), **kw)
