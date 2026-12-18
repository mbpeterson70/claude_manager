"""`cm`: TUI listing Claude Code sessions running in tmux."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import re
import shutil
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

from . import config, eta, groups, hosts, pickers, pins, prefs, projects, restore, serve, state, tmux, version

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


def row_key(host: str, session: str) -> str:
    return f"{host}\t{session}"


class SessionRow(Widget):
    DEFAULT_CSS = """
    SessionRow { height: 1; padding: 0 1; }
    SessionRow.-selected { background: $boost; }
    """

    def __init__(self, host: str, session: str, host_width: int = 0) -> None:
        super().__init__()
        self.host, self.session_name, self.host_width = host, session, host_width
        self.info: dict = {}
        self.selected = False

    @property
    def key(self) -> str:
        return row_key(self.host, self.session_name)

    @property
    def local(self) -> bool:
        return self.host == hosts.LOCAL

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
        name = self.session_name.removeprefix(state.SESSION_PREFIX)
        if self.host_width:
            text.append(f"{name[:25]:<26}", style=f"bold {color}")
            text.append(f"{self.host[: self.host_width]:<{self.host_width + 2}}", style="dim")
        else:
            text.append(f"{name:<28}", style=f"bold {color}")
        text.append(f"{label(status, self.info):<12}", style=color)
        text.append(f"{self.info.get('_eta') or '':<16}", style=color)
        ts = self.info.get("last_response_at")
        text.append(f"{ago(ts) + ' ago' if ts else '—':>12}", style="dim")
        return text


SORTS = {"name": "name", "used": "last used"}
HOST_STATUS = {"connected": ("●", "green3"), "connecting": ("◌", "yellow1"), "error": ("✗", "red1")}


class HostsBar(Widget):
    """Selectable row under the Menu tab: ←/→ picks a host, enter includes/excludes it."""

    DEFAULT_CSS = """
    HostsBar { height: 1; padding: 0 1; }
    HostsBar.-selected { background: $boost; }
    """

    def __init__(self, screen: "MainScreen") -> None:
        super().__init__()
        self.main = screen
        self.cursor = 0
        self.selected = False

    def options(self) -> list[str]:
        names = self.main.host_names()
        return names + (["@all"] if len(names) > 1 else []) + ["@manage"]

    def current(self) -> str:
        entries = self.options()
        self.cursor = max(0, min(self.cursor, len(entries) - 1))
        return entries[self.cursor]

    def move_cursor(self, step: int) -> None:
        self.cursor = max(0, min(len(self.options()) - 1, self.cursor + step))
        self.refresh()

    def point_at(self, entry: str) -> None:
        if entry in self.options():
            self.cursor = self.options().index(entry)

    def set_selected(self, selected: bool) -> None:
        self.selected = selected
        self.set_class(selected, "-selected")
        self.refresh()

    def render(self):
        text = Text(no_wrap=True, overflow="ellipsis")
        text.append("▶ " if self.selected else "  ", style="bold")
        text.append("Hosts    ", style="dim")
        off = self.main.hosts_off()
        current = self.current()
        for entry in self.options():
            here = self.selected and entry == current
            cur = "reverse " if here else ""
            if entry == "@all":
                every = not (off & set(self.main.host_names()))
                text.append(" all ", style=cur + ("bold" if every else "dim"))
            elif entry == "@manage":
                text.append(" manage… ", style=cur + "dim")
            else:
                on = entry not in off
                text.append(" ✓ " if on else " ✗ ", style=cur + ("green3" if on else "grey50"))
                text.append(entry, style=cur + ("bold" if on else "grey50 strike"))
                remote = self.main.remotes.get(entry)
                if remote and on:
                    mark, color = HOST_STATUS[remote.status]
                    text.append(" " + mark, style=cur + color)
                text.append(" ", style=cur)
            text.append(" ")
        return text


class SortBar(Widget):
    """Selectable row under the Hosts bar: ←/→ picks how every section is ordered."""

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


class GroupHeader(Widget):
    """Selectable section title (Pinned, a named group, Other sessions): enter shows/hides its
    sessions. Collapsed, it shows one status dot per session so a red one still stands out."""

    DEFAULT_CSS = """
    GroupHeader { height: 1; padding: 0 1; }
    GroupHeader.-selected { background: $boost; }
    """

    def __init__(self, group: str, rows: list[SessionRow], collapsed: bool) -> None:
        super().__init__()
        self.group, self.rows, self.collapsed = group, rows, collapsed
        self.selected = False

    def set_selected(self, selected: bool) -> None:
        self.selected = selected
        self.set_class(selected, "-selected")
        self.refresh()

    def render(self):
        text = Text(no_wrap=True, overflow="ellipsis")
        text.append("▶ " if self.selected else "  ", style="bold")
        text.append(("▸ " if self.collapsed else "▾ ") + f"{groups.title(self.group)} ({len(self.rows)}) ",
                    style="bold" if self.selected or self.collapsed else "grey50")
        if self.collapsed:
            for row in self.rows:
                text.append("●", style=COLORS[state.display_status(row.info)])
            text.append(" ")
        text.append("─" * max(0, self.size.width - text.cell_len - 2), style="grey50")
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

    def __init__(self, host: str, recent: projects.RecentSession, host_width: int = 0) -> None:
        super().__init__()
        self.host, self.recent, self.host_width = host, recent, host_width
        self.selected = False

    @property
    def local(self) -> bool:
        return self.host == hosts.LOCAL

    def set_selected(self, selected: bool) -> None:
        self.selected = selected
        self.set_class(selected, "-selected")
        self.refresh()

    def render(self):
        r = self.recent
        text = Text(no_wrap=True, overflow="ellipsis")
        text.append("▶ " if self.selected else "  ", style="bold")
        text.append("○ ", style="grey50")
        if self.host_width:
            text.append(f"{r.title[:25]:<26}", style="bold" if r.named else "italic")
            text.append(f"{self.host[: self.host_width]:<{self.host_width + 2}}", style="dim")
        else:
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
        self.row: SessionRow | None = None
        self.recent: RecentRow | None = None
        self.hint: str | None = None
        self.show_host = False

    def show(self, row: SessionRow | None, show_host: bool = False) -> None:
        self.row, self.recent, self.hint, self.show_host = row, None, None, show_host
        self.refresh(layout=True)

    def show_recent(self, recent: RecentRow | None, hint: str | None = None, show_host: bool = False) -> None:
        self.row, self.recent, self.hint, self.show_host = None, recent, hint, show_host
        self.refresh(layout=True)

    def _where(self, host: str, cwd: str | None) -> Text | None:
        parts = ([host] if self.show_host else []) + ([pickers.short(cwd) if host == hosts.LOCAL else cwd] if cwd else [])
        return Text(f" {':'.join(parts)} ", style="dim") if parts else None

    def _render_recent(self):
        r = self.recent.recent
        times = (f"last prompt {ago(r.last_prompt_at) + ' ago' if r.last_prompt_at else 'unknown'} · "
                 f"last attached {ago(r.last_attached_at) + ' ago' if r.last_attached_at else 'unknown'}")
        body = f"{times}\nenter resume · f fork\n\n{r.last_reply or '(no reply recorded)'}"
        lines = head_wrapped(body, (self.size.width or 80) - 6, self.preview_lines)
        return Panel(
            Text("\n".join(lines), style="grey70"),
            title=Text(f" {r.title[:60]} · not running ", style="bold"), title_align="left",
            subtitle=self._where(self.recent.host, r.cwd or "?"), subtitle_align="right",
            border_style="grey50", padding=(0, 1),
        )

    def render(self):
        if self.recent:
            return self._render_recent()
        if self.hint:
            return Text(self.hint, style="dim")
        if not self.row:
            return Text("")
        info = self.row.info
        status = state.display_status(info)
        color = COLORS[status]
        reply = info.get("last_message") or "(no response recorded yet)"
        if status == "waiting":
            body = f"⚠ {info.get('waiting_message') or 'Waiting for input'}\n\n{reply}"
        elif status == "working":
            body = f"(working for {ago(info.get('working_since'))}; previous reply:)\n{reply}"
        else:
            body = reply
        if info.get("_eta_detail"):
            body = f"⏱ {info['_eta_detail']}\n\n{body}"
        if status in ("checked", "unchecked") and info.get("bg_untracked"):
            n = info["bg_untracked"]
            body = (f"(+{n} leftover shell{'s' if n > 1 else ''} Claude isn't tracking still running; "
                    "not counted as work)\n\n" + body)
        width = (self.size.width or 80) - 6
        lines = head_wrapped(body, width, self.preview_lines)
        title = Text.assemble(
            (f" {self.row.session_name.removeprefix(state.SESSION_PREFIX)} ", f"bold {color}"),
            (f"· {label(status, info)} ", color),
        )
        return Panel(
            Text("\n".join(lines), style=color),
            title=title, title_align="left", subtitle=self._where(self.row.host, info.get("cwd")),
            subtitle_align="right", border_style=color, padding=(0, 1),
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
        Binding("shift+up,K", "move_attention(-1)", "Previous needing attention", priority=True),
        Binding("shift+down,J", "move_attention(1)", "Next needing attention", priority=True),
        Binding("enter", "enter_session", "Attach", priority=True),
        Binding("right,l", "right", "Actions", priority=True),
        Binding("left,h", "left", "Left", priority=True),
        Binding("p", "toggle_pin", "Pin"),
        Binding("g", "move_to_group", "Group"),
        Binding("d", "close_session", "Close"),
        Binding("u", "mark_unseen", "Mark unseen"),
        Binding("t", "ask_eta", "Time estimate"),
        Binding("o", "only_host", "Only this host"),
        Binding("m", "open_menu", "Menu"),
        Binding("s,slash", "jump", "Find by name"),
        Binding("n", "new_session", "New"),
        Binding("r", "resume_session", "Resume"),
        Binding("f", "fork_session", "Fork"),
        Binding("q,ctrl+c", "app.quit", "Quit", priority=True),
    ]
    FIRST_SESSION = 2  # items: [hosts bar, sort bar, sessions…]

    def __init__(self, cfg: dict) -> None:
        super().__init__()
        self.cfg = cfg
        self.rows: list[SessionRow] = []  # running sessions (those in collapsed groups too, hidden)
        self.group_headers: list[GroupHeader] = []
        self.items: list[Widget] = []  # everything selectable, in screen order (index points here)
        self.local_sessions: dict[str, dict] = {}
        self.local_recent: list[projects.RecentSession] = []
        self.remotes: dict[str, hosts.Remote] = {}
        self.hosts_bar = HostsBar(self)
        self.sort_bar: SortBar | None = None
        self.recent_header: RecentHeader | None = None
        self.recent_rows: list[RecentRow] = []
        self.index = self.FIRST_SESSION  # -1 = the Menu tab
        self.eta_inflight: set[str] = set()
        self.shown_layout: tuple = ()
        self.want_select: str | None = None  # select this row once it shows up (remote launches)
        self.dir_cache: dict = {}  # {host: folders} for the n / r folder picker

    def compose(self) -> ComposeResult:
        yield Static(id="title")
        scroll = VerticalScroll(id="list")
        scroll.can_focus = False
        yield scroll
        yield DetailPanel(int(self.cfg["preview_lines"]))
        yield Static(
            "↑/↓ move (shift: next not green) · enter attach · → actions · p pin · g group · d close · u unseen · t eta · s find · n new · r resume · f fork · m menu · q quit", id="help"
        )

    async def on_mount(self) -> None:
        self._restore_closed()
        self.sync_remotes()
        await self.refresh_sessions()
        self._apply_selection()
        self.set_interval(1.0, self.refresh_sessions)
        self.load_recent()
        self.set_interval(30.0, self.load_recent)

    def _restore_closed(self) -> None:
        """Start the sessions picked in the last "Close all sessions" (if that just happened)."""
        if not restore.pending():
            return
        started, problems = restore.restore()
        if started:
            self.notify(f"Resumed {len(started)} session{'s' if len(started) != 1 else ''} from "
                        f"Close all: {', '.join(started)}", timeout=8)
        if problems:
            self.notify("Couldn't resume: " + "; ".join(problems), severity="warning", timeout=12)

    @work(exclusive=True, group="close-all")
    async def close_all(self) -> None:
        sessions = serve.sessions()  # fresh, and even if local is hidden in the Hosts row
        if not sessions:
            self.notify("No local Claude sessions are running.", timeout=3)
            return
        entries = []
        for name, info in sessions.items():
            entries.append({
                "name": name,
                "cwd": info.get("cwd") or tmux.pane_path(name) or "",
                "session_id": info.get("session_id"),
                "status": state.display_status(info),
            })
        picked = await self.app.push_screen_wait(CloseAllScreen(entries, pins.load()))
        if picked is None:
            return
        restore.save([{k: e[k] for k in ("name", "cwd", "session_id")} for e in picked])
        failed = restore.close_all([e["name"] for e in entries])
        if failed:
            self.notify(f"Couldn't close {', '.join(failed)}", severity="error", timeout=8)
            await self.refresh_sessions()
            return
        self.app.exit(None)

    def on_unmount(self) -> None:
        for remote in self.remotes.values():
            remote.stop()

    # -------------------------------------------------- hosts

    def host_names(self) -> list[str]:
        return [hosts.LOCAL] + [h for h in self.app.prefs.get("hosts", []) if h != hosts.LOCAL]

    def hosts_off(self) -> set[str]:
        return set(self.app.prefs.get("hosts_off", [])) & set(self.host_names())

    def shown_hosts(self) -> list[str]:
        off = self.hosts_off()
        return [h for h in self.host_names() if h not in off]

    def multi_host(self) -> bool:
        return len(self.host_names()) > 1

    def host_width(self) -> int:
        return min(16, max(len(h) for h in self.shown_hosts())) if self.multi_host() and self.shown_hosts() else 0

    def sync_remotes(self) -> None:
        """Connect to every shown remote host; drop connections to hidden/removed ones."""
        wanted = set(self.shown_hosts()) - {hosts.LOCAL}
        for host in list(self.remotes):
            if host not in wanted:
                self.remotes.pop(host).stop()
        for host in wanted:
            if host not in self.remotes:
                self.remotes[host] = remote = hosts.Remote(
                    host, int(self.cfg["recent_limit"]), self._host_changed)
                remote.start()

    def _host_changed(self) -> None:
        self.hosts_bar.refresh()
        if self.current_item() is self.hosts_bar:
            self._update_detail()

    def _save_hosts(self, names: list[str] | None = None, off: set[str] | None = None) -> None:
        if names is not None:
            self.app.prefs["hosts"] = [h for h in names if h != hosts.LOCAL]
        if off is not None:
            self.app.prefs["hosts_off"] = sorted(off & set(self.host_names()))
        prefs.save(self.app.prefs)
        self.sync_remotes()
        self.call_later(self.refresh_sessions, True)

    def hosts_enter(self) -> None:
        entry = self.hosts_bar.current()
        if entry == "@manage":
            self.app.push_screen(ManageHosts(self.host_names()[1:], self), self._managed)
        elif entry == "@all":
            self._save_hosts(off=set())
        else:
            self._save_hosts(off=self.hosts_off() ^ {entry})

    def _managed(self, chosen: list[str] | None) -> None:
        if chosen is not None:
            self._save_hosts(names=chosen)
            self.hosts_bar.point_at("@manage")

    def action_only_host(self) -> None:
        if self.current_item() is self.hosts_bar:
            entry = self.hosts_bar.current()
            if not entry.startswith("@"):
                self._save_hosts(off=set(self.host_names()) - {entry})
                self.notify(f"Showing only {entry}", timeout=2)

    def _host_hint(self) -> str:
        lines = ["←/→ pick · enter show/hide that host's sessions · o show only it · "
                 "all show every host · manage add hosts from ~/.ssh/config"]
        entry = self.hosts_bar.current()
        if entry == hosts.LOCAL:
            lines.append("local: this machine")
        elif remote := self.remotes.get(entry):
            if remote.status == "connected":
                lines.append(f"{entry}: connected · {len(remote.sessions)} session(s)")
            elif remote.status == "connecting":
                lines.append(f"{entry}: connecting…" + (f" (last error: {remote.error})" if remote.error else ""))
            else:
                lines.append(f"{entry}: {remote.error} · retrying")
        elif entry in self.hosts_off():
            lines.append(f"{entry}: hidden (enter to show and connect)")
        return "\n".join(lines)

    # -------------------------------------------------- table

    def session_entries(self) -> list[tuple[str, str, dict]]:
        """(host, tmux session, info) for every session on the shown hosts."""
        out = []
        for host in self.shown_hosts():
            sessions = self.local_sessions if host == hosts.LOCAL else self.remotes[host].sessions if host in self.remotes else {}
            out.extend((host, name, info) for name, info in sessions.items())
        return out

    async def refresh_sessions(self, force_rebuild: bool = False) -> None:
        if hosts.LOCAL in self.shown_hosts():
            self.local_sessions = serve.sessions()
        entries = self.session_entries()
        if force_rebuild or self._layout(entries) != self.shown_layout:
            await self._rebuild(entries)
        for r in self.recent_rows:
            r.refresh()  # "used 3m ago" ticks
        self.hosts_bar.refresh()
        by_key = {row_key(h, n): info for h, n, info in entries}
        for row in self.rows:
            info = dict(by_key.get(row.key, {}))
            self._maybe_ask_eta(row, info)
            info["_eta"], info["_eta_detail"] = self._eta_text(row.key, info)
            row.set_info(info)
        for header in self.group_headers:
            header.refresh()
        self._update_detail()

    # ---- recent (not running) sessions

    @work(thread=True, exclusive=True, group="recent")
    def load_recent(self) -> None:
        found = serve.recent(serve.sessions(), int(self.cfg["recent_limit"]))
        self.app.call_from_thread(setattr, self, "local_recent", found)

    def _sort(self) -> str:
        return "used" if self.app.prefs.get("sort") == "used" else "name"

    def _recent_expanded(self) -> bool:
        return bool(self.app.prefs.get("recent_expanded"))

    def recent_shown(self) -> list[tuple[str, projects.RecentSession]]:
        fields = {f.name for f in dataclasses.fields(projects.RecentSession)}
        found: list[tuple[str, projects.RecentSession]] = []
        live = {(h, info.get("session_id")) for h, _, info in self.session_entries()}
        for host in self.shown_hosts():
            if host == hosts.LOCAL:
                found += [(host, r) for r in self.local_recent]
            elif remote := self.remotes.get(host):
                found += [(host, projects.RecentSession(**{k: v for k, v in d.items() if k in fields}))
                          for d in remote.recent]
        found = [(h, r) for h, r in found if (h, r.session_id) not in live]
        top = sorted(found, key=lambda hr: projects.last_used(hr[1]), reverse=True)
        top = top[: int(self.cfg["recent_limit"])]
        return sorted(top, key=lambda hr: (hr[1].title.lower(), hr[0])) if self._sort() == "name" else top

    # ---- layout

    def _layout(self, entries: list[tuple[str, str, dict]]) -> tuple:
        order = {h: i for i, h in enumerate(self.host_names())}
        if self._sort() == "used":
            def used(e: tuple) -> float:
                return max(e[2].get("working_since") or 0, e[2].get("last_attached_at") or 0)
            entries = sorted(entries, key=used, reverse=True)
        else:
            entries = sorted(entries, key=lambda e: (e[1], order.get(e[0], 99)))
        pinned, members, p = self.pinned_keys(), self.group_members(), self.app.prefs
        if groups.learn(p, members.values()):  # a group first seen on some host
            prefs.save(p)
        sections: dict[str, list[str]] = {g: [] for g in groups.order(p)}
        for h, n, _ in entries:
            key = row_key(h, n)
            sections[groups.of(p, members.get(key), key in pinned)].append(key)
        recent = tuple(f"{h}:{r.session_id}" for h, r in self.recent_shown())
        return (tuple((g, tuple(keys)) for g, keys in sections.items()), tuple(sorted(groups.collapsed(p))),
                recent, self._recent_expanded(), self._sort(), tuple(self.shown_hosts()), self.host_width())

    @staticmethod
    def _key(item: Widget | None) -> str | None:
        if isinstance(item, SessionRow):
            return item.key
        if isinstance(item, HostsBar):
            return "@hosts"
        if isinstance(item, RecentHeader):
            return "@recent"
        if isinstance(item, SortBar):
            return "@sort"
        if isinstance(item, GroupHeader):
            return f"@g:{item.group}"
        if isinstance(item, RecentRow):
            return f"@r:{item.host}:{item.recent.session_id}"
        return None

    async def _rebuild(self, entries: list[tuple[str, str, dict]], select: str | None = None) -> None:
        current = select or self._key(self.current_item())
        self.shown_layout = self._layout(entries)
        sections = self.shown_layout[0]
        # With everything in Other sessions there's nothing to tell apart: no headers (so no folding).
        headed = any(keys for g, keys in sections if g != groups.OTHER)
        folded = set(self.shown_layout[1]) if headed else set()
        width = self.host_width()
        container = self.query_one("#list", VerticalScroll)
        await container.remove_children()
        self.rows, self.group_headers = [], []
        widgets: list[Widget] = []  # everything mounted, in order
        visible: list[Widget] = []  # the selectable ones (rows in folded groups are mounted hidden)
        for group, keys in sections:
            if not keys:
                continue
            rows = [SessionRow(*k.split("\t", 1), host_width=width) for k in keys]
            self.rows += rows
            if headed:
                header = GroupHeader(group, rows, group in folded)
                self.group_headers.append(header)
                widgets.append(header)
                visible.append(header)
            for row in rows:
                row.display = group not in folded
            widgets += rows
            if group not in folded:
                visible += rows
        self.sort_bar = SortBar(self._sort())
        old_bar, self.hosts_bar = self.hosts_bar, HostsBar(self)  # removed widgets can't be remounted
        self.hosts_bar.cursor = old_bar.cursor
        if not self.rows:
            msg = ("No hosts shown (pick one in the Hosts row)" if not self.shown_hosts()
                   else "No tmux sessions named claude-* (press n to start one)")
            widgets.append(Static(msg, id="empty"))
        recent = self.recent_shown()
        self.recent_header = RecentHeader(len(recent), self._recent_expanded())
        self.recent_rows = [RecentRow(h, r, width) for h, r in recent] if self._recent_expanded() else []
        await container.mount_all([self.hosts_bar, self.sort_bar, *widgets, self.recent_header, *self.recent_rows])
        self.items = [self.hosts_bar, self.sort_bar, *visible, self.recent_header, *self.recent_rows]
        keys = [self._key(i) for i in self.items]
        if self.want_select in keys:
            current, self.want_select = self.want_select, None
        if current in keys:
            self.index = keys.index(current)
        elif self.index >= 0:
            self.index = min(self.index, len(self.items) - 1)
        self._apply_selection()

    async def rebuild_list(self, select: str | None = None) -> None:
        await self._rebuild(self.session_entries(), select=select)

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
        multi = self.multi_host()
        if isinstance(item, RecentRow):
            panel.show_recent(item, show_host=multi)
        elif isinstance(item, RecentHeader):
            panel.show_recent(None, "Sessions that aren't running. enter/→ show or hide · "
                                    "enter on one resumes it")
        elif isinstance(item, SortBar):
            panel.show_recent(None, "←/→ sort every section by name or by last used "
                                    "(your last prompt or attach)")
        elif isinstance(item, HostsBar):
            panel.show_recent(None, self._host_hint())
        elif isinstance(item, GroupHeader):
            panel.show_recent(None, "enter/→ show or hide this group's sessions · g on a session moves "
                                    "it to another group · m → Reorder groups")
        else:
            panel.show(self.current_row(), show_host=multi)

    def current_item(self) -> Widget | None:
        return self.items[self.index] if 0 <= self.index < len(self.items) else None

    def current_row(self) -> SessionRow | None:
        item = self.current_item()
        return item if isinstance(item, SessionRow) else None

    def action_move(self, delta: int) -> None:
        self.index = max(-1, min(len(self.items) - 1, self.index + delta))
        self._apply_selection()

    ATTENTION = {"working", "background", "waiting", "unchecked"}  # blue, red, yellow

    def action_move_attention(self, delta: int) -> None:
        """Jump to the next (delta 1) or previous (-1) shown session that's blue, red or yellow."""
        i = self.index + delta
        while 0 <= i < len(self.items):
            item = self.items[i]
            if isinstance(item, SessionRow) and state.display_status(item.info) in self.ATTENTION:
                self.index = i
                self._apply_selection()
                return
            i += delta
        self.notify(f"No working, waiting or unseen session {'below' if delta > 0 else 'above'}",
                    timeout=2)

    def action_enter_session(self) -> None:
        item = self.current_item()
        if self.index == -1:
            self.action_open_menu()
        elif isinstance(item, HostsBar):
            self.hosts_enter()
        elif isinstance(item, SortBar):
            self.call_later(self.cycle_sort, 1)
        elif isinstance(item, RecentHeader):
            self.call_later(self.toggle_recent)
        elif isinstance(item, GroupHeader):
            self.call_later(self.toggle_group, item.group)
        elif isinstance(item, RecentRow):
            self.action_resume_recent()
        elif row := self.current_row():
            self.go_to(row.host, row.session_name)

    async def toggle_recent(self) -> None:
        self.app.prefs["recent_expanded"] = not self._recent_expanded()
        prefs.save(self.app.prefs)
        await self.rebuild_list(select="@recent")

    async def toggle_group(self, group: str) -> None:
        groups.set_collapsed(self.app.prefs, group, group not in groups.collapsed(self.app.prefs))
        prefs.save(self.app.prefs)
        await self.rebuild_list(select=f"@g:{group}")

    async def cycle_sort(self, step: int) -> None:
        keys = list(SORTS)
        self.app.prefs["sort"] = keys[(keys.index(self._sort()) + step) % len(keys)]
        prefs.save(self.app.prefs)
        await self.rebuild_list(select="@sort")

    def action_left(self) -> None:
        item = self.current_item()
        if isinstance(item, HostsBar):
            item.move_cursor(-1)
            self._update_detail()
        elif isinstance(item, SortBar):
            self.call_later(self.cycle_sort, -1)

    def action_right(self) -> None:
        item = self.current_item()
        if isinstance(item, HostsBar):
            item.move_cursor(1)
            self._update_detail()
        else:
            self.action_open_actions()

    @work(exclusive=True, group="recent-launch")
    async def action_resume_recent(self, fork: bool = False) -> None:
        item = self.current_item()
        if isinstance(item, RecentRow):
            await self.resume(item.host, item.recent, fork)

    async def resume(self, host: str, r: projects.RecentSession, fork: bool = False) -> None:
        """Ask for a tmux name, then resume (or fork) a past session in it on its host."""
        if host == hosts.LOCAL and (not r.cwd or not os.path.isdir(r.cwd)):
            self.notify(f"Its folder {r.cwd or '(unknown)'} no longer exists.", severity="error")
            return
        if not r.cwd:
            self.notify("Its folder is unknown.", severity="error")
            return
        base = (r.tmux_name.removeprefix(state.SESSION_PREFIX) if r.tmux_name else None) or \
            (r.title if r.named else os.path.basename(r.cwd))
        base = re.sub(r"[^A-Za-z0-9_-]+", "-", base).strip("-")[:40] or "session"
        verb = "Fork" if fork else "Resume"
        name = await self.app.push_screen_wait(pickers.NamePrompt(
            f"{verb} {r.title[:40]}: name the tmux session",
            default=f"{base}-fork" if fork else base, detail=self._in(host, r.cwd),
            exists=self._exists_on(host),
        ))
        if not name:
            return
        cmd = ["claude", "--resume", r.session_id]
        if fork:
            cmd += ["--fork-session", "--name", name]
        await self.launch(host, name, r.cwd, cmd, like=r.tmux_name if fork else None)
        self.load_recent()

    @work(exclusive=True, group="recent-launch")
    async def open_found(self, found: tuple[str, dict] | None) -> None:
        """A pick from Search sessions by description: switch to it if it's running, else resume it."""
        if not found:
            return
        host, c = found
        if c.get("running_as"):
            self.want_select = row_key(host, c["running_as"])
            self.go_to(host, c["running_as"])
            return
        fields = {f.name for f in dataclasses.fields(projects.RecentSession)}
        r = projects.RecentSession(**{"last_reply": "", **{k: v for k, v in c.items() if k in fields}})
        await self.resume(host, r)

    def _in(self, host: str, directory: str) -> str:
        return f"in {pickers.short(directory)}" if host == hosts.LOCAL else f"on {host} in {directory}"

    def _exists_on(self, host: str):
        if host == hosts.LOCAL:
            return None  # NamePrompt checks local tmux itself
        return lambda session: session in (self.remotes[host].sessions if host in self.remotes else {})

    @work(group="remote-action")
    async def action_mark_unseen(self) -> None:
        row = self.current_row()
        if not row:
            return
        if row.local:
            ok = state.mark_unseen(row.session_name)
        else:
            ok = (await hosts.rpc(row.host, {"op": "unseen", "session": row.session_name})).get("ok")
        if ok:
            row.info["checked"] = False
            row.refresh()
            self._update_detail()
        else:
            self.notify(f"{self._short(row)} isn't finished, so there's nothing to mark.", timeout=3)

    def _short(self, row: SessionRow) -> str:
        name = row.session_name.removeprefix(state.SESSION_PREFIX)
        return name if row.local else f"{name} ({row.host})"

    def pinned_keys(self) -> set[str]:
        """row_key(host, session) of every pinned session. Pins belong to a host: each host's
        pins.json lists its own pinned sessions (remotes report theirs in `cm serve`), so two
        same-named sessions on different hosts are pinned independently."""
        found = {row_key(hosts.LOCAL, n) for n in pins.load()}
        for host, remote in self.remotes.items():
            if remote.pins:
                found |= {row_key(host, n) for n in remote.pins}
        return found

    def group_members(self) -> dict[str, str]:
        """{row_key(host, session): group} for every session in a named group. Like pins, each
        host's groups.json lists its own sessions (remotes report theirs in `cm serve`)."""
        found = {row_key(hosts.LOCAL, n): g for n, g in groups.load_members().items()}
        for host, remote in self.remotes.items():
            found |= {row_key(host, n): g for n, g in (remote.groups or {}).items()}
        return found

    async def _set_group(self, host: str, session: str, group: str | None) -> bool:
        """Put a session in a named group (None: in no group) on its host. False (after saying
        why) if it couldn't. Doesn't redraw."""
        if host == hosts.LOCAL:
            groups.set_member(session, group)
            return True
        remote = self.remotes.get(host)
        if not remote or remote.status != "connected":
            self.notify(f"Can't change groups on {host}: not connected", severity="warning", timeout=4)
            return False
        if remote.groups is None:
            self.notify(f"cm on {host} is too old to keep groups: sync it (Hosts → manage)",
                        severity="warning", timeout=5)
            return False
        result = await hosts.rpc(host, {"op": "group", "session": session, "group": group})
        if not result.get("ok"):
            self.notify(f"Couldn't change the group on {host}: {result.get('error') or 'failed'}",
                        severity="warning", timeout=5)
            return False
        # Show the change now; the host's next snapshot confirms it.
        if group:
            remote.groups[session] = group
        else:
            remote.groups.pop(session, None)
        return True

    async def _place_like(self, host: str, like: str, session: str, like_host: str | None = None) -> None:
        """Pin session and put it in like's group if like (on like_host, default the same host) is
        pinned / grouped."""
        key = row_key(like_host or host, like)
        pinned, group = key in self.pinned_keys(), self.group_members().get(key)
        if group:
            await self._set_group(host, session, group)
        if not pinned:
            return
        if host == hosts.LOCAL:
            pins.set_pinned(session, True)
        elif (remote := self.remotes.get(host)) and remote.pins is not None:
            if (await hosts.rpc(host, {"op": "pin", "session": session, "pinned": True})).get("ok"):
                remote.pins.add(session)

    async def delete_group(self, group: str) -> None:
        """Take every session out of `group` (on its host) and drop it from the order. Sessions on
        hosts that aren't connected keep it, so it comes back when they show up."""
        for key, g in self.group_members().items():
            if g == group:
                await self._set_group(*key.split("\t", 1), None)
        groups.remove(self.app.prefs, group)
        prefs.save(self.app.prefs)

    async def _set_pin(self, row: SessionRow, pinned: bool) -> bool:
        """Pin or unpin a session on its host and redraw. False (after saying why) if it couldn't."""
        name = row.session_name
        if row.local:
            pins.set_pinned(name, pinned)
            await self.rebuild_list(select=row.key)
            return True
        remote = self.remotes.get(row.host)
        if not remote or remote.status != "connected":
            self.notify(f"Can't change pins on {row.host}: not connected", severity="warning", timeout=4)
            return False
        if remote.pins is None:
            self.notify(f"cm on {row.host} is too old to keep pins: sync it (Hosts → manage)",
                        severity="warning", timeout=5)
            return False
        # Show the change now; the host's next snapshot confirms it.
        (remote.pins.add if pinned else remote.pins.discard)(name)
        await self.rebuild_list(select=row.key)
        result = await hosts.rpc(row.host, {"op": "pin", "session": name, "pinned": pinned})
        if not result.get("ok"):
            if remote.pins is not None:
                (remote.pins.discard if pinned else remote.pins.add)(name)
            await self.rebuild_list(select=row.key)
            self.notify(f"Couldn't update the pin on {row.host}: {result.get('error') or 'failed'}",
                        severity="warning", timeout=5)
            return False
        return True

    @work(group="pins")
    async def action_toggle_pin(self) -> None:
        row = self.current_row()
        if not row:
            return
        now_pinned = row.key not in self.pinned_keys()
        if not await self._set_pin(row, now_pinned):
            return
        if now_pinned and row.key in self.group_members():
            # pinning moves it out of its named group, so unpinning lands it in Other
            await self._set_group(row.host, row.session_name, None)
        self.notify(f"{'Pinned' if now_pinned else 'Unpinned'} {self._short(row)}", timeout=2)

    @work(exclusive=True, group="move-group")
    async def action_move_to_group(self) -> None:
        row = self.current_row()
        if not row:
            return
        p, short = self.app.prefs, self._short(row)
        pinned, member = row.key in self.pinned_keys(), self.group_members().get(row.key)
        current = groups.of(p, member, pinned)
        choices = [(str(i + 1) if i < 9 else "", g, ("✓ " if g == current else "  ") + groups.title(g)[:26],
                    g != current) for i, g in enumerate(groups.order(p))]
        choices.append(("n", "@new", "  New group…", True))
        top = row.region.y + 1 if row.region.height else 2
        target = await self.app.push_screen_wait(ActionMenu(f"Move {short} to", choices, top))
        if not target or target == current:
            return
        if target == "@new":
            target = await self.app.push_screen_wait(GroupNamePrompt(p, short))
            if not target:
                return
        named = None if target in groups.TITLES else target
        if member != named and not await self._set_group(row.host, row.session_name, named):
            return
        if pinned != (target == groups.PINNED) and not await self._set_pin(row, not pinned):
            return
        if named:
            groups.add(p, named)
        groups.set_collapsed(p, target, False)  # so you can see where it went
        prefs.save(p)
        await self.rebuild_list(select=row.key)
        self.notify(f"Moved {short} to {groups.title(target)}", timeout=2)

    @work(exclusive=True, group="rename")
    async def action_rename_session(self) -> None:
        row = self.current_row()
        if not row:
            return
        host, old = row.host, row.session_name
        short = old.removeprefix(state.SESSION_PREFIX)
        taken = self._exists_on(host) or tmux.session_exists
        name = await self.app.push_screen_wait(pickers.NamePrompt(
            f"Rename {self._short(row)}", default=short, detail="Its pin and group move with it.",
            exists=lambda s: s != old and taken(s), verb="rename",
        ))
        if not name or name == short:
            return
        new = state.SESSION_PREFIX + name
        if host == hosts.LOCAL:
            error, told = serve.rename(old, new)
        else:
            result = await hosts.rpc(host, {"op": "rename", "session": old, "to": new})
            error = None if result.get("ok") else result.get("error") or "failed"
            told = bool(result.get("claude"))
            if error and error.startswith("unknown op"):
                error = f"cm on {host} is too old to rename sessions: sync it (Hosts → manage)"
        if error:
            self.notify(f"Couldn't rename {self._short(row)}: {error}", severity="error", timeout=6)
            return
        if remote := self.remotes.get(host):
            # Show the change now; the host's next snapshot confirms it.
            if old in remote.sessions:
                remote.sessions[new] = remote.sessions.pop(old)
            if remote.pins is not None and old in remote.pins:
                remote.pins = (remote.pins - {old}) | {new}
            if remote.groups and old in remote.groups:
                remote.groups[new] = remote.groups.pop(old)
            wrapper = hosts.wrapper_name(host, old)
            if tmux.session_exists(wrapper):  # its ssh client follows the renamed session already
                tmux.rename_session(wrapper, hosts.wrapper_name(host, new))
        await self.refresh_sessions()
        await self.rebuild_list(select=row_key(host, new))
        self.notify(f"Renamed {short} to {name}" + ("" if told else
                    f". Claude wasn't idle at its prompt: type /rename {name} in it to rename "
                    "its own session too"), timeout=2 if told else 8)

    @work(exclusive=True)
    async def action_close_session(self) -> None:
        row = self.current_row()
        if not row:
            return
        short = self._short(row)
        ok = await self.app.push_screen_wait(ConfirmScreen(
            f"Close {short}?",
            f"Kills tmux session {row.session_name}{'' if row.local else ' on ' + row.host} and the "
            "Claude running in it. The conversation is saved; you can bring it back from Recent.",
        ))
        if not ok:
            return
        if row.local:
            closed = tmux.kill_session(row.session_name)
        else:
            closed = (await hosts.rpc(row.host, {"op": "kill", "session": row.session_name})).get("ok")
            tmux.kill_session(hosts.wrapper_name(row.host, row.session_name))
        if closed:
            self.notify(f"Closed {short}", timeout=2)
        else:
            self.notify(f"Couldn't close {short}", severity="error")
        await self.refresh_sessions()

    def action_open_actions(self) -> None:
        if self.index == -1:
            self.action_open_menu()
            return
        item = self.current_item()
        if isinstance(item, HostsBar):
            self.hosts_enter()
            return
        if isinstance(item, SortBar):
            self.call_later(self.cycle_sort, 1)
            return
        if isinstance(item, RecentHeader):
            self.call_later(self.toggle_recent)
            return
        if isinstance(item, GroupHeader):
            self.call_later(self.toggle_group, item.group)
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
            ("", "rename_session", "Rename…", True),
            ("p", "toggle_pin", "Unpin" if row.key in self.pinned_keys() else "Pin", True),
            ("g", "move_to_group", "Move to group…", True),
            ("u", "mark_unseen", "Mark unseen", status == "checked"),
            ("t", "ask_eta", "Ask for a time estimate",
             self._eta_enabled() and status in ("working", "background", "waiting")),
            ("f", "fork_session", "Fork into a new session", True),
            ("", "fork_to_host", "Fork to another host…", self.multi_host()),
            ("d", "close_session", "Close session", True),
        ]
        top = row.region.y + 1 if row.region.height else 2
        self.app.push_screen(
            ActionMenu(self._short(row), actions, top),
            lambda action: action and self.call_later(self.run_action, action),
        )

    def action_open_menu(self) -> None:
        def done(choice: str | None) -> None:
            if choice == MenuScreen.CLOSE_ALL:
                self.close_all()
            elif choice == MenuScreen.SEARCH:
                self.app.push_screen(SearchScreen(self), self.open_found)
            elif choice == MenuScreen.REORDER:
                self.app.push_screen(GroupOrderScreen(self),
                                     lambda _: self.call_later(self.refresh_sessions, True))
            else:
                self.call_later(self.refresh_sessions)

        self.app.push_screen(MenuScreen(self.app.prefs), done)

    # -------------------------------------------------- s: find by name

    def jump_targets(self) -> list[tuple[str, str, str, str]]:
        """(list key, name, host, where it's listed) for every running and Recent session shown."""
        p, pinned, members = self.app.prefs, self.pinned_keys(), self.group_members()
        out = [(row.key, row.session_name.removeprefix(state.SESSION_PREFIX), row.host,
                groups.of(p, members.get(row.key), row.key in pinned)) for row in self.rows]
        out += [(f"@r:{h}:{r.session_id}", r.title, h, "Recent") for h, r in self.recent_shown()]
        return out

    def action_jump(self) -> None:
        self.app.push_screen(JumpScreen(self.jump_targets(), self.multi_host()),
                             lambda key: key and self.call_later(self.jump_to, key))

    async def jump_to(self, key: str) -> None:
        """Select a session's line, unfolding its group (or Recent) first if needed."""
        p = self.app.prefs
        if key.startswith("@r:"):
            p["recent_expanded"] = True
        else:
            members = self.group_members()
            groups.set_collapsed(p, groups.of(p, members.get(key), key in self.pinned_keys()), False)
        prefs.save(p)
        await self.rebuild_list(select=key)

    # -------------------------------------------------- time estimates

    def _eta_enabled(self) -> bool:
        return bool(self.app.prefs.get("eta_enabled"))

    def _maybe_ask_eta(self, row: SessionRow, info: dict, force: bool = False) -> bool:
        """Start an estimate request if one is due (or forced). Returns True if started."""
        if row.key in self.eta_inflight or not (force or self._eta_enabled()):
            return False
        # Automatic asks only while Claude is actively working. Not for "background" (a finished
        # turn with long-lived shells such as servers or watchers), and never twice for the same
        # transcript: each ask replays the whole conversation, so a session that looks busy but
        # isn't (stuck status, endless shell) would otherwise burn tokens every few minutes.
        if state.display_status(info) not in (("working", "background", "waiting") if force else ("working",)):
            return False
        if not info.get("session_id") or not info.get("cwd"):
            return False
        now = time.time()
        since = info.get("working_since") or now
        if not force:
            activity = info.get("activity_at") or since  # None: older cm on a remote host
            if now - activity > float(self.cfg["eta_idle_minutes"]) * 60:
                return False  # nothing has happened in a long while; don't keep asking
            last = info.get("eta_asked_at")
            if last and last >= since:
                if last >= activity:
                    return False  # nothing new since the last estimate
                if now - last < float(self.cfg["eta_interval_minutes"]) * 60:
                    return False
            elif now - since < float(self.cfg["eta_first_after_seconds"]):
                return False
        self.eta_inflight.add(row.key)
        self.run_worker(self._run_eta(row.key, row.host, row.session_name), group="eta")
        return True

    async def _run_eta(self, key: str, host: str, session: str) -> None:
        try:
            if host == hosts.LOCAL:
                await serve.run_eta(session)
            else:
                await hosts.rpc(host, {"op": "eta", "session": session}, timeout=eta.TIMEOUT_S + 30)
        finally:
            self.eta_inflight.discard(key)

    def _eta_text(self, key: str, info: dict) -> tuple[str | None, str | None]:
        """(short text for the row, longer line for the detail panel)."""
        if not self._eta_enabled() or state.display_status(info) not in ("working", "background", "waiting"):
            return None, None
        asking = key in self.eta_inflight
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
        short = self._short(row)
        if not self._eta_enabled():
            self.notify("Time estimates are off (press m to turn them on).", timeout=3)
        elif row.key in self.eta_inflight:
            self.notify(f"Already asking {short}…", timeout=3)
        elif not self._maybe_ask_eta(row, row.info, force=True):
            self.notify(f"{short} isn't working on anything to estimate.", timeout=3)
        else:
            row.info["_eta"], row.info["_eta_detail"] = self._eta_text(row.key, row.info)
            row.refresh()
            self._update_detail()

    def go_to(self, host: str, session: str) -> None:
        if host == hosts.LOCAL:
            state.mark_checked(session)
            if tmux.inside_tmux():
                self._switch(session)
            else:
                self.app.exit(session)
            return
        # Remote: the remote tmux hooks mark it checked once ssh attaches.
        if not tmux.inside_tmux():
            self.app.exit(("ssh", host, session))
            return
        wrapper, argv = hosts.wrapper_name(host, session), hosts.attach_argv(host, session)
        # An existing wrapper is reconnected rather than reused as is: the remote tmux client in it
        # can have been moved to another session since (by anything on that host that switches
        # clients), and the wrapper would then keep showing that one under this session's name.
        if tmux.session_exists(wrapper):
            ok = tmux.respawn(wrapper, argv)
        else:
            ok = tmux.new_session_running(wrapper, argv)
        if not ok:
            self.notify(f"Couldn't open a tmux session for {session} on {host}", severity="error")
            return
        self._switch(wrapper)

    def _switch(self, session: str) -> None:
        if not tmux.switch_to(session):
            self.notify("No terminal is showing the manager, so there's nothing to switch.",
                        severity="warning", timeout=4)

    # -------------------------------------------------- n / r / f

    def _dir_picker(self, title: str) -> pickers.DirPicker:
        def mark(host: str) -> tuple[str, str] | None:
            remote = self.remotes.get(host)
            return HOST_STATUS[remote.status] if remote else None

        return pickers.DirPicker(title, list(self.cfg["search_roots"]), int(self.cfg["search_depth"]),
                                 self.host_names(), self.dir_cache, mark)

    @work(exclusive=True)
    async def action_new_session(self) -> None:
        picked = await self.app.push_screen_wait(self._dir_picker("New Claude session: choose a folder"))
        if not picked:
            return
        host, directory = picked
        name = await self.app.push_screen_wait(
            pickers.NamePrompt("Name the new session", default=os.path.basename(directory),
                               detail=self._in(host, directory), exists=self._exists_on(host))
        )
        if name:
            await self.launch(host, name, directory, ["claude", "--name", name])

    @work(exclusive=True)
    async def action_resume_session(self) -> None:
        picked = await self.app.push_screen_wait(self._dir_picker("Resume a Claude session: choose its folder"))
        if not picked:
            return
        host, directory = picked
        past = await self.app.push_screen_wait(pickers.SessionPicker(directory, host))
        if past is None:
            return
        if past == pickers.OWN_PICKER:
            default, command = os.path.basename(directory), ["claude", "--resume"]
        else:
            default = past.title if past.named else os.path.basename(directory)
            command = ["claude", "--resume", past.session_id]
        name = await self.app.push_screen_wait(
            pickers.NamePrompt("Name the tmux session", default=default,
                               detail=self._in(host, directory), exists=self._exists_on(host))
        )
        if name:
            await self.launch(host, name, directory, command)

    @work(exclusive=True)
    async def action_fork_session(self) -> None:
        if isinstance(self.current_item(), RecentRow):
            self.action_resume_recent(fork=True)
            return
        row = self.current_row()
        if not row:
            return
        info = state.load(row.session_name) if row.local else row.info
        short = row.session_name.removeprefix(state.SESSION_PREFIX)
        directory = info.get("cwd") or (tmux.pane_path(row.session_name) if row.local else None)
        if not directory:
            self.notify(f"Can't tell which folder {short} is in.", severity="error")
            return
        target = info.get("session_id") or short  # session id is exact; name is a fallback
        name = await self.app.push_screen_wait(
            pickers.NamePrompt(f"Fork {short}: name the new session", default=f"{short}-fork",
                               detail=self._in(row.host, directory), exists=self._exists_on(row.host))
        )
        if name:
            await self.launch(row.host, name, directory,
                              ["claude", "--resume", target, "--fork-session", "--name", name],
                              like=row.session_name)

    # -------------------------------------------------- fork to another host

    FORK_NOTE = ("(Note from claude-manager, not from the user: this conversation was forked from "
                 "{src} to {dest}, in the same folder {cwd}. Files, git state, running processes and "
                 "background jobs may differ on this machine, so check them (e.g. git status) before "
                 "relying on earlier edits or processes. Just acknowledge briefly and wait.)")

    def _machine(self, host: str) -> str:
        return os.uname().nodename.split(".")[0] if host == hosts.LOCAL else host

    async def _probe(self, host: str, cwd: str, session_id: str) -> dict:
        if host == hosts.LOCAL:
            return await asyncio.to_thread(serve.probe, cwd, session_id)
        reply = await hosts.rpc(host, {"op": "probe", "cwd": cwd, "session_id": session_id})
        return reply if reply.get("ok") else {"ok": False, "error": hosts.rpc_error(reply)}

    async def _copy_conversation(self, src: str, dest: str, session_id: str, cwd: str) -> str | None:
        """Copy a conversation's files from src to dest (as a conversation of cwd there). Returns
        why it couldn't, or None."""
        if src == hosts.LOCAL:
            data, why = await asyncio.to_thread(serve.export_session, session_id), "not found here"
        else:
            data, why = await hosts.cm_bytes(src, ["export", session_id])
        if data is None:
            return f"couldn't read it on {src}: {why}"
        if dest == hosts.LOCAL:
            return await asyncio.to_thread(serve.import_session, cwd, data)
        out, why = await hosts.cm_bytes(dest, ["import", cwd], data)
        try:
            reply = json.loads((out or b"").decode().strip().splitlines()[-1])
        except (ValueError, IndexError):
            return f"couldn't write it on {dest}: {why or 'no reply'}"
        return None if reply.get("ok") else reply.get("error") or "failed"

    @work(exclusive=True, group="fork-host")
    async def action_fork_to_host(self) -> None:
        """Copy the highlighted session's conversation to another host with the same folder, and
        fork it there (with a note that it moved)."""
        row = self.current_row()
        if not row:
            return
        info = state.load(row.session_name) if row.local else row.info
        short, sid, cwd = self._short(row), info.get("session_id"), info.get("cwd")
        if not sid or not cwd:
            self.notify(f"Can't tell which conversation or folder {short} has.", severity="error")
            return
        others = [h for h in self.host_names() if h != row.host]
        if not others:
            self.notify("Add another host first (Hosts → manage).", severity="warning")
            return
        top = row.region.y + 1 if row.region.height else 2
        dest = await self.app.push_screen_wait(
            ActionMenu(f"Fork {short} to", [("", h, h, True) for h in others], top))
        if not dest:
            return
        self.notify(f"Checking {cwd} on {row.host} and {dest}…", timeout=3)
        src_info, dest_info = await asyncio.gather(self._probe(row.host, cwd, sid), self._probe(dest, cwd, sid))
        for host, got in ((row.host, src_info), (dest, dest_info)):
            if not got.get("ok"):
                self.notify(f"{host}: {got.get('error')}", severity="error", timeout=6)
                return
        if not dest_info.get("folder"):
            self.notify(f"{cwd} doesn't exist on {dest}; forking to another host needs the same folder.",
                        severity="error", timeout=6)
            return
        if not src_info.get("transcript"):
            self.notify(f"Can't find {short}'s conversation file on {row.host}.", severity="error")
            return
        same = src_info.get("git") == dest_info.get("git")
        ok = await self.app.push_screen_wait(ConfirmScreen(
            f"Fork {short} to {dest}?",
            f"{cwd}\n{row.host}: {src_info.get('git')}\n{dest}: {dest_info.get('git')}\n" +
            ("" if same else "The code looks different there; Claude will be told to check.\n") +
            f"Running processes, local data and undo checkpoints stay on {row.host}."))
        if not ok:
            return
        name = await self.app.push_screen_wait(pickers.NamePrompt(
            f"Fork {short} to {dest}: name the new session", default=f"{short}-{dest}",
            detail=self._in(dest, cwd), exists=self._exists_on(dest)))
        if not name:
            return
        if error := await self._copy_conversation(row.host, dest, sid, cwd):
            self.notify(f"Couldn't copy the conversation to {dest}: {error}", severity="error", timeout=6)
            return
        note = self.FORK_NOTE.format(src=self._machine(row.host), dest=self._machine(dest), cwd=cwd)
        await self.launch(dest, name, cwd, ["claude", "--resume", sid, "--fork-session", "--name", name,
                                            "--", note], like=row.session_name, like_host=row.host)

    async def launch(self, host: str, name: str, directory: str, command: list[str],
                     like: str | None = None, like_host: str | None = None) -> None:
        """Start claude-<name> on host. like: a session (a fork's parent, on like_host if that's
        another host) whose pin and group the new one gets."""
        session = state.SESSION_PREFIX + name
        if host == hosts.LOCAL:
            if not tmux.new_session(session, directory, command):
                self.notify(f"Couldn't create tmux session {session}", severity="error")
                return
            if like:
                await self._place_like(host, like, session, like_host)
            await self.refresh_sessions()
            await self.rebuild_list(select=row_key(host, session))
        else:
            result = await hosts.rpc(host, {"op": "launch", "session": session, "cwd": directory,
                                            "command": command})
            if not result.get("ok"):
                self.notify(f"Couldn't start {session} on {host}: {result.get('error') or 'failed'}",
                            severity="error")
                return
            if like:
                await self._place_like(host, like, session, like_host)
            self.want_select = row_key(host, session)
        self.go_to(host, session)


