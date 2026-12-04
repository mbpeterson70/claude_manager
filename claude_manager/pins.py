"""Pinned sessions: ~/.claude/manager/pins.json, a list of tmux session names.

Kept by name (not pruned when a session closes) so re-creating a session with the same name
keeps its pin. Each machine has its own file; the manager shows the union of every connected
host's pins and writes pin changes to all of them (`cm rpc` op "pin"), so they stay in sync.
"""

from __future__ import annotations

import json

from . import state


def _path():
    return state.STATE_DIR.parent / "pins.json"


def load() -> set[str]:
    try:
        return set(json.loads(_path().read_text()))
    except (OSError, ValueError, TypeError):
        return set()


def set_pinned(session: str, pinned: bool) -> None:
    pins = load()
    (pins.add if pinned else pins.discard)(session)
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(".pins.json.tmp")
    tmp.write_text(json.dumps(sorted(pins), indent=2) + "\n")
    tmp.replace(path)


def toggle(session: str) -> bool:
    """Flip a session's pin. Returns True if it's now pinned."""
    pinned = session not in load()
    set_pinned(session, pinned)
    return pinned
