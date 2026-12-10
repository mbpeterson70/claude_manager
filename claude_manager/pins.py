"""Pinned sessions: ~/.claude/manager/pins.json, a list of this machine's tmux session names.

Kept by name (not pruned when a session closes) so re-creating a session with the same name
keeps its pin. Pins belong to a host: each machine's file lists only its own sessions, remotes
report theirs in `cm serve`, and pinning a remote session writes to that host (`cm rpc` op
"pin"). So a same-named session on another host is pinned separately, and every manager that
shows a host sees the same pins for it.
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


def rename(session: str, new: str) -> None:
    """Carry a pin over to a session's new name."""
    if session in load():
        set_pinned(session, False)
        set_pinned(new, True)


def toggle(session: str) -> bool:
    """Flip a session's pin. Returns True if it's now pinned."""
    pinned = session not in load()
    set_pinned(session, pinned)
    return pinned