class ManageHosts(ModalScreen[list[str] | None]):
    """Choose which ~/.ssh/config hosts appear in the Hosts row, add one, or sync cm to them."""

    DEFAULT_CSS = """
    ManageHosts { align: center middle; background: $background 50%; }
    ManageHosts > Vertical { width: 92; height: auto; max-height: 90%; padding: 0 1;
                             border: round $accent; background: $surface; }
    ManageHosts #list { height: auto; max-height: 24; }
    ManageHosts Input { margin-bottom: 1; }
    """
    BINDINGS = [
        Binding("up", "move(-1)", priority=True),
        Binding("down", "move(1)", priority=True),
        Binding("enter", "toggle", priority=True),
        Binding("escape", "close", priority=True),
    ]
    ADD = "@add"
    SYNC = "@sync"

    def __init__(self, chosen: list[str], main: "MainScreen") -> None:
        super().__init__()
        self.chosen = list(chosen)
        self.main = main
        self.known = hosts.config_hosts()
        self.index = 0
        self.shown: list[str] = []
        self.local = version.local_info()
        self.synced: dict[str, tuple[bool | None, str]] = {}  # host -> (ok / None = running, message)

    def compose(self) -> ComposeResult:
        from textual.containers import Vertical
        from textual.widgets import Input

        with Vertical():
            yield Static(Text("Manage hosts", style="bold"))
            yield Static(self._local_line())
            yield Input(placeholder="type to filter ~/.ssh/config hosts…", id="filter")
            yield Static(id="list")
            yield Static(Text("↑/↓ move · enter add/remove · esc done\n"
                              "Each host needs key-based ssh and cm installed there (cm install).",
                              style="dim"))

    def _local_line(self) -> Text:
        info = self.local
        text = Text("This machine's cm: ", style="dim")
        text.append(info["commit"] or "unknown (not a git checkout)", style="bold")
        warn = []
        if info["unpushed"]:
            warn.append(f"{info['unpushed']} commit{'s' if info['unpushed'] > 1 else ''} not pushed")
        if info["dirty"]:
            warn.append("uncommitted changes")
        if warn:
            text.append(f"  ⚠ {', '.join(warn)}: sync only delivers what's pushed", style="yellow1")
        return text

    def on_mount(self) -> None:
        self.query_one("#filter").focus()
        self._draw()
        self.set_interval(1.0, self._draw)  # versions / connection status update live

    def on_input_changed(self) -> None:
        self.index = 0
        self._draw()

    def _host_note(self, h: str) -> Text:
        if h in self.synced:
            ok, msg = self.synced[h]
            return Text(f"  {msg}", style="yellow1" if ok is None else "green3" if ok else "red1")
        remote = self.main.remotes.get(h)
        if not remote:
            return Text("")
        if remote.status == "error" and remote.error and "too old" in remote.error:
            return Text("  cm too old for remote use: sync it", style="yellow1")
        if remote.status != "connected":
            return Text(f"  {remote.status}" + (f": {remote.error[:50]}" if remote.error else ""), style="grey50")
        if not remote.version:
            return Text("  cm version unknown", style="grey50")
        same = remote.version == self.local["commit"]
        return Text(f"  cm {remote.version}" + ("" if same else " (differs)"),
                    style="green3" if same else "yellow1")

    def _draw(self) -> None:
        from textual.widgets import Input

        query = self.query_one("#filter", Input).value.strip().lower()
        names = self.chosen + [h for h in self.known if h not in self.chosen]
        self.shown = [self.ADD, self.SYNC] + [h for h in names if query in h.lower()]
        self.index = max(0, min(self.index, len(self.shown) - 1))
        text = Text()
        for i, h in enumerate(self.shown):
            sel = i == self.index
            text.append("▶ " if sel else "  ", style="bold")
            if h == self.ADD:
                text.append("+ Add a new host to ~/.ssh/config…", style=("reverse " if sel else "") + "bold")
            elif h == self.SYNC:
                busy = any(ok is None for ok, _ in self.synced.values())
                text.append("⟳ Sync cm versions" + (" (running…)" if busy else ""),
                            style=("reverse " if sel else "") + "bold")
                text.append("  git pull + reinstall cm on every ticked host", style="dim")
            else:
                on = h in self.chosen
                text.append("[x] " if on else "[ ] ", style="green3" if on else "grey50")
                text.append(h, style=("reverse " if sel else "") + ("bold" if on else ""))
                if h not in self.known:
                    text.append("  (not in ~/.ssh/config)", style="dim")
                if on:
                    text.append_text(self._host_note(h))
            text.append("\n")
        self.query_one("#list", Static).update(text)

    def action_move(self, delta: int) -> None:
        self.index = max(0, min(len(self.shown) - 1, self.index + delta))
        self._draw()

    def action_toggle(self) -> None:
        h = self.shown[self.index]
        if h == self.ADD:
            self.app.push_screen(AddHost(self.known), self._added)
            return
        if h == self.SYNC:
            self.sync_all()
            return
        if h in self.chosen:
            self.chosen.remove(h)
        else:
            self.chosen.append(h)
        self._draw()

    @work(exclusive=True, group="sync")
    async def sync_all(self) -> None:
        targets = list(self.chosen)
        if not targets:
            self.notify("Tick at least one host to sync.", timeout=3)
            return

        async def one(host: str) -> None:
            self.synced[host] = (None, "syncing…")
            self._draw()
            ok, msg = await hosts.sync(host)
            self.synced[host] = (ok, ("✓ " if ok else "✗ ") + msg)
            if ok and (remote := self.main.remotes.get(host)):
                remote.restart()  # run the updated `cm serve`
            self._draw()

        await asyncio.gather(*(one(h) for h in targets))
        failed = [h for h in targets if not self.synced[h][0]]
        self.notify(f"Sync failed on {', '.join(failed)}" if failed else "All hosts synced",
                    severity="error" if failed else "information", timeout=4)

    def _added(self, alias: str | None) -> None:
        if alias:
            self.known = hosts.config_hosts()
            if alias not in self.chosen:
                self.chosen.append(alias)
            self._draw()

    def action_close(self) -> None:
        self.dismiss(self.chosen)


