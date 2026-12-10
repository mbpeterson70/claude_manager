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

from . import projects, state, tmux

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


def short(path: str) -> str:
    return "~" + path[len(HOME):] if path == HOME or path.startswith(HOME + "/") else path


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
            self.screen.dismiss(str(node.data.path))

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


class DirPicker(ModalScreen[str | None]):
    """Fuzzy-search directories (recent Claude projects first), or browse a tree (tab)."""

    DEFAULT_CSS = DIALOG_CSS.format(name="DirPicker") + """
    DirPicker OptionList, DirPicker DirTree { height: 20; border: none; }
    """
    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
        Binding("tab", "toggle_mode", "Tree/search"),
        Binding("down", "move(1)", show=False),
        Binding("up", "move(-1)", show=False),
    ]

    def __init__(self, title: str, roots: list[str], depth: int) -> None:
        super().__init__()
        self.title_text = title
        self.roots, self.depth = roots, depth
        self.recent: list[str] = []
        self.all_dirs: list[str] = []

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static(self.title_text, classes="title")
            yield Input(placeholder="type to fuzzy-search folders…", id="query")
            yield OptionList(id="results")
            yield DirTree(HOME, id="tree")
            yield Static("", id="status", classes="help")

    def on_mount(self) -> None:
        self.query_one("#tree").display = False
        self.query_one("#query").focus()
        self._set_status()
        self.load_candidates()

    @work(thread=True)
    def load_candidates(self) -> None:
        recent = projects.recent_project_dirs()
        self.app.call_from_thread(self._got_candidates, recent, None)
        walked = projects.walk_dirs(self.roots, self.depth)
        self.app.call_from_thread(self._got_candidates, recent, walked)

    def _got_candidates(self, recent: list[str], walked: list[str] | None) -> None:
        self.recent = recent
        if walked is not None:
            seen = set(recent)
            self.all_dirs = recent + [d for d in walked if d not in seen]
        else:
            self.all_dirs = list(recent)
        self.refilter()
        self._set_status(loading=walked is None)

    def _set_status(self, loading: bool = False) -> None:
        tree = self.query_one("#tree").display
        keys = ("enter choose · →/← expand/collapse · tab back to search · esc cancel" if tree
                else "↑/↓ move · enter choose · tab browse tree · esc cancel")
        self.query_one("#status", Static).update(keys + ("  (scanning folders…)" if loading else ""))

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
                s = projects.fuzzy_score(query, short(d))
                if s is not None:
                    scored.append((s + (5 if d in recent else 0), d))
            scored.sort(reverse=True)
            matches = [d for _, d in scored[:100]]
        results.clear_options()
        results.add_options(
            [Option(Text.assemble(short(d), (" ●" if d in self.recent else "", "green")), id=d)
             for d in matches]
        )
        if matches:
            results.highlighted = 0

    def action_move(self, delta: int) -> None:
        results = self.query_one("#results", OptionList)
        if results.display and results.option_count:
            cur = results.highlighted or 0
            results.highlighted = max(0, min(results.option_count - 1, cur + delta))

    @on(Input.Submitted, "#query")
    def choose_result(self) -> None:
        results = self.query_one("#results", OptionList)
        if results.highlighted is not None and results.option_count:
            self.dismiss(results.get_option_at_index(results.highlighted).id)

    @on(OptionList.OptionSelected, "#results")
    def clicked_result(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option.id)

    def action_toggle_mode(self) -> None:
        tree = self.query_one("#tree")
        tree.display = not tree.display
        self.query_one("#query").display = not tree.display
        self.query_one("#results").display = not tree.display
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

    def __init__(self, directory: str) -> None:
        super().__init__()
        self.directory = directory
        self.sessions: dict[str, projects.PastSession] = {}

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static(f"Resume a session in {short(self.directory)}", classes="title")
            yield OptionList(Option("loading…", disabled=True), id="sessions")
            yield Static("↑/↓ move · enter resume · esc cancel", classes="help")

    def on_mount(self) -> None:
        self.query_one("#sessions").focus()
        self.load()

    @work(thread=True)
    def load(self) -> None:
        found = projects.sessions_in(self.directory)
        self.app.call_from_thread(self._show, found)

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

