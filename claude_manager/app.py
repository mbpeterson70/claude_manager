"""`cm`: TUI listing Claude Code sessions running in tmux."""

from __future__ import annotations

import os
import sys
import textwrap
import time

from rich.panel import Panel
from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.widget import Widget
from textual.widgets import Static

from . import config, eta, pickers, prefs, procs, state, tmux

COLORS = {
    "working": "dodger_blue1",
    "background": "dodger_blue1",
    "waiting": "red1",
    "unchecked": "yellow1",
    "checked": "green3",
    "ended": "grey50",
    "unknown": "grey50",
}
LABELS = {
    "working": "working",
    "background": "bg running",
    "waiting": "needs input",
    "unchecked": "done",
    "checked": "done ✓",
    "ended": "exited",
    "unknown": "no data",
}


def label(status: str, info: dict) -> str:
    if status == "background":
        return f"bg ×{info.get('bg_shells', 0)}"
    return LABELS[status]


def fmt_minutes(m: float) -> str:
    m = int(round(m))
    return f"{m}m" if m < 60 else f"{m // 60}h {m % 60:02d}m"


def eta_left(info: dict) -> str | None:
    """Countdown from the latest estimate, or None if there isn't one for the current request."""
    minutes, at = info.get("eta_minutes"), info.get("eta_at")
    if minutes is None or not at or (info.get("working_since") or 0) > at:
        return None
    left = minutes - (time.time() - at) / 60
    if left >= 1:
        return f"~{fmt_minutes(left)} left"
    return "~<1m left" if left > -1 else f"over by {fmt_minutes(-left)}"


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


def head_wrapped(text: str, width: int, n: int) -> list[str]:
    """First n display lines of text (blank lines dropped), with … if anything was cut."""
    lines: list[str] = []
    for raw in text.strip().splitlines():
        if raw.strip():
            lines.extend(textwrap.wrap(raw, width=max(10, width)) or [""])
        if len(lines) > n:
            break
    if len(lines) > n:
        lines = lines[:n]
        lines[-1] = lines[-1][: max(0, width - 2)] + " …"
    return lines


class SessionRow(Widget):
    DEFAULT_CSS = """
    SessionRow { height: 1; padding: 0 1; }
    SessionRow.-selected { background: $boost; }
    """

    def __init__(self, session: str) -> None:
        super().__init__()
        self.session_name = session
        self.info: dict = {}
        self.selected = False

    def set_info(self, info: dict) -> None:
        self.info = info
        self.refresh()

    def set_selected(self, selected: bool) -> None:
        self.selected = selected
        self.set_class(selected, "-selected")
        self.refresh()

    def render(self):
        status = state.display_status(self.info)
        color = COLORS[status]
        text = Text(no_wrap=True, overflow="ellipsis")
        text.append("▶ " if self.selected else "  ", style="bold")
        text.append("● ", style=color)
        text.append(f"{self.session_name.removeprefix(state.SESSION_PREFIX):<28}", style=f"bold {color}")
        text.append(f"{label(status, self.info):<12}", style=color)
        text.append(f"{self.info.get('_eta') or '':<16}", style=color)
        ts = self.info.get("last_response_at")
        text.append(f"{ago(ts) + ' ago' if ts else '—':>12}", style="dim")
        return text


class DetailPanel(Widget):
    """Start of the highlighted session's latest reply, shown under the table."""

    DEFAULT_CSS = "DetailPanel { height: auto; padding: 0 1; margin-top: 1; }"

    def __init__(self, preview_lines: int) -> None:
        super().__init__()
        self.preview_lines = preview_lines
        self.session: str | None = None
        self.info: dict = {}

    def show(self, session: str | None, info: dict) -> None:
        self.session, self.info = session, info
        self.refresh(layout=True)

    def render(self):
        if not self.session:
            return Text("")
        status = state.display_status(self.info)
        color = COLORS[status]
        reply = self.info.get("last_message") or "(no response recorded yet)"
        if status == "waiting":
            body = f"⚠ {self.info.get('waiting_message') or 'Waiting for input'}\n\n{reply}"
        elif status == "working":
            body = f"(working for {ago(self.info.get('working_since'))}; previous reply:)\n{reply}"
        else:
            body = reply
        if self.info.get("_eta_detail"):
            body = f"⏱ {self.info['_eta_detail']}\n\n{body}"
        width = (self.size.width or 80) - 6
        lines = head_wrapped(body, width, self.preview_lines)
        title = Text.assemble(
            (f" {self.session.removeprefix(state.SESSION_PREFIX)} ", f"bold {color}"),
            (f"· {label(status, self.info)} ", color),
        )
        cwd = self.info.get("cwd")
        subtitle = Text(f" {pickers.short(cwd)} ", style="dim") if cwd else None
        return Panel(
            Text("\n".join(lines), style=color),
            title=title, title_align="left", subtitle=subtitle, subtitle_align="right",
            border_style=color, padding=(0, 1),
        )