class AddHost(ModalScreen[str | None]):
    """Form that appends a Host block to ~/.ssh/config."""

    DEFAULT_CSS = """
    AddHost { align: center middle; background: $background 50%; }
    AddHost > Vertical { width: 64; height: auto; padding: 0 1; border: round $accent; background: $surface; }
    AddHost .error { color: $error; }
    """
    BINDINGS = [Binding("escape", "cancel", priority=True)]
    FIELDS = [("alias", "Name (Host alias), e.g. lab-box"), ("hostname", "HostName: address or IP"),
              ("user", "User (optional)"), ("port", "Port (optional)")]

    def __init__(self, known: list[str]) -> None:
        super().__init__()
        self.known = known

    def compose(self) -> ComposeResult:
        from textual.containers import Vertical
        from textual.widgets import Input

        with Vertical():
            yield Static(Text("Add a host to ~/.ssh/config", style="bold"))
            for key, placeholder in self.FIELDS:
                yield Input(placeholder=placeholder, id=key)
            yield Static("", id="error", classes="error")
            yield Static(Text("tab next field · enter save · esc cancel\n"
                              "(~/.ssh/config is backed up once to config.bak-claude-manager)", style="dim"))

    def on_mount(self) -> None:
        self.query_one("#alias").focus()

    def on_input_submitted(self) -> None:
        from textual.widgets import Input

        v = {key: self.query_one(f"#{key}", Input).value.strip() for key, _ in self.FIELDS}
        error = self.query_one("#error", Static)
        if not hosts.ALIAS_RE.match(v["alias"]) or v["alias"] == hosts.LOCAL:
            error.update("Name: letters, digits, . - _ only (and not 'local').")
        elif v["alias"] in self.known:
            error.update(f"{v['alias']} is already in ~/.ssh/config.")
        elif not v["hostname"] or any(c.isspace() for c in v["hostname"]):
            error.update("HostName is required (no spaces).")
        elif v["user"] and any(c.isspace() for c in v["user"]):
            error.update("User can't contain spaces.")
        elif v["port"] and not v["port"].isdigit():
            error.update("Port must be a number.")
        else:
            try:
                hosts.add_config_host(v["alias"], v["hostname"], v["user"], v["port"])
            except OSError as e:
                error.update(f"Couldn't write ~/.ssh/config: {e}")
                return
            self.dismiss(v["alias"])

    def action_cancel(self) -> None:
        self.dismiss(None)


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


