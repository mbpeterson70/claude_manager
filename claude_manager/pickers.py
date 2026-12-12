"""Modal screens used by n / r / f: directory picker, past-session picker, name prompt."""

from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Callable

from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import DirectoryTree, Input, OptionList, Static
from textual.widgets.option_list import Option

from . import hosts, projects, state, tmux

HOME = str(Path.home())
NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")

DIALOG_CSS = """
{name} {{ align: center middle; }}
{name} > Vertical {{
    width: 90%; max-width: 110; height: auto; max-height: 90%;
    border: round $accent; background: $surface; padding: 0 1;
}}
{name} .title {{ text-style: bold; padding-bottom: 1; }}
{name} .help {{ color: $text-muted; padding-top: 1; }}
{name} .error {{ color: $error; }}
"""


def short(path: str, home: str = HOME) -> str:
    return "~" + path[len(home):] if path == home or path.startswith(home + "/") else path


def sanitize(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "-", name).strip("-")[:40]


def ago(ts: float) -> str:
    s = int(time.time() - ts)
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= n:
            return f"{s // n}{unit} ago"
    return "just now"


# ---------------------------------------------------------------- directory picker

class DirTree(DirectoryTree):
    """Folders only. enter = choose, →/l = expand, ←/h = collapse / go to parent."""

    BINDINGS = [
        Binding("enter", "choose", "Choose", show=False),
        Binding("right,l", "expand", "Expand", show=False),
        Binding("left,h", "collapse", "Collapse", show=False),
    ]

    def filter_paths(self, paths):
        return [p for p in paths if not p.name.startswith(".") and p.is_dir()]

    def action_choose(self) -> None:
        node = self.cursor_node
        if node and node.data:
            self.screen.choose_tree(str(node.data.path))

    def action_expand(self) -> None:
        node = self.cursor_node
        if node and not node.is_expanded:
            node.expand()

    def action_collapse(self) -> None:
        node = self.cursor_node
        if node is None:
            return
        if node.is_expanded:
            node.collapse()
        elif node.parent is not None:
            self.move_cursor(node.parent)