class MainScreen(Screen):
    CSS = """
    #title { height: 1; padding: 0 1; background: $panel; text-style: bold; }
    #list { height: auto; max-height: 60%; }
    #help { height: 1; padding: 0 1; color: $text-muted; dock: bottom; }
    #empty { padding: 1 2; color: $text-muted; }
    """
    BINDINGS = [
        Binding("up,k", "move(-1)", "Up", priority=True),
        Binding("down,j", "move(1)", "Down", priority=True),
        Binding("enter,right,l", "enter_session", "Attach", priority=True),
        Binding("u", "mark_unseen", "Mark unseen"),
        Binding("t", "ask_eta", "Time estimate"),
        Binding("m", "open_menu", "Menu"),
        Binding("n", "new_session", "New"),
        Binding("r", "resume_session", "Resume"),
        Binding("f", "fork_session", "Fork"),
        Binding("q,ctrl+c", "app.quit", "Quit", priority=True),
    ]

    def __init__(self, cfg: dict) -> None:
        super().__init__()
        self.cfg = cfg
        self.rows: list[SessionRow] = []
        self.index = 0  # -1 = the Menu tab
        self.eta_inflight: set[str] = set()

    def compose(self) -> ComposeResult:
        yield Static(id="title")
        scroll = VerticalScroll(id="list")
        scroll.can_focus = False
        yield scroll
        yield DetailPanel(int(self.cfg["preview_lines"]))
        yield Static(
            "↑/↓ move · enter/→ attach · u unseen · t eta · n new · r resume · f fork · m menu · q quit", id="help"
        )

    async def on_mount(self) -> None:
        await self.refresh_sessions()
        self._apply_selection()
        self.set_interval(1.0, self.refresh_sessions)

    # -------------------------------------------------- table

    async def refresh_sessions(self) -> None:
        names = tmux.list_claude_sessions()
        state.prune(set(names))
        if names != [r.session_name for r in self.rows]:
            await self._rebuild(names)
        table = procs.ProcTable()
        for row in self.rows:
            info = state.load(row.session_name)
            info["bg_shells"] = table.background_shells(info.get("claude_pid"))
            self._maybe_ask_eta(row.session_name, info)
            info["_eta"], info["_eta_detail"] = self._eta_text(row.session_name, info)
            row.set_info(info)
        self._update_detail()

    async def _rebuild(self, names: list[str], select: str | None = None) -> None:
        row = self.current_row()
        current = select or (row.session_name if row else None)
        container = self.query_one("#list", VerticalScroll)
        await container.remove_children()
        self.rows = [SessionRow(n) for n in names]
        if self.rows:
            await container.mount_all(self.rows)
        else:
            await container.mount(Static("No tmux sessions named claude-* (press n to start one)", id="empty"))
        if current in names:
            self.index = names.index(current)
        elif self.index >= 0:
            self.index = min(self.index, max(0, len(names) - 1))
        self._apply_selection()

    def _apply_selection(self) -> None:
        tab = Text(" ☰ Menu ", style="reverse bold" if self.index == -1 else "bold")
        self.query_one("#title", Static).update(Text.assemble(tab, "   Claude sessions"))
        for i, row in enumerate(self.rows):
            row.set_selected(i == self.index)
        if self.current_row():
            self.call_after_refresh(
                self.query_one("#list", VerticalScroll).scroll_to_widget, self.rows[self.index]
            )
        self._update_detail()

    def _update_detail(self) -> None:
        row = self.current_row()
        self.query_one(DetailPanel).show(row.session_name if row else None, row.info if row else {})

    def current_row(self) -> SessionRow | None:
        return self.rows[self.index] if 0 <= self.index < len(self.rows) else None

    def action_move(self, delta: int) -> None:
        if self.rows:
            self.index = max(-1, min(len(self.rows) - 1, self.index + delta))
        else:
            self.index = -1
        self._apply_selection()

    def action_enter_session(self) -> None:
        if self.index == -1:
            self.action_open_menu()
        elif row := self.current_row():
            self.go_to(row.session_name)

    def action_mark_unseen(self) -> None:
        row = self.current_row()
        if not row:
            return
        if state.mark_unseen(row.session_name):
            row.set_info(state.load(row.session_name))
            self._update_detail()
        else:
            short = row.session_name.removeprefix(state.SESSION_PREFIX)
            self.notify(f"{short} isn't finished, so there's nothing to mark.", timeout=3)

    def action_open_menu(self) -> None:
        self.app.push_screen(MenuScreen(self.app.prefs), lambda _: self.call_later(self.refresh_sessions))

    # -------------------------------------------------- time estimates

    def _eta_enabled(self) -> bool:
        return bool(self.app.prefs.get("eta_enabled"))

    def _maybe_ask_eta(self, session: str, info: dict, force: bool = False) -> bool:
        """Start an estimate request if one is due (or forced). Returns True if started."""
        if session in self.eta_inflight or not (force or self._eta_enabled()):
            return False
        if state.display_status(info) not in (("working", "background", "waiting") if force else ("working", "background")):
            return False
        sid, cwd = info.get("session_id"), info.get("cwd")
        if not sid or not cwd:
            return False
        now = time.time()
        since = info.get("working_since") or now
        if not force:
            last = info.get("eta_asked_at")
            if last and last >= since:
                if now - last < float(self.cfg["eta_interval_minutes"]) * 60:
                    return False
            elif now - since < float(self.cfg["eta_first_after_seconds"]):
                return False
        self.eta_inflight.add(session)
        self.run_worker(self._run_eta(session, sid, cwd, since), group="eta")
        return True

    async def _run_eta(self, session: str, sid: str, cwd: str, since: float) -> None:
        try:
            with state.edit(session) as s:
                s["eta_asked_at"] = time.time()
            result = await eta.ask(sid, cwd, since)
            if tmux.session_exists(session):
                with state.edit(session) as s:
                    s.update(result)
                    if result.get("eta_minutes") is not None:
                        s["eta_at"] = time.time()
        finally:
            self.eta_inflight.discard(session)

    def _eta_text(self, session: str, info: dict) -> tuple[str | None, str | None]:
        """(short text for the row, longer line for the detail panel)."""
        if not self._eta_enabled() or state.display_status(info) not in ("working", "background", "waiting"):
            return None, None
        asking = session in self.eta_inflight
        if left := eta_left(info):
            detail = f"{left} · {info.get('eta_reason') or ''} (estimated {ago(info.get('eta_at'))} ago)"
            return left + (" …" if asking else ""), detail + (" · re-asking…" if asking else "")
        if asking:
            return "asking…", "Asking Claude for a time estimate…"
        since = info.get("working_since") or 0
        if info.get("eta_error") and (info.get("eta_asked_at") or 0) >= since:
            return "eta ?", f"Couldn't get an estimate: {info['eta_error']}"
        return None, None

    def action_ask_eta(self) -> None:
        row = self.current_row()
        if not row:
            return
        short = row.session_name.removeprefix(state.SESSION_PREFIX)
        if not self._eta_enabled():
            self.notify("Time estimates are off (press m to turn them on).", timeout=3)
        elif row.session_name in self.eta_inflight:
            self.notify(f"Already asking {short}…", timeout=3)
        elif not self._maybe_ask_eta(row.session_name, row.info, force=True):
            self.notify(f"{short} isn't working on anything to estimate.", timeout=3)
        else:
            row.info["_eta"], row.info["_eta_detail"] = self._eta_text(row.session_name, row.info)
            row.refresh()
            self._update_detail()

    def go_to(self, session: str) -> None:
        state.mark_checked(session)
        if tmux.inside_tmux():
            tmux.switch_to(session)
        else:
            self.app.exit(session)

    # -------------------------------------------------- n / r / f

    def _dir_picker(self, title: str) -> pickers.DirPicker:
        return pickers.DirPicker(title, list(self.cfg["search_roots"]), int(self.cfg["search_depth"]))

    @work(exclusive=True)
    async def action_new_session(self) -> None:
        directory = await self.app.push_screen_wait(self._dir_picker("New Claude session: choose a folder"))
        if not directory:
            return
        name = await self.app.push_screen_wait(
            pickers.NamePrompt("Name the new session", default=os.path.basename(directory),
                               detail=f"in {pickers.short(directory)}")
        )
        if name:
            await self.launch(name, directory, ["claude", "--name", name])

    @work(exclusive=True)
    async def action_resume_session(self) -> None:
        directory = await self.app.push_screen_wait(self._dir_picker("Resume a Claude session: choose its folder"))
        if not directory:
            return
        past = await self.app.push_screen_wait(pickers.SessionPicker(directory))
        if past is None:
            return
        if past == pickers.OWN_PICKER:
            default, command = os.path.basename(directory), ["claude", "--resume"]
        else:
            default = past.title if past.named else os.path.basename(directory)
            command = ["claude", "--resume", past.session_id]
        name = await self.app.push_screen_wait(
            pickers.NamePrompt("Name the tmux session", default=default,
                               detail=f"in {pickers.short(directory)}")
        )
        if name:
            await self.launch(name, directory, command)

    @work(exclusive=True)
    async def action_fork_session(self) -> None:
        row = self.current_row()
        if not row:
            return
        info = state.load(row.session_name)
        short = row.session_name.removeprefix(state.SESSION_PREFIX)
        directory = info.get("cwd") or tmux.pane_path(row.session_name)
        if not directory:
            self.notify(f"Can't tell which folder {short} is in.", severity="error")
            return
        target = info.get("session_id") or short  # session id is exact; name is a fallback
        name = await self.app.push_screen_wait(
            pickers.NamePrompt(f"Fork {short}: name the new session", default=f"{short}-fork",
                               detail=f"in {pickers.short(directory)}")
        )
        if name:
            await self.launch(name, directory,
                              ["claude", "--resume", target, "--fork-session", "--name", name])

    async def launch(self, name: str, directory: str, command: list[str]) -> None:
        session = state.SESSION_PREFIX + name
        if not tmux.new_session(session, directory, command):
            self.notify(f"Couldn't create tmux session {session}", severity="error")
            return
        await self._rebuild(tmux.list_claude_sessions(), select=session)
        self.go_to(session)