class MenuScreen(ModalScreen[str | None]):
    """Drop-down settings menu: the on/off options in prefs.TOGGLES, then actions (dismissed with
    the action's key)."""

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

    SEARCH = "@search"
    REORDER = "@reorder_groups"
    CLOSE_ALL = "@close_all"
    ACTIONS = {
        SEARCH: ("Search sessions by description…", "Describe a past session; cm greps every host's "
                 "transcripts, then Claude picks the best matches (a few thousand tokens)"),
        REORDER: ("Reorder groups…", "Change the order of Pinned, your groups and Other sessions, "
                  "or delete a group"),
        CLOSE_ALL: ("Close all sessions…", "Close every Claude session on this machine and quit cm "
                    "(e.g. before a reboot); pick which to resume when cm next starts"),
    }

    def __init__(self, current: dict) -> None:
        super().__init__()
        self.current = current
        self.keys = list(prefs.TOGGLES) + list(self.ACTIONS)
        self.index = 0

    def compose(self) -> ComposeResult:
        yield Static(id="menu")

    def on_mount(self) -> None:
        self._draw()

    def _draw(self) -> None:
        text = Text("Menu\n", style="bold")
        for i, key in enumerate(self.keys):
            sel = i == self.index
            if key in self.ACTIONS:
                name, desc = self.ACTIONS[key]
                text.append("▶ " if sel else "  ", style="bold")
                text.append(name, style="bold reverse" if sel else "bold")
                text.append(f"\n    {desc}\n", style="dim")
                continue
            _, name, desc = prefs.TOGGLES[key]
            on = bool(self.current.get(key))
            text.append("▶ " if sel else "  ", style="bold")
            text.append("[x] " if on else "[ ] ", style="green3" if on else "grey50")
            text.append(f"{name:<24}", style="bold reverse" if sel else "bold")
            text.append("on\n" if on else "off\n", style="green3" if on else "grey50")
            text.append(f"    {desc}\n", style="dim")
        text.append("\nenter select · esc close", style="dim")
        self.query_one("#menu", Static).update(text)

    def action_move(self, delta: int) -> None:
        self.index = max(0, min(len(self.keys) - 1, self.index + delta))
        self._draw()

    def action_toggle(self) -> None:
        key = self.keys[self.index]
        if key in self.ACTIONS:
            self.dismiss(key)
            return
        self.current[key] = not self.current.get(key)
        prefs.save(self.current)
        self._draw()

    def action_close(self) -> None:
        self.dismiss(None)


