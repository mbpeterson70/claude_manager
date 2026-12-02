"""`cm`: TUI listing Claude Code sessions running in tmux."""

from __future__ import annotations

import os
import re
import sys
import textwrap
import time

from rich.panel import Panel
from rich.rule import Rule
from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.widget import Widget
from textual.widgets import Static

from . import config, eta, pickers, pins, prefs, procs, projects, state, tmux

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


SORTS = {"name": "name", "used": "last used"}
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


class SortBar(Widget):
    """Selectable row under the Menu tab: ←/→ picks how every section is ordered."""

    DEFAULT_CSS = """
    SortBar { height: 1; padding: 0 1; }
    SortBar.-selected { background: $boost; }
    """

    def __init__(self, sort: str) -> None:
        super().__init__()
        self.sort = sort
        self.selected = False

    def set_selected(self, selected: bool) -> None:
        self.selected = selected
        self.set_class(selected, "-selected")
        self.refresh()

    def render(self):
        text = Text(no_wrap=True, overflow="ellipsis")
        text.append("▶ " if self.selected else "  ", style="bold")
        text.append("Sort by  ", style="dim")
        if self.selected:
            text.append("← ", style="bold")
        for key, name in SORTS.items():
            on = key == self.sort
            text.append(f" {name} ", style="reverse bold" if on else "dim")
            text.append(" ")
        if self.selected:
            text.append("→", style="bold")
        return text


class RecentHeader(Widget):
    """Selectable divider that expands/collapses the Recent (not running) list."""

    DEFAULT_CSS = """
    RecentHeader { height: 1; padding: 0 1; margin-top: 1; }
    RecentHeader.-selected { background: $boost; }
    """

    def __init__(self, count: int, expanded: bool) -> None:
        super().__init__()
        self.count, self.expanded = count, expanded
        self.selected = False

    def set_selected(self, selected: bool) -> None:
        self.selected = selected
        self.set_class(selected, "-selected")
        self.refresh()

    def render(self):
        text = Text(no_wrap=True, overflow="ellipsis")
        text.append("▶ " if self.selected else "  ", style="bold")
        text.append(("▾ " if self.expanded else "▸ ") + f"Recent sessions ({self.count})", style="bold")
        text.append("  not running ", style="dim")
        text.append("─" * max(0, self.size.width - text.cell_len - 2), style="grey50")
        return text


class RecentRow(Widget):
    DEFAULT_CSS = """
    RecentRow { height: 1; padding: 0 1; }
    RecentRow.-selected { background: $boost; }
    """

    def __init__(self, recent: projects.RecentSession) -> None:
        super().__init__()
        self.recent = recent
        self.selected = False

    def set_selected(self, selected: bool) -> None:
        self.selected = selected
        self.set_class(selected, "-selected")
        self.refresh()

    def render(self):
        r = self.recent
        text = Text(no_wrap=True, overflow="ellipsis")
        text.append("▶ " if self.selected else "  ", style="bold")
        text.append("○ ", style="grey50")
        text.append(f"{r.title[:27]:<28}", style="bold" if r.named else "italic")
        text.append(f"{pickers.short(r.cwd or '?')[-26:]:<28}", style="dim")
        ts = projects.last_used(r)
        text.append(f"used {ago(ts) + ' ago' if ts else '—'}", style="dim")
        return text