class MenuScreen(ModalScreen[None]):
    """Drop-down settings menu. Each entry in prefs.TOGGLES is an on/off option."""

    DEFAULT_CSS = """
    MenuScreen { align: left top; background: $background 40%; }
    #menu { width: 72; height: auto; margin: 1 0 0 1; padding: 0 1;
            border: round $accent; background: $surface; }
    """
    BINDINGS = [
        Binding("up,k", "move(-1)", priority=True),
        Binding("down,j", "move(1)", priority=True),
        Binding("enter,space,right,l", "toggle", priority=True),
        Binding("escape,m,q,left,h", "close", priority=True),
    ]

    def __init__(self, current: dict) -> None:
        super().__init__()
        self.current = current
        self.keys = list(prefs.TOGGLES)
        self.index = 0

    def compose(self) -> ComposeResult:
        yield Static(id="menu")

    def on_mount(self) -> None:
        self._draw()

    def _draw(self) -> None:
        text = Text("Menu\n", style="bold")
        for i, key in enumerate(self.keys):
            _, name, desc = prefs.TOGGLES[key]
            on = bool(self.current.get(key))
            sel = i == self.index
            text.append("▶ " if sel else "  ", style="bold")
            text.append("[x] " if on else "[ ] ", style="green3" if on else "grey50")
            text.append(f"{name:<24}", style="bold reverse" if sel else "bold")
            text.append("on\n" if on else "off\n", style="green3" if on else "grey50")
            text.append(f"    {desc}\n", style="dim")
        text.append("\nenter toggle · esc close", style="dim")
        self.query_one("#menu", Static).update(text)

    def action_move(self, delta: int) -> None:
        self.index = max(0, min(len(self.keys) - 1, self.index + delta))
        self._draw()

    def action_toggle(self) -> None:
        key = self.keys[self.index]
        self.current[key] = not self.current.get(key)
        prefs.save(self.current)
        self._draw()

    def action_close(self) -> None:
        self.dismiss(None)


class ManagerApp(App):
    TITLE = "claude-manager"

    def __init__(self) -> None:
        super().__init__()
        self.cfg = config.load()
        self.prefs = prefs.load()

    def on_mount(self) -> None:
        self.push_screen(MainScreen(self.cfg))


def main() -> None:
    if len(sys.argv) > 1:
        from . import install

        cmd = sys.argv[1]
        if cmd in ("install", "uninstall"):
            getattr(install, cmd)()
            return
        sys.exit("usage: cm [install|uninstall]")

    target = ManagerApp().run()
    if target:
        os.execvp("tmux", ["tmux", "attach-session", "-t", f"={target}"])


if __name__ == "__main__":
    main()