class SearchScreen(ModalScreen[tuple[str, dict] | None]):
    """Menu → Search sessions by description: type a description, pick hosts, then choose a match
    (returned as (host, candidate) to switch to or resume). See search.py for how it stays cheap."""

    DEFAULT_CSS = pickers.DIALOG_CSS.format(name="SearchScreen") + """
    SearchScreen #hosts, SearchScreen #status { padding-top: 1; }
    SearchScreen #results { height: auto; max-height: 24; }
    """
    BINDINGS = [Binding("escape", "cancel", priority=True)]
    PER_HOST = 8

    def __init__(self, main: MainScreen) -> None:
        super().__init__()
        self.main = main
        self.hosts = main.host_names()
        self.ticked = set(self.hosts)  # every configured host, shown in the Hosts row or not
        self.zone = "input"  # input | hosts | results
        self.host_cursor = 0
        self.results: list[dict] = []
        self.index = 0

    def compose(self) -> ComposeResult:
        from textual.containers import Vertical
        from textual.widgets import Input

        with Vertical():
            yield Static("Search sessions by description", classes="title")
            yield Input(placeholder="what was the session about?", id="q")
            yield Static(id="hosts")
            yield Static(id="status")
            yield Static(id="results")
            yield Static(id="help", classes="help")

    def on_mount(self) -> None:
        self.query_one("#q").focus()
        self._draw()

    def _status(self, text: str, style: str = "dim") -> None:
        self.query_one("#status", Static).update(Text(text, style=style))

    def _draw(self) -> None:
        hosts_line = Text("Hosts  ", style="dim")
        for i, h in enumerate(self.hosts):
            here = self.zone == "hosts" and i == self.host_cursor
            on = h in self.ticked
            hosts_line.append(("[x] " if on else "[ ] ") + h, style=("reverse " if here else "") +
                              ("bold" if on else "grey50"))
            hosts_line.append("  ")
        self.query_one("#hosts", Static).update(hosts_line)
        text = Text()
        for i, c in enumerate(self.results):
            sel = self.zone == "results" and i == self.index
            used = max(c.get("last_prompt_at") or 0, c.get("last_attached_at") or 0)
            text.append("▶ " if sel else "  ", style="bold")
            text.append(f"{(c.get('title') or '?')[:34]:<36}", style=("reverse " if sel else "") + "bold")
            text.append(f"{c['host'][:12]:<14}", style="dim")
            text.append(f"{pickers.short(c.get('cwd') or '?')[-30:]:<32}", style="dim")
            text.append("running" if c.get("running_as") else f"used {ago(used)} ago" if used else "",
                        style="green3" if c.get("running_as") else "dim")
            if c.get("why"):
                text.append(f"\n    {c['why']}", style="grey70")
            text.append("\n")
        self.query_one("#results", Static).update(text)
        self.query_one("#help", Static).update({
            "input": "enter search · ↓ hosts · esc close",
            "hosts": "←/→ pick · space/enter tick · ↑ description · ↓ results · esc close",
            "results": "↑/↓ move · enter switch to it (running) or resume it · esc close",
        }[self.zone])

    def _set_zone(self, zone: str) -> None:
        from textual.widgets import Input

        self.zone = zone
        q = self.query_one("#q", Input)
        if zone == "input":
            q.focus()
        else:
            self.set_focus(None)
        self._draw()

    def on_input_submitted(self) -> None:
        self.run_search()

    def on_key(self, event) -> None:
        key, handled = event.key, True
        if self.zone == "input":
            if key == "down":
                self._set_zone("hosts")
            else:
                handled = False
        elif self.zone == "hosts":
            if key in ("left", "right"):
                self.host_cursor = max(0, min(len(self.hosts) - 1, self.host_cursor + (1 if key == "right" else -1)))
                self._draw()
            elif key in ("space", "enter"):
                self.ticked ^= {self.hosts[self.host_cursor]}
                self._draw()
            elif key == "up":
                self._set_zone("input")
            elif key == "down" and self.results:
                self._set_zone("results")
        elif self.zone == "results":
            if key == "up" and self.index == 0:
                self._set_zone("hosts")
            elif key in ("up", "down"):
                self.index = max(0, min(len(self.results) - 1, self.index + (1 if key == "down" else -1)))
                self._draw()
            elif key == "enter":
                c = self.results[self.index]
                self.dismiss((c["host"], c))
        else:
            handled = False
        if handled:
            event.stop()
            event.prevent_default()

    @work(exclusive=True, group="search")
    async def run_search(self) -> None:
        from textual.widgets import Input

        from . import search

        description = self.query_one("#q", Input).value.strip()
        targets = [h for h in self.hosts if h in self.ticked]
        if not description or not targets:
            self._status("Type a description and tick at least one host.", "yellow1")
            return
        self.results = []
        self._draw()
        self._status("Picking search keywords…")
        stems, _ = await search.keywords(description, self.hosts)
        self._status(f"Searching {', '.join(targets)} for: {' · '.join(stems)}")

        async def one(host: str) -> tuple[str, list[dict], str | None]:
            if host == hosts.LOCAL:
                return host, await asyncio.to_thread(search.candidates, stems, self.PER_HOST), None
            reply = await hosts.rpc(host, {"op": "search", "terms": stems, "limit": self.PER_HOST}, timeout=90)
            if reply.get("ok"):
                return host, reply.get("candidates") or [], None
            return host, [], hosts.rpc_error(reply)

        found, problems = [], []
        for host, cands, error in await asyncio.gather(*(one(h) for h in targets)):
            found += [{**c, "host": host} for c in cands]
            if error:
                problems.append(f"{host}: {error}")
        found.sort(key=lambda c: c.get("score") or 0, reverse=True)
        found = found[: int(self.main.cfg["search_candidates"])]
        if not found:
            self._status("Nothing matched those keywords." + (" " + "; ".join(problems) if problems else ""),
                         "yellow1")
            return
        self._status(f"Asking Claude to check the {len(found)} closest sessions…")
        picks, error = await search.rank(description, found, str(self.main.cfg["search_model"]))
        self.results, self.index = picks, 0
        notes = [f"{len(picks)} likely match{'es' if len(picks) != 1 else ''} out of {len(found)} "
                 f"keyword hits" if picks else f"None of the {len(found)} keyword hits look like it."]
        if error:
            notes.append(f"Claude couldn't rank them ({error}); showing keyword order")
        notes += problems
        self._status(" · ".join(notes), "yellow1" if error or problems or not picks else "dim")
        self._set_zone("results" if picks else "input")

    def action_cancel(self) -> None:
        self.dismiss(None)