class DirPicker(ModalScreen[tuple[str, str] | None]):
    """Fuzzy-search directories (recent Claude projects first), or browse a tree (tab). With more
    than one host, a Hosts row above the search box (↑ from the top result) picks which machine's
    folders to list. Returns (host, folder)."""

    DEFAULT_CSS = DIALOG_CSS.format(name="DirPicker") + """
    DirPicker OptionList, DirPicker DirTree { height: 20; border: none; }
    DirPicker #hosts { padding-bottom: 1; }
    """
    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
        Binding("tab", "toggle_mode", "Tree/search"),
        Binding("down", "move(1)", show=False),
        Binding("up", "move(-1)", show=False),
    ]

    def __init__(self, title: str, roots: list[str], depth: int, host_names: list[str] | None = None,
                 cache: dict | None = None, host_mark: Callable[[str], tuple[str, str] | None] | None = None) -> None:
        """cache: {host: (home, recent, all dirs)} kept by the caller, so reopening is instant
        (and refreshed). host_mark: a host's connection mark and its color, if any."""
        super().__init__()
        self.title_text = title
        self.roots, self.depth = roots, depth
        self.host_names = host_names or [hosts.LOCAL]
        self.host = self.host_names[0]
        self.cache = cache if cache is not None else {}
        self.host_mark = host_mark or (lambda host: None)
        self.on_hosts = False
        self.loading, self.error = False, None
        self.home, self.recent, self.all_dirs = HOME, [], []
        self.gen = 0  # bumps on each host switch, so a slow reply for the old host is dropped

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static(self.title_text, classes="title")
            if len(self.host_names) > 1:
                yield Static(id="hosts")
            yield Input(placeholder="type to fuzzy-search folders…", id="query")
            yield OptionList(id="results")
            yield DirTree(HOME, id="tree")
            yield Static("", id="status", classes="help")

    def on_mount(self) -> None:
        self.query_one("#tree").display = False
        self.query_one("#query").focus()
        self.switch_host(self.host)

    # -------------------------------------------- hosts

    def _draw_hosts(self) -> None:
        if len(self.host_names) < 2:
            return
        line = Text("Host  ", style="dim")
        for h in self.host_names:
            here = h == self.host
            line.append(f" {h} ", style=("reverse " if here and self.on_hosts else "") +
                        ("bold underline" if here else "grey50"))
            if mark := self.host_mark(h):
                line.append(mark[0], style=mark[1])
            line.append(" ")
        self.query_one("#hosts", Static).update(line)

    def _set_on_hosts(self, on: bool) -> None:
        self.on_hosts = on
        if on:
            self.set_focus(None)
        else:
            self.query_one("#query").focus()
        self._draw_hosts()
        self._set_status()

    def switch_host(self, host: str) -> None:
        self.host, self.gen, self.error = host, self.gen + 1, None
        self.home, self.recent, self.all_dirs = self.cache.get(host) or (HOME if host == hosts.LOCAL else "", [], [])
        self.loading = True
        self._draw_hosts()
        self.refilter()
        self._set_status()
        if host == hosts.LOCAL:
            self.load_local(self.gen)
        else:
            self.load_remote(host, self.gen)

    def on_key(self, event) -> None:
        if not self.on_hosts:
            return
        key, i = event.key, self.host_names.index(self.host)
        if key in ("left", "right"):
            j = max(0, min(len(self.host_names) - 1, i + (1 if key == "right" else -1)))
            if j != i:
                self.switch_host(self.host_names[j])
        elif key in ("down", "enter", "escape"):
            self._set_on_hosts(False)
        event.stop()
        event.prevent_default()

    # -------------------------------------------- folders

    @work(thread=True, group="dirs")
    def load_local(self, gen: int) -> None:
        recent = projects.recent_project_dirs()
        self.app.call_from_thread(self._got_candidates, gen, HOME, recent, None)
        walked = projects.walk_dirs(self.roots, self.depth)
        self.app.call_from_thread(self._got_candidates, gen, HOME, recent, walked)

    @work(group="dirs")
    async def load_remote(self, host: str, gen: int) -> None:
        for walk in (False, True):
            reply = await hosts.rpc(host, {"op": "dirs", "walk": walk}, timeout=60 if walk else 20)
            if gen != self.gen:
                return
            if not reply.get("ok"):
                self.error, self.loading = hosts.rpc_error(reply), False
                self._set_status()
                return
            self._got_candidates(gen, reply.get("home") or "", reply.get("recent") or [], reply.get("walked"))

    def _got_candidates(self, gen: int, home: str, recent: list[str], walked: list[str] | None) -> None:
        if gen != self.gen:
            return
        self.home, self.recent = home, recent
        if walked is not None:
            seen = set(recent)
            self.all_dirs = recent + [d for d in walked if d not in seen]
            self.cache[self.host] = (home, recent, self.all_dirs)
        else:
            self.all_dirs = list(dict.fromkeys(recent + self.all_dirs))
        self.loading = walked is None
        self.refilter()
        self._set_status()

    def _set_status(self) -> None:
        tree = self.query_one("#tree").display
        if self.on_hosts:
            keys = "←/→ pick a host · ↓/enter back to folders · esc cancel"
        elif tree:
            keys = "enter choose · →/← expand/collapse · tab back to search · esc cancel"
        else:
            keys = ("↑/↓ move" + (" (↑ at the top: host)" if len(self.host_names) > 1 else "") +
                    " · enter choose · tab browse tree · esc cancel")
        where = "" if self.host == hosts.LOCAL else f" on {self.host}"
        note = (f"\n{self.host}: {self.error}" if self.error else
                f"  (scanning folders{where}…)" if self.loading else "")
        self.query_one("#status", Static).update(Text(keys) + Text(note, style="red1" if self.error else ""))

    @on(Input.Changed, "#query")
    def refilter(self) -> None:
        query = self.query_one("#query", Input).value.strip()
        results = self.query_one("#results", OptionList)
        if not query:
            matches = self.recent[:100]
        else:
            recent = set(self.recent)
            scored = []
            for d in self.all_dirs:
                s = projects.fuzzy_score(query, short(d, self.home))
                if s is not None:
                    scored.append((s + (5 if d in recent else 0), d))
            scored.sort(reverse=True)
            matches = [d for _, d in scored[:100]]
        recent = set(self.recent)
        results.clear_options()
        results.add_options(
            [Option(Text.assemble(short(d, self.home), (" ●" if d in recent else "", "green")), id=d)
             for d in matches]
        )
        if matches:
            results.highlighted = 0

    def action_move(self, delta: int) -> None:
        results = self.query_one("#results", OptionList)
        if not results.display:
            return
        cur = results.highlighted or 0
        if delta < 0 and cur == 0 and len(self.host_names) > 1:
            self._set_on_hosts(True)
        elif results.option_count:
            results.highlighted = max(0, min(results.option_count - 1, cur + delta))

    @on(Input.Submitted, "#query")
    def choose_result(self) -> None:
        results = self.query_one("#results", OptionList)
        if results.highlighted is not None and results.option_count:
            self.dismiss((self.host, results.get_option_at_index(results.highlighted).id))

    @on(OptionList.OptionSelected, "#results")
    def clicked_result(self, event: OptionList.OptionSelected) -> None:
        self.dismiss((self.host, event.option.id))

    def choose_tree(self, path: str) -> None:
        self.dismiss((hosts.LOCAL, path))

    def action_toggle_mode(self) -> None:
        if self.host != hosts.LOCAL:
            self.notify("Browsing a tree works on this machine only; type to search instead.", timeout=3)
            return
        tree = self.query_one("#tree")
        tree.display = not tree.display
        self.query_one("#query").display = not tree.display
        self.query_one("#results").display = not tree.display
        if len(self.host_names) > 1:
            self.query_one("#hosts").display = not tree.display
        (tree if tree.display else self.query_one("#query")).focus()
        self._set_status()

    def action_cancel(self) -> None:
        self.dismiss(None)


