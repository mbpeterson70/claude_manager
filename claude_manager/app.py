"""`claude-manager`: TUI listing Claude Code sessions running in tmux."""

from __future__ import annotations

import os
import textwrap
import time

from rich.console import Group
from rich.panel import Panel
from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.widget import Widget
from textual.widgets import Static

from . import state, tmux

PREVIEW_LINES = 6

COLORS = {
    "working": "dodger_blue1",
    "waiting": "red1",
    "unchecked": "yellow1",
    "checked": "green3",
    "ended": "grey50",
    "unknown": "grey50",
}
LABELS = {
    "working": "working",
    "waiting": "needs input",
    "unchecked": "done",
    "checked": "done ✓",
    "ended": "exited",
    "unknown": "no data",
}


def ago(ts: float | None) -> str:
    if not ts:
        return "—"
    s = int(max(0, time.time() - ts))
    if s < 60:
        return f"{s}s"
    m = s // 60
    if m < 60:
        return f"{m}m"
    h, m = divmod(m, 60)
    if h < 24:
        return f"{h}h {m:02d}m"
    return f"{h // 24}d {h % 24}h"


def tail_wrapped(text: str, width: int, n: int) -> list[str]:
    lines: list[str] = []
    for raw in text.strip().splitlines():
        if not raw.strip():
            continue
        lines.extend(textwrap.wrap(raw, width=max(10, width)) or [""])
    return lines[-n:]


class SessionRow(Widget):
    DEFAULT_CSS = """
    SessionRow { height: auto; padding: 0 1; }
    SessionRow.-selected { background: $boost; }
    """

    def __init__(self, session: str) -> None:
        super().__init__()
        self.session_name = session
        self.info: dict = {}
        self.selected = False

    def set_info(self, info: dict) -> None:
        self.info = info
        self.refresh(layout=True)

    def set_selected(self, selected: bool) -> None:
        self.selected = selected
        self.set_class(selected, "-selected")
        self.refresh(layout=True)

    def render(self):
        status = state.display_status(self.info)
        color = COLORS[status]
        short = self.session_name.removeprefix(state.SESSION_PREFIX)

        header = Text(no_wrap=True, overflow="ellipsis")
        header.append("▶ " if self.selected else "  ", style="bold")
        header.append("● ", style=color)
        header.append(f"{short:<28}", style=f"bold {color}")
        header.append(f"{LABELS[status]:<12}", style=color)
        ts = self.info.get("last_response_at")
        header.append(f"{ago(ts) + ' ago' if ts else '—':>12}", style="dim")
        if not self.selected:
            return header

        if status == "waiting":
            body = self.info.get("waiting_message") or "Waiting for input"
        elif status == "working":
            body = f"(working for {ago(self.info.get('working_since'))})\n" + (
                self.info.get("last_message") or ""
            )
        else:
            body = self.info.get("last_message") or "(no response recorded yet)"
        width = (self.size.width or 80) - 8
        preview = Text("\n".join(tail_wrapped(body, width, PREVIEW_LINES)), style=color)
        return Group(header, Panel(preview, border_style=color, padding=(0, 1)))


class ManagerApp(App):
    TITLE = "claude-manager"
    CSS = """
    #title { height: 1; padding: 0 1; background: $panel; text-style: bold; }
    #list { height: 1fr; }
    #help { height: 1; padding: 0 1; color: $text-muted; }
    #empty { padding: 1 2; color: $text-muted; }
    """
    BINDINGS = [
        Binding("up,k", "move(-1)", "Up", priority=True),
        Binding("down,j", "move(1)", "Down", priority=True),
        Binding("enter,right,l", "enter_session", "Enter", priority=True),
        Binding("q,ctrl+c", "quit", "Quit", priority=True),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.rows: list[SessionRow] = []
        self.index = 0

    def compose(self) -> ComposeResult:
        yield Static("Claude sessions", id="title")
        scroll = VerticalScroll(id="list")
        scroll.can_focus = False
        yield scroll
        yield Static("↑/↓ move · enter/→ attach · q quit", id="help")

    async def on_mount(self) -> None:
        await self.refresh_sessions()
        self.set_interval(1.0, self.refresh_sessions)

    async def refresh_sessions(self) -> None:
        names = tmux.list_claude_sessions()
        state.prune(set(names))
        if names != [r.session_name for r in self.rows]:
            await self._rebuild(names)
        for row in self.rows:
            row.set_info(state.load(row.session_name))

    async def _rebuild(self, names: list[str]) -> None:
        current = self.rows[self.index].session_name if self.rows else None
        container = self.query_one("#list", VerticalScroll)
        await container.remove_children()
        self.rows = [SessionRow(n) for n in names]
        if self.rows:
            await container.mount_all(self.rows)
        else:
            await container.mount(Static("No tmux sessions named claude-*", id="empty"))
        self.index = names.index(current) if current in names else min(self.index, max(0, len(names) - 1))
        self._apply_selection()

    def _apply_selection(self) -> None:
        for i, row in enumerate(self.rows):
            row.set_selected(i == self.index)
        if self.rows:
            self.call_after_refresh(
                self.query_one("#list", VerticalScroll).scroll_to_widget, self.rows[self.index]
            )

    def action_move(self, delta: int) -> None:
        if self.rows:
            self.index = max(0, min(len(self.rows) - 1, self.index + delta))
            self._apply_selection()

    def action_enter_session(self) -> None:
        if not self.rows:
            return
        name = self.rows[self.index].session_name
        state.mark_checked(name)
        if tmux.inside_tmux():
            tmux.switch_to(name)
        else:
            self.exit(name)


def main() -> None:
    import sys

    if len(sys.argv) > 1:
        from . import install

        cmd = sys.argv[1]
        if cmd in ("install", "uninstall"):
            getattr(install, cmd)()
            return
        sys.exit("usage: claude-manager [install|uninstall]")

    target = ManagerApp().run()
    if target:
        os.execvp("tmux", ["tmux", "attach-session", "-t", f"={target}"])


if __name__ == "__main__":
    main()