class JumpScreen(ModalScreen[str | None]):
    """s: fuzzy-find a session by name; enter selects its line in the list (doesn't attach)."""

    DEFAULT_CSS = pickers.DIALOG_CSS.format(name="JumpScreen") + """
    JumpScreen OptionList { height: auto; max-height: 20; border: none; }
    """
    BINDINGS = [
        Binding("escape", "cancel", priority=True),
        Binding("down", "move(1)", show=False, priority=True),
        Binding("up", "move(-1)", show=False, priority=True),
    ]

    def __init__(self, targets: list[tuple[str, str, str, str]], show_host: bool) -> None:
        super().__init__()
        self.targets, self.show_host = targets, show_host

    def compose(self) -> ComposeResult:
        from textual.containers import Vertical
        from textual.widgets import Input, OptionList

        with Vertical():
            yield Static("Find a session by name", classes="title")
            yield Input(placeholder="type part of a name…", id="q")
            yield OptionList(id="matches")
            yield Static("↑/↓ move · enter go to its line · esc cancel", classes="help")

    def on_mount(self) -> None:
        self.query_one("#q").focus()
        self.refilter()

    def on_input_changed(self) -> None:
        self.refilter()

    def refilter(self) -> None:
        from textual.widgets import Input, OptionList
        from textual.widgets.option_list import Option

        query = self.query_one("#q", Input).value.strip()
        if query:
            scored = [(score, i) for i, t in enumerate(self.targets)
                      if (score := projects.fuzzy_score(query, t[1])) is not None]
            order = [i for _, i in sorted(scored, key=lambda s: (-s[0], s[1]))]
        else:
            order = list(range(len(self.targets)))
        ol = self.query_one("#matches", OptionList)
        ol.clear_options()
        for i in order:
            key, name, host, where = self.targets[i]
            label = Text(no_wrap=True, overflow="ellipsis")
            label.append(f"{name[:44]:<46}", style="italic" if where == "Recent" else "bold")
            if self.show_host:
                label.append(f"{host[:14]:<16}", style="dim")
            label.append(where, style="dim")
            ol.add_option(Option(label, id=key))
        if order:
            ol.highlighted = 0

    def action_move(self, delta: int) -> None:
        from textual.widgets import OptionList

        ol = self.query_one("#matches", OptionList)
        if ol.option_count:
            ol.highlighted = max(0, min(ol.option_count - 1, (ol.highlighted or 0) + delta))

    def on_input_submitted(self) -> None:
        from textual.widgets import OptionList

        ol = self.query_one("#matches", OptionList)
        if ol.highlighted is not None and ol.option_count:
            self.dismiss(ol.get_option_at_index(ol.highlighted).id)

    def on_option_list_option_selected(self, event) -> None:
        self.dismiss(event.option.id)

    def action_cancel(self) -> None:
        self.dismiss(None)