class DetailPanel(Widget):
    """Start of the highlighted session's latest reply, shown under the table."""

    DEFAULT_CSS = "DetailPanel { height: auto; padding: 0 1; margin-top: 1; }"

    def __init__(self, preview_lines: int) -> None:
        super().__init__()
        self.preview_lines = preview_lines
        self.session: str | None = None
        self.info: dict = {}
        self.recent: projects.RecentSession | None = None
        self.hint: str | None = None

    def show(self, session: str | None, info: dict) -> None:
        self.session, self.info, self.recent, self.hint = session, info, None, None
        self.refresh(layout=True)

    def show_recent(self, recent: projects.RecentSession | None, hint: str | None = None) -> None:
        self.session, self.info, self.recent, self.hint = None, {}, recent, hint
        self.refresh(layout=True)

    def _render_recent(self):
        r = self.recent
        times = (f"last prompt {ago(r.last_prompt_at) + ' ago' if r.last_prompt_at else 'unknown'} · "
                 f"last attached {ago(r.last_attached_at) + ' ago' if r.last_attached_at else 'unknown'}")
        body = f"{times}\nenter resume · f fork\n\n{r.last_reply or '(no reply recorded)'}"
        lines = head_wrapped(body, (self.size.width or 80) - 6, self.preview_lines)
        return Panel(
            Text("\n".join(lines), style="grey70"),
            title=Text(f" {r.title[:60]} · not running ", style="bold"), title_align="left",
            subtitle=Text(f" {pickers.short(r.cwd or '?')} ", style="dim"), subtitle_align="right",
            border_style="grey50", padding=(0, 1),
        )

    def render(self):
        if self.recent:
            return self._render_recent()
        if self.hint:
            return Text(self.hint, style="dim")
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
        if status in ("checked", "unchecked") and self.info.get("bg_untracked"):
            n = self.info["bg_untracked"]
            body = (f"(+{n} leftover shell{'s' if n > 1 else ''} Claude isn't tracking still running; "
                    "not counted as work)\n\n" + body)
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
    .section { height: 1; padding: 0 1; }
    """
    BINDINGS = [
        Binding("up,k", "move(-1)", "Up", priority=True),
        Binding("down,j", "move(1)", "Down", priority=True),
        Binding("enter", "enter_session", "Attach", priority=True),
        Binding("right,l", "open_actions", "Actions", priority=True),
        Binding("p", "toggle_pin", "Pin"),
        Binding("d", "close_session", "Close"),
        Binding("u", "mark_unseen", "Mark unseen"),
        Binding("t", "ask_eta", "Time estimate"),
        Binding("m", "open_menu", "Menu"),
        Binding("n", "new_session", "New"),
        Binding("r", "resume_session", "Resume"),
        Binding("f", "fork_session", "Fork"),
        Binding("left,h", "left", "Left", priority=True),
        Binding("q,ctrl+c", "app.quit", "Quit", priority=True),
    ]

    def __init__(self, cfg: dict) -> None:
        super().__init__()
        self.cfg = cfg
        self.rows: list[SessionRow] = []  # running sessions
        self.items: list[Widget] = []  # everything selectable, in screen order (index points here)
        self.recent_all: list[projects.RecentSession] = []
        self.recent_header: RecentHeader | None = None
        self.sort_bar: SortBar | None = None
        self.recent_rows: list[RecentRow] = []
        self.live_ids: set[str] = set()
        self.index = 1  # -1 = the Menu tab, 0 = the sort bar; start on the first session
        self.eta_inflight: set[str] = set()
        self.shown_layout: tuple = ()  # (ordered names, number pinned) currently on screen

    def compose(self) -> ComposeResult:
        yield Static(id="title")
        scroll = VerticalScroll(id="list")
        scroll.can_focus = False
        yield scroll
        yield DetailPanel(int(self.cfg["preview_lines"]))
        yield Static(
            "↑/↓ move · enter attach · → actions · p pin · d close · u unseen · t eta · n new · r resume · f fork · m menu · q quit", id="help"
        )

    async def on_mount(self) -> None:
        await self.refresh_sessions()
        self._apply_selection()
        self.set_interval(1.0, self.refresh_sessions)
        self.load_recent()
        self.set_interval(30.0, self.load_recent)

    # -------------------------------------------------- table

    async def refresh_sessions(self) -> None:
        names = tmux.list_claude_sessions()
        state.prune(set(names))
        self.live_ids = {sid for n in names if (sid := state.load(n).get("session_id"))}
        if self._layout(names) != self.shown_layout:
            await self._rebuild(names)
        for r in self.recent_rows:
            r.refresh()  # "prompted 3m ago" ticks
        table = procs.ProcTable()
        for row in self.rows:
            info = state.load(row.session_name)
            info["bg_shells"], info["bg_untracked"] = table.background_shells(
                info.get("claude_pid"), info.get("bg_tasks")
            )
            self._maybe_ask_eta(row.session_name, info)
            info["_eta"], info["_eta_detail"] = self._eta_text(row.session_name, info)
            row.set_info(info)
        self._update_detail()

    # ---- recent (not running) sessions

    @work(thread=True, exclusive=True, group="recent")
    def load_recent(self) -> None:
        running = set(self.live_ids)
        table = procs.ProcTable()
        for pid, args in table.args.items():
            if table.is_claude(pid):
                running.update(UUID_RE.findall(args))  # e.g. `claude --resume <id>` outside tmux
        found = projects.recent_sessions(running, int(self.cfg["recent_limit"]))
        self.app.call_from_thread(setattr, self, "recent_all", found)

    def _sort(self) -> str:
        return "used" if self.app.prefs.get("sort") == "used" else "name"

    def _recent_expanded(self) -> bool:
        return bool(self.app.prefs.get("recent_expanded"))

    def recent_shown(self) -> list[projects.RecentSession]:
        live = [r for r in self.recent_all if r.session_id not in self.live_ids]
        return projects.sort_recent(live, self._sort(), int(self.cfg["recent_limit"]))

    # ---- layout

    def _layout(self, names: list[str]) -> tuple:
        if self._sort() == "used":
            def used(n: str) -> float:
                s = state.load(n)
                return max(s.get("working_since") or 0, s.get("last_attached_at") or 0)
            names = sorted(names, key=used, reverse=True)
        pinned = pins.load()
        top = [n for n in names if n in pinned]
        recent = tuple(r.session_id for r in self.recent_shown())
        return (tuple(top + [n for n in names if n not in pinned]), len(top),
                recent, self._recent_expanded(), self._sort())

    @staticmethod
    def _key(item: Widget | None) -> str | None:
        if isinstance(item, SessionRow):
            return item.session_name
        if isinstance(item, RecentHeader):
            return "@recent"
        if isinstance(item, SortBar):
            return "@sort"
        if isinstance(item, RecentRow):
            return "@r:" + item.recent.session_id
        return None

    async def _rebuild(self, names: list[str], select: str | None = None) -> None:
        current = select or self._key(self.current_item())
        self.shown_layout = self._layout(names)
        names, n_pinned = list(self.shown_layout[0]), self.shown_layout[1]
        container = self.query_one("#list", VerticalScroll)
        await container.remove_children()
        self.rows = [SessionRow(n) for n in names]
        self.sort_bar = SortBar(self._sort())
        widgets: list[Widget] = list(self.rows)
        if n_pinned:
            widgets.insert(0, Static(Rule("Pinned", align="left", style="grey50"), classes="section"))
            widgets.insert(n_pinned + 1, Static(Rule("Other sessions", align="left", style="grey50"), classes="section"))
        if not self.rows:
            widgets.append(Static("No tmux sessions named claude-* (press n to start one)", id="empty"))
        recent = self.recent_shown()
        self.recent_header = RecentHeader(len(recent), self._recent_expanded())
        self.recent_rows = [RecentRow(r) for r in recent] if self._recent_expanded() else []
        widgets = [self.sort_bar, *widgets, self.recent_header, *self.recent_rows]
        await container.mount_all(widgets)
        self.items = [self.sort_bar, *self.rows, self.recent_header, *self.recent_rows]
        keys = [self._key(i) for i in self.items]
        if current in keys:
            self.index = keys.index(current)
        elif self.index >= 0:
            self.index = min(self.index, len(self.items) - 1)
        self._apply_selection()

    def _apply_selection(self) -> None:
        tab = Text(" ☰ Menu ", style="reverse bold" if self.index == -1 else "bold")
        self.query_one("#title", Static).update(Text.assemble(tab, "   Claude sessions"))
        for i, item in enumerate(self.items):
            item.set_selected(i == self.index)
        if item := self.current_item():
            self.call_after_refresh(self.query_one("#list", VerticalScroll).scroll_to_widget, item)
        self._update_detail()

    def _update_detail(self) -> None:
        panel = self.query_one(DetailPanel)
        item = self.current_item()
        if isinstance(item, RecentRow):
            panel.show_recent(item.recent)
        elif isinstance(item, RecentHeader):
            panel.show_recent(None, "Sessions that aren't running. enter/→ show or hide · "
                                    "enter on one resumes it")
        elif isinstance(item, SortBar):
            panel.show_recent(None, "←/→ sort every section by name or by last used "
                                    "(your last prompt or attach)")
        else:
            row = self.current_row()
            panel.show(row.session_name if row else None, row.info if row else {})

    def current_item(self) -> Widget | None:
        return self.items[self.index] if 0 <= self.index < len(self.items) else None

    def current_row(self) -> SessionRow | None:
        item = self.current_item()
        return item if isinstance(item, SessionRow) else None

    def action_move(self, delta: int) -> None:
        self.index = max(-1, min(len(self.items) - 1, self.index + delta))
        self._apply_selection()

    def action_enter_session(self) -> None:
        item = self.current_item()
        if self.index == -1:
            self.action_open_menu()
        elif isinstance(item, SortBar):
            self.call_later(self.cycle_sort, 1)
        elif isinstance(item, RecentHeader):
            self.call_later(self.toggle_recent)
        elif isinstance(item, RecentRow):
            self.action_resume_recent()
        elif row := self.current_row():
            self.go_to(row.session_name)

    async def toggle_recent(self) -> None:
        self.app.prefs["recent_expanded"] = not self._recent_expanded()
        prefs.save(self.app.prefs)
        await self._rebuild(tmux.list_claude_sessions(), select="@recent")

    async def cycle_sort(self, step: int) -> None:
        keys = list(SORTS)
        self.app.prefs["sort"] = keys[(keys.index(self._sort()) + step) % len(keys)]
        prefs.save(self.app.prefs)
        await self._rebuild(tmux.list_claude_sessions(), select="@sort")

    def action_left(self) -> None:
        if isinstance(self.current_item(), SortBar):
            self.call_later(self.cycle_sort, -1)

    @work(exclusive=True, group="recent-launch")
    async def action_resume_recent(self, fork: bool = False) -> None:
        item = self.current_item()
        if not isinstance(item, RecentRow):
            return
        r = item.recent
        if not r.cwd or not os.path.isdir(r.cwd):
            self.notify(f"Its folder {r.cwd or '(unknown)'} no longer exists.", severity="error")
            return
        base = (r.tmux_name.removeprefix(state.SESSION_PREFIX) if r.tmux_name else None) or \
            (r.title if r.named else os.path.basename(r.cwd))
        base = re.sub(r"[^A-Za-z0-9_-]+", "-", base).strip("-")[:40] or "session"
        verb = "Fork" if fork else "Resume"
        name = await self.app.push_screen_wait(pickers.NamePrompt(
            f"{verb} {r.title[:40]}: name the tmux session",
            default=f"{base}-fork" if fork else base, detail=f"in {pickers.short(r.cwd)}",
        ))
        if not name:
            return
        cmd = ["claude", "--resume", r.session_id]
        if fork:
            cmd += ["--fork-session", "--name", name]
        await self.launch(name, r.cwd, cmd)
        self.load_recent()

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

    def _short(self, row: SessionRow) -> str:
        return row.session_name.removeprefix(state.SESSION_PREFIX)

    async def action_toggle_pin(self) -> None:
        if row := self.current_row():
            now_pinned = pins.toggle(row.session_name)
            await self._rebuild(tmux.list_claude_sessions(), select=row.session_name)
            self.notify(f"{'Pinned' if now_pinned else 'Unpinned'} {self._short(row)}", timeout=2)

    @work(exclusive=True)
    async def action_close_session(self) -> None:
        row = self.current_row()
        if not row:
            return
        short = self._short(row)
        ok = await self.app.push_screen_wait(ConfirmScreen(
            f"Close {short}?",
            f"Kills tmux session {row.session_name} and the Claude running in it. "
            "The conversation is saved; you can bring it back with r (resume).",
        ))
        if not ok:
            return
        if tmux.kill_session(row.session_name):
            self.notify(f"Closed {short}", timeout=2)
        else:
            self.notify(f"Couldn't close {row.session_name}", severity="error")
        await self.refresh_sessions()

    def action_open_actions(self) -> None:
        if self.index == -1:
            self.action_open_menu()
            return
        item = self.current_item()
        if isinstance(item, SortBar):
            self.call_later(self.cycle_sort, 1)
            return
        if isinstance(item, RecentHeader):
            self.call_later(self.toggle_recent)
            return
        if isinstance(item, RecentRow):
            actions = [
                ("enter", "resume_recent", "Resume in a new tmux session", True),
                ("f", "fork_session", "Fork into a new session", True),
            ]
            top = item.region.y + 1 if item.region.height else 2
            self.app.push_screen(
                ActionMenu(item.recent.title[:36], actions, top),
                lambda action: action and self.call_later(self.run_action, action),
            )
            return
        row = self.current_row()
        if not row:
            return
        status = state.display_status(row.info)
        actions = [
            ("enter", "enter_session", "Attach", True),
            ("p", "toggle_pin", "Unpin" if row.session_name in pins.load() else "Pin", True),
            ("u", "mark_unseen", "Mark unseen", status == "checked"),
            ("t", "ask_eta", "Ask for a time estimate",
             self._eta_enabled() and status in ("working", "background", "waiting")),
            ("f", "fork_session", "Fork into a new session", True),
            ("d", "close_session", "Close session", True),
        ]
        top = row.region.y + 1 if row.region.height else 2
        self.app.push_screen(
            ActionMenu(self._short(row), actions, top),
            lambda action: action and self.call_later(self.run_action, action),
        )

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
        if isinstance(self.current_item(), RecentRow):
            self.action_resume_recent(fork=True)
            return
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


class ActionMenu(ModalScreen[str | None]):
    """Pop-up list of things to do to one session. Returns the chosen action name."""

    DEFAULT_CSS = """
    ActionMenu { align: left top; background: $background 40%; }
    #actions { width: 44; height: auto; margin: 0 0 0 4; padding: 0 1;
               border: round $accent; background: $surface; }
    """
    BINDINGS = [
        Binding("up,k", "move(-1)", priority=True),
        Binding("down,j", "move(1)", priority=True),
        Binding("enter,right,l,space", "choose", priority=True),
        Binding("escape,left,h,q", "dismiss(None)", priority=True),
    ]

    def __init__(self, title: str, actions: list[tuple[str, str, str, bool]], top: int) -> None:
        """actions: (key hint, action name, label, applicable now)."""
        super().__init__()
        self.title_text, self.actions, self.top = title, actions, top
        self.index = 0

    def compose(self) -> ComposeResult:
        yield Static(id="actions")

    def on_mount(self) -> None:
        box = self.query_one("#actions", Static)
        box.styles.margin = (max(0, min(self.top, self.app.size.height - len(self.actions) - 6)), 0, 0, 4)
        box.border_title = self.title_text
        self._draw()

    def _draw(self) -> None:
        text = Text()
        for i, (key, _, label_, ok) in enumerate(self.actions):
            sel = i == self.index
            text.append("▶ " if sel else "  ", style="bold")
            text.append(f"{label_:<30}", style=("reverse " if sel else "") + ("bold" if ok else "grey50"))
            text.append(f"{key:>6}\n", style="dim")
        text.append("esc close", style="dim")
        self.query_one("#actions", Static).update(text)

    def action_move(self, delta: int) -> None:
        self.index = (self.index + delta) % len(self.actions)
        self._draw()

    def action_choose(self) -> None:
        self.dismiss(self.actions[self.index][1])

    def on_key(self, event) -> None:
        # Shortcut letters work inside the menu too (enter is handled by the binding above).
        for key, action, _, _ in self.actions:
            if event.key == key and key != "enter":
                event.stop()
                self.dismiss(action)
                return


class ConfirmScreen(ModalScreen[bool]):
    DEFAULT_CSS = """
    ConfirmScreen { align: center middle; background: $background 50%; }
    #confirm { width: 64; height: auto; padding: 0 1; border: round $error; background: $surface; }
    """
    BINDINGS = [
        Binding("y", "dismiss(True)", priority=True),
        Binding("n,escape,q", "dismiss(False)", priority=True),
    ]

    def __init__(self, question: str, detail: str) -> None:
        super().__init__()
        self.question, self.detail = question, detail

    def compose(self) -> ComposeResult:
        yield Static(Text.assemble((self.question + "\n", "bold"), (self.detail + "\n\n", "dim"),
                                   ("y", "bold"), " yes · ", ("n", "bold"), " no"), id="confirm")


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