# ---------------------------------------------------------------- past-session picker

OWN_PICKER = "__claude_picker__"


class SessionPicker(ModalScreen[projects.PastSession | str | None]):
    """Pick a past Claude session in a directory (or fall back to Claude's own picker)."""

    DEFAULT_CSS = DIALOG_CSS.format(name="SessionPicker") + """
    SessionPicker OptionList { height: auto; max-height: 22; border: none; }
    """
    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, directory: str, host: str = hosts.LOCAL) -> None:
        super().__init__()
        self.directory, self.host = directory, host
        self.sessions: dict[str, projects.PastSession] = {}

    def compose(self) -> ComposeResult:
        where = f"in {short(self.directory)}" if self.host == hosts.LOCAL else f"on {self.host} in {self.directory}"
        with Vertical():
            yield Static(f"Resume a session {where}", classes="title")
            yield OptionList(Option("loading…", disabled=True), id="sessions")
            yield Static("↑/↓ move · enter resume · esc cancel", classes="help")

    def on_mount(self) -> None:
        self.query_one("#sessions").focus()
        if self.host == hosts.LOCAL:
            self.load()
        else:
            self.load_remote()

    @work(thread=True)
    def load(self) -> None:
        found = projects.sessions_in(self.directory)
        self.app.call_from_thread(self._show, found)

    @work
    async def load_remote(self) -> None:
        reply = await hosts.rpc(self.host, {"op": "past", "cwd": self.directory})
        if not reply.get("ok"):
            ol = self.query_one("#sessions", OptionList)
            ol.clear_options()
            ol.add_option(Option(Text(f"{self.host}: {hosts.rpc_error(reply)}", style="red1"), disabled=True))
            ol.add_option(Option(Text("(open Claude's own /resume picker)", style="dim"), id=OWN_PICKER))
            ol.highlighted = 1
            return
        self._show([projects.PastSession(**s) for s in reply.get("sessions") or []])

    def _show(self, found: list[projects.PastSession]) -> None:
        self.sessions = {s.session_id: s for s in found}
        ol = self.query_one("#sessions", OptionList)
        ol.clear_options()
        for s in found:
            label = Text.assemble(
                (f"{s.title[:60]:<62}", "bold" if s.named else "italic"), (ago(s.mtime), "dim")
            )
            ol.add_option(Option(label, id=s.session_id))
        ol.add_option(Option(Text("(open Claude's own /resume picker)", style="dim"), id=OWN_PICKER))
        ol.highlighted = 0

    @on(OptionList.OptionSelected)
    def chosen(self, event: OptionList.OptionSelected) -> None:
        oid = event.option.id
        self.dismiss(OWN_PICKER if oid == OWN_PICKER else self.sessions.get(oid))

    def action_cancel(self) -> None:
        self.dismiss(None)


# ---------------------------------------------------------------- name prompt

class NamePrompt(ModalScreen[str | None]):
    """Ask for the XXXX in claude-XXXX."""

    DEFAULT_CSS = DIALOG_CSS.format(name="NamePrompt") + """
    NamePrompt Horizontal { height: 3; }
    NamePrompt .prefix { width: auto; padding: 1 0 0 1; color: $text-muted; }
    NamePrompt Input { width: 1fr; }
    """
    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, title: str, default: str = "", detail: str = "",
                 exists: Callable[[str], bool] | None = None, verb: str = "create") -> None:
        """exists: checks a full tmux session name (default: does it exist in local tmux)."""
        super().__init__()
        self.title_text, self.default, self.detail, self.verb = title, sanitize(default), detail, verb
        self.exists = exists or tmux.session_exists

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static(self.title_text, classes="title")
            if self.detail:
                yield Static(self.detail, classes="help")
            with Horizontal():
                yield Static(state.SESSION_PREFIX, classes="prefix")
                yield Input(value=self.default, id="name")
            yield Static("", id="error", classes="error")
            yield Static(f"enter {self.verb} · esc cancel", classes="help")

    def on_mount(self) -> None:
        self.query_one("#name").focus()

    @on(Input.Submitted)
    def submit(self, event: Input.Submitted) -> None:
        name = event.value.strip()
        error = self.query_one("#error", Static)
        if not NAME_RE.match(name):
            error.update("Use letters, digits, - and _ only.")
        elif self.exists(state.SESSION_PREFIX + name):
            error.update(f"tmux session {state.SESSION_PREFIX}{name} already exists.")
        else:
            self.dismiss(name)

    def action_cancel(self) -> None:
        self.dismiss(None)