class GroupNamePrompt(ModalScreen[str | None]):
    """Name a new group (from Move to group → New group…)."""

    DEFAULT_CSS = pickers.DIALOG_CSS.format(name="GroupNamePrompt")
    BINDINGS = [Binding("escape", "cancel", priority=True)]

    def __init__(self, current: dict, session: str) -> None:
        super().__init__()
        self.current, self.session = current, session

    def compose(self) -> ComposeResult:
        from textual.containers import Vertical
        from textual.widgets import Input

        with Vertical():
            yield Static(f"New group for {self.session}", classes="title")
            yield Input(placeholder="group name", id="name")
            yield Static("", id="error", classes="error")
            yield Static("enter create · esc cancel", classes="help")

    def on_mount(self) -> None:
        self.query_one("#name").focus()

    def on_input_submitted(self, event) -> None:
        name = event.value.strip()
        if error := groups.name_error(self.current, name):
            self.query_one("#error", Static).update(error)
        else:
            self.dismiss(name)

    def action_cancel(self) -> None:
        self.dismiss(None)


class GroupOrderScreen(ModalScreen[None]):
    """Menu → Reorder groups (this manager's order). Changes are saved as they're made."""

    DEFAULT_CSS = """
    GroupOrderScreen { align: left top; background: $background 40%; }
    #order { width: 72; height: auto; margin: 1 0 0 1; padding: 0 1;
             border: round $accent; background: $surface; }
    """
    BINDINGS = [
        Binding("up,k", "move(-1)", priority=True),
        Binding("down,j", "move(1)", priority=True),
        Binding("shift+up,K", "shift(-1)", priority=True),
        Binding("shift+down,J", "shift(1)", priority=True),
        Binding("enter,space", "grab", priority=True),
        Binding("d", "delete", priority=True),
        Binding("escape,m,q,left,h", "close", priority=True),
    ]

    def __init__(self, main: MainScreen) -> None:
        super().__init__()
        self.main, self.current = main, main.app.prefs
        self.index = 0
        self.holding = False  # enter picks the group up: ↑/↓ then move it until enter again

    def compose(self) -> ComposeResult:
        yield Static(id="order")

    def on_mount(self) -> None:
        self._draw()

    def _draw(self) -> None:
        order = groups.order(self.current)
        self.index = max(0, min(self.index, len(order) - 1))
        members = list(self.main.group_members().values())
        text = Text("Reorder groups\n", style="bold")
        for i, g in enumerate(order):
            sel = i == self.index
            text.append(("▶ " if not self.holding else "↕ ") if sel else "  ", style="bold")
            text.append(f"{groups.title(g):<32}", style=("reverse " if sel else "") + "bold")
            if g in groups.TITLES:
                text.append("built in", style="dim")
            else:
                n = members.count(g)
                text.append(f"{n} session{'s' if n != 1 else ''}", style="dim")
            text.append("\n")
        text.append("\n" + ("↑/↓ move it · enter drop" if self.holding else
                            "enter pick up (then ↑/↓) · shift+↑/↓ move · d delete group · esc done"),
                    style="dim")
        self.query_one("#order", Static).update(text)

    def action_move(self, delta: int) -> None:
        if self.holding:
            self.action_shift(delta)
            return
        self.index += delta
        self._draw()

    def action_shift(self, delta: int) -> None:
        groups.move(self.current, groups.order(self.current)[self.index], delta)
        prefs.save(self.current)
        self.index += delta
        self._draw()

    def action_grab(self) -> None:
        self.holding = not self.holding
        self._draw()

    @work(exclusive=True, group="delete-group")
    async def action_delete(self) -> None:
        group = groups.order(self.current)[self.index]
        if group in groups.TITLES:
            self.notify("Pinned and Other sessions are built in; they can only be moved.", timeout=3)
            return
        await self.main.delete_group(group)
        self.holding = False
        self.notify(f"Deleted {group}; its sessions are back in Other sessions", timeout=3)
        self._draw()

    def action_close(self) -> None:
        self.dismiss(None)


class CloseAllScreen(ModalScreen[list[dict] | None]):
    """Pick which local sessions to resume next time cm starts, then close them all."""

    DEFAULT_CSS = """
    CloseAllScreen { align: center middle; background: $background 50%; }
    #closeall { width: 100; height: auto; max-height: 90%; padding: 0 1;
                border: round $error; background: $surface; }
    """
    BINDINGS = [
        Binding("up,k", "move(-1)", priority=True),
        Binding("down,j", "move(1)", priority=True),
        Binding("enter,space", "choose", priority=True),
        Binding("escape,q", "cancel", priority=True),
    ]
    ALL, GO = "@all", "@go"

    def __init__(self, entries: list[dict], pinned: set[str]) -> None:
        super().__init__()
        # pinned first (as in the main list), then by name
        self.entries = sorted(entries, key=lambda e: (e["name"] not in pinned, e["name"]))
        self.picked: set[str] = set()
        self.items = [self.ALL] + [e["name"] for e in self.entries] + [self.GO]
        self.index = 0

    def compose(self) -> ComposeResult:
        yield Static(id="closeall")

    def on_mount(self) -> None:
        self._draw()

    def _draw(self) -> None:
        n, k = len(self.entries), len(self.picked)
        text = Text("Close all sessions on this machine\n", style="bold")
        text.append("Tick the ones to resume the next time cm starts. Everything here gets closed "
                    "(Claude and any shells it started); conversations are saved.\n\n", style="dim")
        width = max(len(e["name"]) - len(state.SESSION_PREFIX) for e in self.entries) + 2
        for i, item in enumerate(self.items):
            sel = i == self.index
            text.append("▶ " if sel else "  ", style="bold")
            if item == self.ALL:
                on = k == n
                text.append("[x] " if on else "[-] " if k else "[ ] ", style="green3" if k else "grey50")
                text.append("All", style=("reverse " if sel else "") + "bold")
                text.append(f"   {k} of {n} will be resumed\n", style="dim")
                text.append("\n")
                continue
            if item == self.GO:
                text.append("\n")
                text.append(f"✗ Close {n} session{'s' if n != 1 else ''} and quit cm",
                            style=("reverse " if sel else "") + "bold red1")
                text.append(f"   ({k} to resume)\n" if k else "   (none to resume)\n", style="dim")
                continue
            e = next(e for e in self.entries if e["name"] == item)
            on = item in self.picked
            text.append("[x] " if on else "[ ] ", style="green3" if on else "grey50")
            name = item.removeprefix(state.SESSION_PREFIX)
            text.append(f"{name:<{width}}", style=("reverse " if sel else "") + ("bold" if on else ""))
            text.append(f"{LABELS.get(e['status'], e['status']):<12}", style=COLORS.get(e["status"], "grey50"))
            text.append(pickers.short(e["cwd"]) if e["cwd"] else "(folder unknown)", style="dim")
            if not e.get("session_id"):
                text.append("  no conversation known: reopens as a shell", style="yellow1")
            text.append("\n")
        text.append("\n↑/↓ move · enter tick (or run the last line) · esc cancel", style="dim")
        self.query_one("#closeall", Static).update(text)

    def action_move(self, delta: int) -> None:
        self.index = max(0, min(len(self.items) - 1, self.index + delta))
        self._draw()

    def action_choose(self) -> None:
        item = self.items[self.index]
        if item == self.GO:
            self.dismiss([e for e in self.entries if e["name"] in self.picked])
            return
        if item == self.ALL:
            everything = {e["name"] for e in self.entries}
            self.picked = set() if self.picked == everything else everything
        else:
            self.picked ^= {item}
        self._draw()

    def action_cancel(self) -> None:
        self.dismiss(None)


class ManagerApp(App):
    TITLE = "claude-manager"

    def __init__(self) -> None:
        super().__init__()
        self.cfg = config.load()
        self.prefs = prefs.load()

    def on_mount(self) -> None:
        self.push_screen(MainScreen(self.cfg))


def open_in_tmux() -> bool:
    """Show the manager in its own tmux session (named `cm`, as prefix + C does) instead of in this
    terminal: attach to it, or switch to it from inside tmux, starting it if needed.

    Returns False when the manager should run right here: this process *is* that session's
    manager (it was started by the code below or by prefix + C), or tmux isn't installed.
    """
    from .install import MANAGER_SESSION

    if not shutil.which("tmux") or tmux.current_session() == MANAGER_SESSION:
        return False
    exe = os.path.abspath(sys.argv[0])
    argv = [exe] if os.access(exe, os.X_OK) else [sys.executable, "-m", "claude_manager.app"]
    if not tmux.inside_tmux():
        # -A: attach if the session exists (argv is then ignored), else create it running argv.
        os.execvp("tmux", ["tmux", "new-session", "-A", "-s", MANAGER_SESSION, *argv])
    if not tmux.session_exists(MANAGER_SESSION) and not tmux.new_session_running(
            MANAGER_SESSION, argv, hide_status=False):
        sys.exit(f"cm: couldn't start tmux session {MANAGER_SESSION}")
    tmux.switch_to(MANAGER_SESSION)
    return True


def main() -> None:
    if len(sys.argv) > 1:
        from . import install

        cmd = sys.argv[1]
        if cmd in ("install", "uninstall"):
            getattr(install, cmd)()
            return
        if cmd in ("serve", "rpc", "export", "import"):  # used by other machines' managers over ssh
            serve.main(sys.argv[1:])
            return
        sys.exit("usage: cm [install|uninstall]")

    version.record()
    if open_in_tmux():
        return
    target = ManagerApp().run()
    if isinstance(target, tuple):  # ("ssh", host, session)
        argv = hosts.attach_argv(target[1], target[2])
        os.execvp(argv[0], argv)
    elif target:
        os.execvp("tmux", ["tmux", "attach-session", "-t", f"={target}"])


if __name__ == "__main__":
    main()
